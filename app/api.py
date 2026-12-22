from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from functools import partial
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from .angel_one import AngelOneConfigurationError, AngelOneLiveMarketDataProvider
from .broker import DisabledLiveBrokerAdapter
from .config import Settings, replay_source_name, get_settings
from .data import ReplayMarketDataProvider, load_fixture
from .db import build_database, initialize_database
from .engine import TradingEngine
from .feed_api import feed_router
from .journal import SqlTradeJournal
from .models import Run, Signal
from .scenarios import DIFFICULTIES, generate_day
from .scheduler import IST, MarketScheduler

# The dashboard's run picker lists only this many recent replay runs (live days are all listed).
RUN_HISTORY_REPLAYS = 5

ACTIVE_STATES = {"running", "starting", "paused"}


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    database_engine, session_factory = build_database(settings.database_url)
    initialize_database(database_engine)
    is_live = settings.market_data_provider == "angel_one"
    if is_live:
        provider = AngelOneLiveMarketDataProvider(settings)
    else:
        provider = ReplayMarketDataProvider(settings.fixture_path, settings.replay_speed)
    trading_engine = TradingEngine(settings, session_factory, broker=DisabledLiveBrokerAdapter() if settings.trading_mode == "live" else None)
    provider.subscribe(trading_engine.process_event)
    if not is_live:
        provider.on_complete(lambda: trading_engine.finish_run("completed"))
    journal = SqlTradeJournal()
    replay = {"source": settings.replay_source, "seed": None}
    templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

    # Starting and stopping ------------------------------------------------------

    async def start_feed() -> None:
        """Start the feed under the right run.

        Replay: a replay that finished (or never started) gets a new run; a stopped,
        half-played replay continues its own run. Live: one run per market day, so a
        reconnect later the same day continues that day's run.
        """
        if provider.status in ACTIVE_STATES:
            return
        if is_live:
            market_date = datetime.now(IST).date().isoformat()
            with session_factory() as session:
                existing = journal.open_live_run(session, market_date)
                existing_id = existing.id if existing else None
            if trading_engine.run_id is None or trading_engine.run_id != existing_id:
                trading_engine.start_run("live", f"Live {market_date}", market_date, resume_run_id=existing_id)
        elif provider.status == "completed" or provider.at_start or trading_engine.run_id is None:
            if replay["source"] in DIFFICULTIES:
                level = DIFFICULTIES[replay["source"]]
                day = await asyncio.to_thread(
                    partial(generate_day, None, None, settings.stop_loss_pct, settings.target_pct, difficulty=replay["source"])
                )
                provider.load(day.events)
                replay["seed"] = day.seed
                label = f"{level.label} day {day.market_date} · seed {day.seed} · {day.summary}"
            else:
                provider.load(load_fixture(settings.fixture_path))
                replay["seed"] = None
                label = f"Replay of {provider.market_date} ({settings.fixture_path.name})"
            trading_engine.start_run("replay", label, provider.market_date)
        await provider.start_replay()

    async def stop_feed(finish: bool = False) -> None:
        await provider.stop_replay()
        if finish:
            trading_engine.finish_run("completed")
        else:
            trading_engine.system_status = "stopped"

    scheduler = MarketScheduler(
        settings,
        start=start_feed,
        stop=lambda: stop_feed(finish=True),
        is_active=lambda: provider.status in ACTIVE_STATES,
    )
    scheduler.enabled = scheduler.enabled and is_live

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        scheduler.start_background()
        yield
        await scheduler.stop_background()

    app = FastAPI(title="TradeWing", version="0.2.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.database_engine = database_engine
    app.state.session_factory = session_factory
    app.state.provider = provider
    app.state.trading_engine = trading_engine
    app.state.journal = journal
    app.state.scheduler = scheduler

    def resolve_run(run_id: int | None) -> int | None:
        """The run a read endpoint shows: the one asked for, else the current, else the latest."""
        if run_id is not None:
            with session_factory() as session:
                if session.get(Run, run_id) is None:
                    raise HTTPException(status_code=404, detail=f"run {run_id} not found")
            return run_id
        if trading_engine.run_id is not None:
            return trading_engine.run_id
        with session_factory() as session:
            latest = journal.latest_run(session)
            return latest.id if latest else None

    # Pages and status ---------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        return templates.TemplateResponse(name="dashboard.html", context={"request": request}, request=request)

    @app.get("/api/status")
    async def status(run_id: int | None = None):
        snapshot = trading_engine.snapshot(resolve_run(run_id))
        overall_status = provider.status if provider.status == "completed" else snapshot["status"]
        snapshot.update(
            {
                "status": overall_status,
                "mode": settings.trading_mode,
                "replay_status": provider.status,
                "progress": provider.progress,
                "fixture": str(settings.fixture_path),
                "replay_source": None if is_live else replay["source"],
                "replay_speed": None if is_live else provider.speed,
                "replay_seed": None if is_live else replay["seed"],
                "market_data_provider": settings.market_data_provider,
                "live_order_execution_enabled": False,
                "schedule": scheduler.describe(),
            }
        )
        return snapshot

    @app.get("/api/schedule")
    async def schedule():
        return scheduler.describe()

    # Controls ---------------------------------------------------------------

    @app.post("/api/simulation/start")
    async def start_simulation():
        try:
            await start_feed()
        except AngelOneConfigurationError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        scheduler.note_manual_start()
        return {"ok": True, "status": provider.status, "run_id": trading_engine.run_id}

    @app.post("/api/simulation/pause")
    async def pause_simulation():
        await provider.pause_replay()
        return {"ok": True, "status": provider.status}

    @app.post("/api/simulation/resume")
    async def resume_simulation():
        await provider.resume_replay()
        return {"ok": True, "status": provider.status}

    @app.post("/api/simulation/stop")
    async def stop_simulation():
        await stop_feed()
        if is_live:
            scheduler.note_manual_stop()
        return {"ok": True, "status": provider.status}

    @app.post("/api/simulation/restart")
    async def restart_simulation():
        """Replay only: end the current replay and play the day again as a new run. Nothing is deleted."""
        if is_live:
            raise HTTPException(status_code=409, detail="restart is only available for fixture replay")
        await provider.stop_replay()
        if trading_engine.run_id is not None and provider.status != "completed":
            trading_engine.finish_run("stopped")
        provider.reset()
        await start_feed()
        return {"ok": True, "status": provider.status, "run_id": trading_engine.run_id}

    @app.post("/api/simulation/speed")
    async def set_speed(speed: float):
        """Replay speed as a multiple of market time (60 = five market minutes in five seconds, 0 = no waiting)."""
        if is_live:
            raise HTTPException(status_code=409, detail="speed only applies to replay")
        try:
            provider.set_speed(speed)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"ok": True, "speed": provider.speed}

    @app.post("/api/simulation/source")
    async def set_source(source: str):
        """What the next new replay plays: a generated "medium" or "hard" day ("fixture" is for tests)."""
        if is_live:
            raise HTTPException(status_code=409, detail="the data source only applies to replay")
        try:
            source = replay_source_name(source)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        replay["source"] = source
        return {"ok": True, "source": source, "applies": "from the next new run"}

    @app.post("/api/risk/square-off")
    async def square_off():
        return {"ok": True, "closed_positions": trading_engine.emergency_square_off()}

    # Runs ---------------------------------------------------------------------

    @app.get("/api/runs")
    async def runs():
        with session_factory() as session:
            return {
                "current_run_id": trading_engine.run_id,
                "runs": journal.runs(session, limit=200, replay_limit=RUN_HISTORY_REPLAYS),
                "replay_history_limit": RUN_HISTORY_REPLAYS,
            }

    @app.delete("/api/runs/{run_id}")
    async def delete_run(run_id: int):
        if run_id == trading_engine.run_id and provider.status in ACTIVE_STATES:
            raise HTTPException(status_code=409, detail="stop the feed before deleting the run it is writing to")
        with session_factory() as session:
            if session.get(Run, run_id) is None:
                raise HTTPException(status_code=404, detail=f"run {run_id} not found")
            journal.delete_run(session, run_id)
            session.commit()
        if run_id == trading_engine.run_id:
            trading_engine.run_id = None
        return {"ok": True, "deleted_run_id": run_id}

    # Records (all scoped to one run) ------------------------------------------

    @app.get("/api/signals")
    async def signals(run_id: int | None = None):
        scoped = resolve_run(run_id)
        if scoped is None:
            return []
        with session_factory() as session:
            return journal.latest(session, Signal, run_id=scoped)

    @app.get("/api/positions")
    async def positions(run_id: int | None = None):
        scoped = resolve_run(run_id)
        if scoped is None:
            return []
        with session_factory() as session:
            return [journal.serialize(row) for row in journal.positions(session, run_id=scoped)]

    @app.get("/api/orders")
    async def orders(run_id: int | None = None):
        scoped = resolve_run(run_id)
        if scoped is None:
            return []
        with session_factory() as session:
            return [journal.serialize(row) for row in journal.orders(session, run_id=scoped)]

    @app.get("/api/trades")
    async def trades(run_id: int | None = None):
        scoped = resolve_run(run_id)
        if scoped is None:
            return []
        with session_factory() as session:
            return [journal.serialize(row) for row in journal.trades(session, run_id=scoped)]

    @app.get("/api/pnl")
    async def pnl(run_id: int | None = None):
        scoped = resolve_run(run_id)
        rows = []
        if scoped is not None:
            with session_factory() as session:
                rows = journal.trades(session, limit=100000, run_id=scoped)
        return {
            "run_id": scoped,
            "realized_pnl": round(sum(row.net_pnl for row in rows), 4),
            "trade_count": len(rows),
            "wins": sum(1 for row in rows if row.net_pnl > 0),
            "losses": sum(1 for row in rows if row.net_pnl <= 0),
        }

    @app.get("/api/config")
    async def config():
        return {
            "config_file": str(settings.config_file),
            "mode": settings.trading_mode,
            "market_data_provider": settings.market_data_provider,
            "live_order_execution_enabled": False,
            "angel_one_credentials_configured": all(
                [settings.angel_api_key, settings.angel_client_code, settings.angel_pin, settings.angel_totp_secret]
            ),
            "opening_range_minutes": settings.opening_range_minutes,
            "candle_interval_minutes": settings.candle_interval_minutes,
            "stop_loss_pct": settings.stop_loss_pct,
            "target_pct": settings.target_pct,
            "max_daily_loss": settings.max_daily_loss,
            "max_position_quantity": settings.max_position_quantity,
            "trading_window": "09:30–14:30 IST",
            "square_off_time": "15:15 IST",
            "auto_start": scheduler.enabled,
            "connect_time": settings.connect_time,
            "disconnect_time": settings.disconnect_time,
        }

    # Live feed tab: read-only prices from Upstox or Angel One (live_data_source switch).
    app.include_router(feed_router(settings))

    return app


app = create_app()
