import asyncio
from pathlib import Path

import pytest
from sqlalchemy import select

from app.broker import DisabledLiveBrokerAdapter, LiveTradingDisabled
from app.config import Settings
from app.data import ReplayMarketDataProvider, load_fixture
from app.db import build_database, initialize_database
from app.engine import TradingEngine
from app.interfaces import CandleClosed, IndexQuote, OptionQuoteData
from app.models import Event, Order, Position, Signal, Trade
from app.risk import DefaultRiskManager

FIXTURE = Path("data/fixtures/replay.json")


def make_engine(tmp_path, name="trading.db"):
    url = f"sqlite:///{tmp_path / name}"
    db_engine, sessions = build_database(url)
    initialize_database(db_engine)
    settings = Settings(database_url=url, fixture_path=FIXTURE)
    return TradingEngine(settings, sessions), sessions


def run_events(engine, events):
    for event in events:
        engine.process_event(event)


def nifty_ce(timestamp, bid, ask):
    return OptionQuoteData(timestamp, "NIFTY", "2026-01-08", 22000, "CE", bid, ask, (bid + ask) / 2)


def fixture_until(moment):
    """Fixture events up to and including the given market time."""
    from app.data import event_time

    return [event for event in load_fixture(FIXTURE) if event_time(event) <= moment]


def test_fixture_replay_enters_after_candle_close_and_exits_on_stop_and_target(tmp_path):
    engine, sessions = make_engine(tmp_path)
    provider = ReplayMarketDataProvider(FIXTURE, speed=0)
    provider.subscribe(engine.process_event)

    asyncio.run(provider.run_to_completion())

    with sessions() as session:
        signals = session.execute(select(Signal)).scalars().all()
        positions = session.execute(select(Position)).scalars().all()
        trades = session.execute(select(Trade)).scalars().all()
        orders = session.execute(select(Order)).scalars().all()
        events = session.execute(select(Event)).scalars().all()

    assert len(signals) == 2
    by_index = {position.index_name: position for position in positions}
    # The 09:30 breakout candle closes at 09:35, so the entry fills at 09:35 prices,
    # not at the 09:30 quotes the candle could not yet have known about.
    assert {position.entry_time for position in positions} == {"2026-01-02T09:35:00+05:30"}
    assert by_index["NIFTY"].entry_price == 14.0
    assert by_index["SENSEX"].entry_price == 27.0
    assert by_index["SENSEX"].exit_reason == "STOP_LOSS"
    assert by_index["SENSEX"].exit_time == "2026-01-02T09:40:00+05:30"
    assert by_index["NIFTY"].exit_reason == "TARGET"
    assert by_index["NIFTY"].exit_time == "2026-01-02T09:45:00+05:30"
    assert all(position.status == "CLOSED" for position in positions)
    assert sum(trade.net_pnl for trade in trades) == pytest.approx(4.5 - 6.0)
    assert len([order for order in orders if order.role == "ENTRY" and order.status == "FILLED"]) == 2
    assert len([order for order in orders if order.role in {"STOP", "TARGET"} and order.status == "CANCELLED"]) == 2
    assert any(event.event_type == "POSITION_CLOSED" for event in events)


def test_exit_fires_on_option_price_between_candle_closes(tmp_path):
    engine, sessions = make_engine(tmp_path, "intrabar.db")
    run_events(engine, fixture_until("2026-01-02T09:35:00+05:30"))

    # 09:37 is mid-candle: no candle closes here, only the option price moves.
    engine.process_event(nifty_ce("2026-01-02T09:37:00+05:30", 11.0, 11.5))

    with sessions() as session:
        nifty = session.execute(select(Position).where(Position.index_name == "NIFTY")).scalar_one()
    assert nifty.exit_reason == "STOP_LOSS"
    assert nifty.exit_time == "2026-01-02T09:37:00+05:30"


def test_square_off_at_1515_without_any_candle(tmp_path):
    engine, sessions = make_engine(tmp_path, "squareoff.db")
    run_events(engine, fixture_until("2026-01-02T09:35:00+05:30"))

    engine.process_event(nifty_ce("2026-01-02T15:16:00+05:30", 14.5, 15.0))

    with sessions() as session:
        positions = session.execute(select(Position)).scalars().all()
    assert {position.exit_reason for position in positions} == {"SQUARE_OFF"}


def test_index_prices_build_candles_inside_the_engine(tmp_path):
    engine, sessions = make_engine(tmp_path, "builder.db")
    quote = OptionQuoteData("2026-01-02T09:15:00+05:30", "NIFTY", "2026-01-08", 22000, "CE", 9.0, 10.0, 9.5)
    run_events(engine, [
        quote,
        IndexQuote("2026-01-02T09:15:05+05:30", "NIFTY", 22000),
        IndexQuote("2026-01-02T09:18:00+05:30", "NIFTY", 22030),
        IndexQuote("2026-01-02T09:19:59+05:30", "NIFTY", 22010),
    ])
    assert engine.processed_events == 4

    # Any later event (here an option quote) closes the 09:15 candle at 09:20.
    engine.process_event(nifty_ce("2026-01-02T09:20:01+05:30", 9.5, 10.5))

    from app.models import MarketCandle

    with sessions() as session:
        candle = session.execute(select(MarketCandle)).scalar_one()
    assert (candle.timestamp, candle.open, candle.high, candle.low, candle.close) == (
        "2026-01-02T09:15:00+05:30", 22000, 22030, 22000, 22010,
    )


def test_candle_events_are_recorded(tmp_path):
    engine, sessions = make_engine(tmp_path, "candles.db")
    run_events(engine, [event for event in load_fixture(FIXTURE) if isinstance(event, CandleClosed)][:2])

    from app.models import MarketCandle

    with sessions() as session:
        assert len(session.execute(select(MarketCandle)).scalars().all()) == 2


def test_live_adapter_is_hard_disabled():
    adapter = DisabledLiveBrokerAdapter()
    with pytest.raises(LiveTradingDisabled):
        adapter.place_order(None, None)


def test_risk_manager_blocks_after_daily_loss_limit():
    risk = DefaultRiskManager(max_daily_loss=100)
    assert risk.check_daily_limits(-99.99)[0] is True
    allowed, reason = risk.check_daily_limits(-100)
    assert allowed is False
    assert "daily loss limit" in reason
