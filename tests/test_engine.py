import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select

from app.broker import DisabledLiveBrokerAdapter, LiveTradingDisabled
from app.config import Settings
from app.data import ReplayMarketDataProvider, load_fixture
from app.db import build_database, initialize_database
from app.engine import TradingEngine
from app.interfaces import MarketTick
from app.models import Event, Order, Position, Signal, Trade
from app.risk import DefaultRiskManager


def test_fixture_replay_opens_and_closes_two_positions(tmp_path):
    db_engine, sessions = build_database(f"sqlite:///{tmp_path / 'trading.db'}")
    initialize_database(db_engine)
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'trading.db'}", fixture_path=Path("data/fixtures/replay.json"))
    provider = ReplayMarketDataProvider(settings.fixture_path, 0)
    engine = TradingEngine(settings, sessions)
    provider.subscribe(engine.process_tick)

    asyncio.run(provider.run_to_completion())

    with sessions() as session:
        signals = session.execute(select(Signal)).scalars().all()
        positions = session.execute(select(Position)).scalars().all()
        trades = session.execute(select(Trade)).scalars().all()
        orders = session.execute(select(Order)).scalars().all()
        events = session.execute(select(Event)).scalars().all()

    assert len(signals) == 2
    assert len(positions) == 2
    assert all(position.status == "CLOSED" for position in positions)
    assert {position.exit_reason for position in positions} == {"TARGET"}
    assert len(trades) == 2
    assert sum(trade.net_pnl for trade in trades) == pytest.approx(10.0)
    assert len([order for order in orders if order.role == "ENTRY" and order.status == "FILLED"]) == 2
    assert len([order for order in orders if order.role in {"STOP", "TARGET"} and order.status == "CANCELLED"]) == 2
    assert any(event.event_type == "POSITION_CLOSED" for event in events)


def test_live_adapter_is_hard_disabled():
    adapter = DisabledLiveBrokerAdapter()
    with pytest.raises(LiveTradingDisabled):
        adapter.place_order(None, None)


def test_stop_loss_closes_position_and_cancels_target(tmp_path):
    db_engine, sessions = build_database(f"sqlite:///{tmp_path / 'stop.db'}")
    initialize_database(db_engine)
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'stop.db'}", fixture_path=Path("data/fixtures/replay.json"))
    provider = ReplayMarketDataProvider(settings.fixture_path, 0)
    ticks = load_fixture(settings.fixture_path)
    stop_quotes = tuple(
        replace(quote, bid=7.0, ask=7.5, last_price=7.25)
        if quote.index_name == "NIFTY" and quote.option_type == "CE"
        else quote
        for quote in ticks[-1].option_quotes
    )
    provider.ticks = [*ticks[:4], replace(ticks[-1], option_quotes=stop_quotes)]
    engine = TradingEngine(settings, sessions)
    provider.subscribe(engine.process_tick)
    asyncio.run(provider.run_to_completion())

    with sessions() as session:
        positions = session.execute(select(Position)).scalars().all()
        orders = session.execute(select(Order)).scalars().all()

    nifty = next(position for position in positions if position.index_name == "NIFTY")
    assert nifty.exit_reason == "STOP_LOSS"
    assert any(order.role == "TARGET" and order.status == "CANCELLED" for order in orders if order.position_id == nifty.id)


def test_risk_manager_blocks_after_daily_loss_limit():
    risk = DefaultRiskManager(max_daily_loss=100)
    assert risk.check_daily_limits(-99.99)[0] is True
    allowed, reason = risk.check_daily_limits(-100)
    assert allowed is False
    assert "daily loss limit" in reason
