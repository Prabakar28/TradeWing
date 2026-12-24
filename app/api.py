from __future__ import annotations

import asyncio
import random
from contextlib import asynccontextmanager
from functools import partial
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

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
from .history.api import history_router
from .history.settings import load_history_settings
from .journal import SqlTradeJournal
from .models import Run, Signal
from .scenarios import DIFFICULTIES, generate_day
from .scheduler import IST, MarketScheduler
from .upstox_live import LiveFeedError, UpstoxLiveMarketDataProvider

# The dashboard's run picker lists only this many recent replay runs (live days are all listed).
RUN_HISTORY_REPLAYS = 5

NO_RUN = -1
ACTIVE_STATES = {"running", "starting", "paused"}


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    database_engine, session_factory = build_database(settings.database_url)
    initialize_database(database_engine)
    trading_engine = TradingEngine(settings, session_factory, broker=DisabledLiveBrokerAdapter() if settings.trading_mode == "live" else None)
    # Two modes, one feed each: "simulation" replays a stored day, "real" uses live prices.
    # Both trade on paper. Only the selected mode's feed ever runs.
    live_source = "angel_one" if settings.market_data_provider == "angel_one" else settings.live_data_source
    providers = {
        "simulation": ReplayMarketDataProvider(settings.fixture_path, settings.replay_speed),
        "real": AngelOneLiveMarketDataProvider(settings) if live_source == "angel_one" else UpstoxLiveMarketDataProvider(settings),
    }
    for item in providers.values():
        item.subscribe(trading_engine.process_event)
    providers["simulation"].on_complete(lambda: trading_engine.finish_run("completed"))
    feed = SimpleNamespace(mode="simulation" if settings.market_data_provider == "replay" else "real")
    journal = SqlTradeJournal()
    replay = {"source": settings.replay_source, "seed": None, "day": None, "option_prices": None}
    start_lock = asyncio.Lock()
    templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

    def is_live() -> bool:
        return feed.mode == "real"

    def current():
        """The selected mode's feed."""
        return providers[feed.mode]

    def history_db():
        try:
            from .history.query import HistoryDB
        except ImportError as exc:
            raise HTTPException(503, "Simulation needs pandas and DuckDB: pip install -r requirements.txt") from exc
        return HistoryDB(load_history_settings().history_root)

    def stored_days() -> list[date]:
        db = history_db()
        from .simulation import simulation_days

        return simulation_days(db)

    def load_history_day(day: date | None):
        db = history_db()
        from .simulation import build_simulation_day, simulation_days

        days = simulation_days(db)
        if not days:
            raise HTTPException(503, "No stored days to simulate. Run: python3 -m app.history index")
        if day is None:
            day = random.choice(days)
        elif day not in days:
            raise HTTPException(404, f"{day.isoformat()} is not a full trading day in the last 6 months of stored data")
        return build_simulation_day(db, day, settings.expiry_day_rule)

    # Starting and stopping ------------------------------------------------------

    async def start_feed(day: date | None = None) -> None:
        async with start_lock:
            await _start_feed(day)

    async def _start_feed(day: date | None) -> None:
        """Start the feed under the right run.

        Simulation: every start plays the chosen day from 09:15 as a new run. (Generated and
        fixture replays that were stopped half-way continue their own run.) Real: one run per
        market day, so a reconnect later the same day continues that day's run.
        """
        provider = current()
        if provider.status in ACTIVE_STATES:
            return
        if is_live():
            prepare = getattr(provider, "prepare", None)
            if prepare:
                await prepare()  # fail before a run is created if the feed cannot start
            market_date = datetime.now(IST).date().isoformat()
            with session_factory() as session:
                existing = journal.open_live_run(session, market_date)
                existing_id = existing.id if existing else None
            if trading_engine.run_id is None or trading_engine.run_id != existing_id:
                trading_engine.start_run("live", f"Live {market_date}", market_date, resume_run_id=existing_id)
            for index_name, high, low, missed in getattr(provider, "opening_ranges", []):
                trading_engine.seed_opening_range(index_name, market_date, high, low, missed)
        elif replay["source"] == "history":
            simulated = await asyncio.to_thread(load_history_day, day)
            provider.load(simulated.events)
            replay.update(seed=None, day=simulated.day.isoformat(), option_prices=simulated.option_prices)
            trading_engine.start_run(
                "replay", f"Simulation of {simulated.day} · {simulated.option_prices} option prices", provider.market_date
            )
        elif provider.status == "completed" or provider.at_start or trading_engine.run_id is None:
            if replay["source"] in DIFFICULTIES:
                level = DIFFICULTIES[replay["source"]]
                generated = await asyncio.to_thread(
                    partial(generate_day, None, None, settings.stop_loss_pct, settings.target_pct, difficulty=replay["source"])
                )
                provider.load(generated.events)
                replay["seed"] = generated.seed
                label = f"{level.label} day {generated.market_date} · seed {generated.seed} · {generated.summary}"
            else:
                provider.load(load_fixture(settings.fixture_path))
                replay["seed"] = None
                label = f"Replay of {provider.market_date} ({settings.fixture_path.name})"
            replay.update(day=None, option_prices=None)
            trading_engine.start_run("replay", label, provider.market_date)
        await provider.start_replay()

    async def stop_feed(finish: bool = False) -> None:
        await current().stop_replay()
        if finish:
            trading_engine.finish_run("completed")
        else:
            trading_engine.system_status = "stopped"

    scheduler = MarketScheduler(
        settings,
        start=start_feed,
        stop=lambda: stop_feed(finish=True),
        is_active=lambda: is_live() and current().status in ACTIVE_STATES,
    )
    scheduler.enabled = settings.auto_start and is_live()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        scheduler.start_background()
        yield
        await scheduler.stop_background()
        await current().stop_replay()

    app = FastAPI(title="TradeWing", version="0.2.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.database_engine = database_engine
    app.state.session_factory = session_factory
    app.state.providers = providers
    app.state.trading_engine = trading_engine
    app.state.journal = journal
    app.state.scheduler = scheduler

    def resolve_run(run_id: int | None) -> int:
        """The run a read endpoint shows: the one asked for, else the current, else today's live run in Real mode.

        NO_RUN otherwise: Simulation starts empty, and one mode never shows the other's trades.
        """
        if run_id is not None:
            with session_factory() as session:
                if session.get(Run, run_id) is None:
                    raise HTTPException(status_code=404, detail=f"run {run_id} not found")
            return run_id
        if trading_engine.run_id is not None:
            return trading_engine.run_id
        if not is_live():
            return NO_RUN
        with session_factory() as session:
            latest = journal.latest_live_run(session, datetime.now(IST).date().isoformat())
            return latest.id if latest else NO_RUN

    # Pages and status ---------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        return templates.TemplateResponse(name="dashboard.html", context={"request": request}, request=request)

    @app.get("/api/status")
    async def status(run_id: int | None = None):
        snapshot = trading_engine.snapshot(resolve_run(run_id))
        provider = current()
        if snapshot["run_id"] == NO_RUN:
            snapshot["run_id"] = None
        shown_id = snapshot["run_id"]
        with session_factory() as session:
            shown = session.get(Run, shown_id) if shown_id is not None else None
            run_label = shown.label if shown else None
        snapshot.update(
            {
                "status": provider.status if provider.status == "completed" else snapshot["status"],
                "mode": settings.trading_mode,
                "feed_mode": feed.mode,
                "run_label": run_label,
                "replay_status": provider.status,
                "progress": provider.progress,
                "replay_source": None if is_live() else replay["source"],
                "replay_speed": None if is_live() else provider.speed,
                "replay_seed": None if is_live() else replay["seed"],
                "simulation_day": None if is_live() else replay["day"],
                "option_prices": "live" if is_live() else replay["option_prices"],
                "market_data_provider": live_source if is_live() else "replay",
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
    async def start_simulation(day: date | None = None):
        """Start the selected mode. ``day`` picks the stored day to simulate (a random one if left out)."""
        if is_live() and live_source == "upstox" and not scheduler.in_window(datetime.now(IST)):
            raise HTTPException(409, f"The market is closed. Real mode runs {settings.connect_time}–{settings.disconnect_time} IST on trading days.")
        try:
            await start_feed(day)
        except (AngelOneConfigurationError, LiveFeedError) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        scheduler.note_manual_start()
        return {"ok": True, "status": current().status, "run_id": trading_engine.run_id}

    @app.get("/api/simulation/days")
    def list_simulation_days():
        """Stored days that can be simulated, oldest first."""
        return {"days": [day.isoformat() for day in stored_days()]}

    @app.post("/api/mode")
    async def set_mode(mode: str):
        """Switch between "simulation" and "real" (live prices, paper orders)."""
        if mode not in providers:
            raise HTTPException(422, "mode must be simulation or real")
        async with start_lock:
            if mode != feed.mode:
                if current().status in ACTIVE_STATES:
                    raise HTTPException(409, "Press Stop before changing mode.")
                feed.mode = mode
                # Each mode shows its own latest run; a live run picks up again when Real starts.
                trading_engine.run_id = None
                trading_engine.reset()
                scheduler.enabled = settings.auto_start and is_live()
                if scheduler.enabled:
                    scheduler.note_manual_stop()  # switching alone never connects today; Start does
                    scheduler.start_background()
                else:
                    await scheduler.stop_background()
        return {"ok": True, "mode": feed.mode}

    @app.post("/api/simulation/pause")
    async def pause_simulation():
        await current().pause_replay()
        return {"ok": True, "status": current().status}

    @app.post("/api/simulation/resume")
    async def resume_simulation():
        await current().resume_replay()
        return {"ok": True, "status": current().status}

    @app.post("/api/simulation/stop")
    async def stop_simulation():
        await stop_feed()
        if is_live():
            scheduler.note_manual_stop()
        return {"ok": True, "status": current().status}

    @app.post("/api/simulation/restart")
    async def restart_simulation():
        """Replay only: end the current replay and play the day again as a new run. Nothing is deleted."""
        if is_live():
            raise HTTPException(status_code=409, detail="restart is only available for fixture replay")
        provider = current()
        await provider.stop_replay()
        if trading_engine.run_id is not None and provider.status != "completed":
            trading_engine.finish_run("stopped")
        provider.reset()
        await start_feed()
        return {"ok": True, "status": provider.status, "run_id": trading_engine.run_id}

    @app.post("/api/simulation/speed")
    async def set_speed(speed: float):
        """Replay speed as a multiple of market time (60 = five market minutes in five seconds, 0 = no waiting)."""
        if is_live():
            raise HTTPException(status_code=409, detail="speed only applies to replay")
        provider = current()
        try:
            provider.set_speed(speed)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"ok": True, "speed": provider.speed}

    @app.post("/api/simulation/source")
    async def set_source(source: str):
        """What the next new replay plays: a generated "medium" or "hard" day ("fixture" is for tests)."""
        if is_live():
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
        if run_id == trading_engine.run_id and current().status in ACTIVE_STATES:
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

    @app.get("/api/chart")
    async def chart():
        """Each index's candles in the current run, its opening range, signals and trades."""
        interval = settings.candle_interval_minutes
        ranges = trading_engine.day_state()
        run_id = trading_engine.run_id
        with session_factory() as session:
            signals = journal.latest(session, Signal, limit=100, run_id=run_id) if run_id is not None else []
            positions = journal.positions(session, limit=100, run_id=run_id) if run_id is not None else []
        range_end = 9 * 60 + 15 + settings.opening_range_minutes
        range_until = f"{range_end // 60:02d}:{range_end % 60:02d}"
        charts = []
        for index_name in ("NIFTY", "SENSEX"):
            candles = list(trading_engine.session_candles.get(index_name, []))
            forming = trading_engine.candles.forming(index_name)
            if forming:
                candles.append(forming)
            candles = [c for c in candles if "09:15" <= c.timestamp[11:16] < "15:30"]
            row = ranges.get(index_name) or {}
            marks = [
                {"time": s["timestamp"][11:16], "kind": "signal", "direction": s["direction"], "blocked": s["status"] != "ACCEPTED"}
                for s in signals if s["index_name"] == index_name
            ] + [
                {"time": p.exit_time[11:16], "kind": "exit", "reason": p.exit_reason, "pnl": p.realized_pnl}
                for p in positions if p.index_name == index_name and p.exit_time
            ]
            charts.append({
                "index": index_name,
                "interval": interval,
                "candles": [{"t": c.timestamp[11:16], "o": c.open, "h": c.high, "l": c.low, "c": c.close} for c in candles],
                "opening_range": None if row.get("range_high") is None else {"high": row["range_high"], "low": row["range_low"], "until": range_until},
                "marks": marks,
            })
        return {"run_id": run_id, "charts": charts}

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

    # Downloaded history (read-only). The folder is looked up per request, so a
    # TRADEWING_HISTORY_ROOT or config change applies without a restart.
    app.include_router(history_router(lambda: load_history_settings().history_root, settings.opening_range_minutes))

    # Live feed tab: read-only prices from Upstox or Angel One (live_data_source switch).
    app.include_router(feed_router(settings))

    return app


app = create_app()
