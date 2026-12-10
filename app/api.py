from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from .broker import DisabledLiveBrokerAdapter
from .angel_one import AngelOneConfigurationError, AngelOneLiveMarketDataProvider
from .config import Settings, get_settings
from .data import ReplayMarketDataProvider
from .db import build_database, initialize_database
from .engine import TradingEngine
from .journal import SqlTradeJournal
from .models import Signal


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    database_engine, session_factory = build_database(settings.database_url)
    initialize_database(database_engine)
    if settings.market_data_provider == "angel_one":
        provider = AngelOneLiveMarketDataProvider(settings)
    else:
        provider = ReplayMarketDataProvider(settings.fixture_path, settings.replay_delay_seconds)
    trading_engine = TradingEngine(settings, session_factory, broker=DisabledLiveBrokerAdapter() if settings.trading_mode == "live" else None)
    provider.subscribe(trading_engine.process_tick)
    journal = SqlTradeJournal()
    templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

    app = FastAPI(title="TradeWing", version="0.1.0")
    app.state.settings = settings
    app.state.database_engine = database_engine
    app.state.session_factory = session_factory
    app.state.provider = provider
    app.state.trading_engine = trading_engine
    app.state.journal = journal
    app.state.replay_task = None

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        return templates.TemplateResponse(name="dashboard.html", context={"request": request}, request=request)

    @app.get("/api/status")
    async def status():
        snapshot = trading_engine.snapshot()
        overall_status = provider.status if provider.status == "completed" else snapshot["status"]
        snapshot.update(
            {
                "status": overall_status,
                "mode": settings.trading_mode,
                "replay_status": provider.status,
                "progress": provider.progress,
                "fixture": str(settings.fixture_path),
                "market_data_provider": settings.market_data_provider,
                "live_order_execution_enabled": False,
            }
        )
        return snapshot

    @app.post("/api/simulation/start")
    async def start_simulation():
        if app.state.replay_task is None or app.state.replay_task.done():
            try:
                await provider.start_replay()
            except AngelOneConfigurationError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            app.state.replay_task = asyncio.current_task()
        return {"ok": True, "status": provider.status}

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
        await provider.stop_replay()
        trading_engine.system_status = "stopped"
        return {"ok": True, "status": provider.status}

    @app.post("/api/risk/square-off")
    async def square_off():
        return {"ok": True, "closed_positions": trading_engine.emergency_square_off()}

    @app.get("/api/signals")
    async def signals():
        with session_factory() as session:
            return journal.latest(session, Signal)

    @app.get("/api/positions")
    async def positions():
        with session_factory() as session:
            return [journal.serialize(row) for row in journal.positions(session)]

    @app.get("/api/orders")
    async def orders():
        with session_factory() as session:
            return [journal.serialize(row) for row in journal.orders(session)]

    @app.get("/api/trades")
    async def trades():
        with session_factory() as session:
            return [journal.serialize(row) for row in journal.trades(session)]

    @app.get("/api/pnl")
    async def pnl():
        with session_factory() as session:
            rows = journal.trades(session)
            return {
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
        }

    return app


app = create_app()
