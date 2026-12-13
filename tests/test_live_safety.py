"""Phase 1 safeguards for live data: feed health, stale prices, strikes, lots, restarts."""

from datetime import date, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from app import angel_one
from app.angel_one import (
    AngelOneLiveMarketDataProvider,
    Instrument,
    _Chain,
    best_bid_ask,
    choose_expiry,
    find_index_instrument,
    index_options,
    normalize_instrument,
    strikes_around,
)
from app.config import Settings
from app.data import event_time, load_fixture
from app.db import build_database, initialize_database
from app.engine import TradingEngine
from app.interfaces import FeedStatus, OptionQuoteData
from app.models import Event, Position, Signal

FIXTURE = Path("data/fixtures/replay.json")
BREAKOUT_CLOSE = "2026-01-02T09:35:00+05:30"


def make_engine(tmp_path, name="safety.db", **overrides):
    url = f"sqlite:///{tmp_path / name}"
    db_engine, sessions = build_database(url)
    initialize_database(db_engine)
    return TradingEngine(Settings(database_url=url, fixture_path=FIXTURE, **overrides), sessions), sessions


def events_until(moment, before=False):
    events = load_fixture(FIXTURE)
    return [e for e in events if (event_time(e) < moment if before else event_time(e) <= moment)]


def positions(sessions):
    with sessions() as session:
        return {p.index_name: p for p in session.execute(select(Position)).scalars()}


# Feed parsing --------------------------------------------------------------------


def test_bid_and_ask_come_from_depth_whichever_way_the_sides_are_labelled():
    buy = [{"price": 10050}, {"price": 10000}]
    sell = [{"price": 10100}, {"price": 10150}]
    assert best_bid_ask(buy, sell, 101.0) == (100.5, 101.0)
    assert best_bid_ask(sell, buy, 101.0) == (100.5, 101.0)  # swapped labels
    assert best_bid_ask([], None, 99.0) == (99.0, 99.0)  # no depth: last price


def test_index_and_options_match_the_exact_underlying():
    rows = [
        {"token": "1", "symbol": "Nifty 50", "name": "NIFTY", "exch_seg": "NSE", "instrumenttype": "AMXIDX"},
        {"token": "2", "symbol": "NIFTY NEXT 50", "name": "NIFTYNXT50", "exch_seg": "NSE", "instrumenttype": "AMXIDX"},
        {"token": "3", "symbol": "NIFTY26JAN23000CE", "name": "NIFTY", "exch_seg": "NFO", "expiry": "29JAN2026", "strike": "2300000", "lotsize": "75"},
        {"token": "4", "symbol": "NIFTYNXT5026JAN60000CE", "name": "NIFTYNXT50", "exch_seg": "NFO", "expiry": "29JAN2026", "strike": "6000000", "lotsize": "25"},
        {"token": "5", "symbol": "NIFTY26JANFUT", "name": "NIFTY", "exch_seg": "NFO", "expiry": "29JAN2026", "instrumenttype": "FUTIDX"},
    ]
    instruments = [normalize_instrument(row) for row in rows]
    assert find_index_instrument(instruments, "NIFTY").token == "1"
    options = index_options(instruments, "NIFTY", date(2026, 1, 5))
    assert [item.token for item in options] == ["3"]
    assert options[0].lot_size == 75


def test_expiry_day_switches_to_the_next_expiry():
    def option(expiry):
        return Instrument("t", "s", "NIFTY", "NFO", "OPTIDX", expiry, 23000, "CE")

    options = [option(date(2026, 1, 6)), option(date(2026, 1, 13))]
    assert choose_expiry(options, date(2026, 1, 5), "next_expiry") == date(2026, 1, 6)
    assert choose_expiry(options, date(2026, 1, 6), "next_expiry") == date(2026, 1, 13)
    assert choose_expiry(options, date(2026, 1, 6), "same_expiry") == date(2026, 1, 6)


def test_strike_window_is_counted_on_each_side():
    strikes = [22800 + 50 * i for i in range(20)]
    assert strikes_around(strikes, 23010, 2) == {22900, 22950, 23000, 23050, 23100}


class FakeSocket:
    def __init__(self):
        self.calls = []

    def subscribe(self, _correlation, mode, tokens):
        self.calls.append(("subscribe", mode, tokens[0]["tokens"]))

    def unsubscribe(self, _correlation, mode, tokens):
        self.calls.append(("unsubscribe", mode, tokens[0]["tokens"]))


def test_strikes_follow_the_index_once_it_moves_two_strikes():
    provider = AngelOneLiveMarketDataProvider(Settings(market_data_provider="angel_one", angel_option_strike_window=1))
    options = [
        Instrument(str(strike), f"N{strike}CE", "NIFTY", "NFO", "OPTIDX", date(2026, 1, 8), float(strike), "CE")
        for strike in range(22800, 23300, 50)
    ]
    subscribed = {"22950", "23000", "23050"}
    provider._chains["NIFTY"] = _Chain("NIFTY", options, 50.0, 23000.0, set(subscribed))
    provider._websocket, provider._connected = FakeSocket(), True

    provider._follow_spot("NIFTY", 23060)  # moved 60 < 2 strikes: nothing happens
    assert provider._websocket.calls == []

    provider._follow_spot("NIFTY", 23110)  # moved 110: re-centre on 23100
    assert provider._chains["NIFTY"].subscribed == {"23050", "23100", "23150"}
    assert ("subscribe", 3, ["23100", "23150"]) in provider._websocket.calls
    assert ("unsubscribe", 3, ["22950", "23000"]) in provider._websocket.calls


def test_feed_is_unhealthy_when_disconnected_or_silent_in_market_hours():
    provider = AngelOneLiveMarketDataProvider(Settings(market_data_provider="angel_one", feed_stale_seconds=20))
    market = datetime.fromisoformat("2026-01-05T10:00:00+05:30")
    evening = datetime.fromisoformat("2026-01-05T18:00:00+05:30")
    assert provider._health(market) == (False, "disconnected")
    provider._connected = True
    provider._last_data_at = angel_one.wall_time.monotonic() - 60
    healthy, reason = provider._health(market)
    assert not healthy and "no prices" in reason
    assert provider._health(evening) == (True, "")  # quiet after hours is normal


def test_supervisor_reconnects_and_logs_in_again_after_repeated_failures(monkeypatch):
    provider = AngelOneLiveMarketDataProvider(Settings(market_data_provider="angel_one"))
    monkeypatch.setattr(angel_one, "RECONNECT_MAX_DELAY", 0)
    attempts, logins = [], []

    class DroppingSocket:
        def connect(self):
            attempts.append(1)
            if len(attempts) >= 4:
                provider._stop_event.set()
            raise ConnectionError("network down")

    monkeypatch.setattr(provider, "_new_websocket", lambda: DroppingSocket())
    monkeypatch.setattr(provider, "_login", lambda: logins.append(1))
    provider._supervise()

    assert len(attempts) == 4
    assert len(logins) == 1  # after the third failure
    assert provider._reconnects == 3
    assert "network down" in provider._last_error


# Engine guards ---------------------------------------------------------------------


def test_feed_down_blocks_the_entry_and_the_next_candle_retries(tmp_path):
    engine, sessions = make_engine(tmp_path)
    for event in events_until(BREAKOUT_CLOSE, before=True):
        engine.process_event(event)
    engine.process_event(FeedStatus("2026-01-02T09:34:30+05:30", healthy=False, reason="disconnected"))
    for event in events_until(BREAKOUT_CLOSE):
        if event_time(event) == BREAKOUT_CLOSE:
            engine.process_event(event)
    assert positions(sessions) == {}

    engine.process_event(FeedStatus("2026-01-02T09:39:00+05:30", healthy=True))
    for event in load_fixture(FIXTURE):
        if event_time(event) == "2026-01-02T09:40:00+05:30":
            engine.process_event(event)

    opened = positions(sessions)
    # Both indices still closed beyond their ranges at 09:40, so both retried then.
    assert set(opened) == {"NIFTY", "SENSEX"}
    assert {p.entry_time for p in opened.values()} == {"2026-01-02T09:40:00+05:30"}
    with sessions() as session:
        kinds = [e.event_type for e in session.execute(select(Event)).scalars()]
    assert "FEED_DOWN" in kinds and "FEED_UP" in kinds


def test_stale_option_quote_blocks_the_entry_and_is_recorded_once(tmp_path):
    engine, sessions = make_engine(tmp_path, max_quote_age_seconds=15)
    stale_quotes_dropped = [
        e for e in events_until(BREAKOUT_CLOSE)
        if not (isinstance(e, OptionQuoteData) and event_time(e) == BREAKOUT_CLOSE)
    ]
    for event in stale_quotes_dropped:  # newest option prices are from 09:30, 5 minutes old
        engine.process_event(event)
    assert positions(sessions) == {}
    with sessions() as session:
        blocked = session.execute(select(Signal).where(Signal.status == "BLOCKED")).scalars().all()
        messages = [e.message for e in session.execute(select(Event).where(Event.event_type == "SIGNAL_BLOCKED")).scalars()]
    assert len(blocked) == 2  # one per index
    assert all("old" in message for message in messages)


def test_entry_is_skipped_when_the_nearest_strike_is_far_from_spot(tmp_path):
    engine, sessions = make_engine(tmp_path)
    for event in events_until(BREAKOUT_CLOSE, before=True):
        engine.process_event(event)
    # Only far-away NIFTY strikes are quoted: 22000 and 22050 against a 22040 close is fine,
    # so leave just 21800 and 21850 in the book.
    engine.quote_book = {k: v for k, v in engine.quote_book.items() if not k.startswith("NIFTY")}
    for strike in (21800, 21850):
        quote = OptionQuoteData(BREAKOUT_CLOSE, "NIFTY", "2026-01-08", strike, "CE", 200.0, 201.0, 200.5)
        engine.quote_book[quote.symbol] = quote
    for event in events_until(BREAKOUT_CLOSE):
        if event_time(event) == BREAKOUT_CLOSE and not (isinstance(event, OptionQuoteData) and event.index_name == "NIFTY"):
            engine.process_event(event)
    assert "NIFTY" not in positions(sessions)
    with sessions() as session:
        messages = [e.message for e in session.execute(select(Event).where(Event.event_type == "SIGNAL_BLOCKED")).scalars()]
    assert any("from spot" in message for message in messages)


def test_quantity_is_lots_times_lot_size(tmp_path):
    engine, sessions = make_engine(tmp_path, max_position_quantity=2)
    for event in events_until(BREAKOUT_CLOSE):
        if isinstance(event, OptionQuoteData):
            event = OptionQuoteData(**{**event.__dict__, "lot_size": 75 if event.index_name == "NIFTY" else 20})
        engine.process_event(event)
    opened = positions(sessions)
    assert opened["NIFTY"].quantity == 150
    assert opened["SENSEX"].quantity == 40


def test_heartbeat_squares_off_at_1515_even_without_prices(tmp_path):
    engine, sessions = make_engine(tmp_path)
    for event in events_until(BREAKOUT_CLOSE):
        engine.process_event(event)
    assert all(p.status == "OPEN" for p in positions(sessions).values())

    engine.process_event(FeedStatus("2026-01-02T15:15:05+05:30", healthy=True))

    assert {p.exit_reason for p in positions(sessions).values()} == {"SQUARE_OFF"}


def test_restart_mid_day_restores_the_opening_range_and_traded_flag(tmp_path):
    url = f"sqlite:///{tmp_path / 'restart.db'}"
    db_engine, sessions = build_database(url)
    initialize_database(db_engine)
    settings = Settings(database_url=url, fixture_path=FIXTURE)

    first = TradingEngine(settings, sessions)
    run_id = first.start_run("live", "Live 2026-01-02", "2026-01-02")
    for event in events_until("2026-01-02T09:30:00+05:30"):  # only the opening range
        first.process_event(event)

    # The process restarts: a fresh engine resumes the same day's run.
    second = TradingEngine(settings, sessions)
    second.start_run("live", "Live 2026-01-02", "2026-01-02", resume_run_id=run_id)
    for event in load_fixture(FIXTURE):
        if "2026-01-02T09:30:00+05:30" < event_time(event) <= BREAKOUT_CLOSE:
            second.process_event(event)
    assert set(positions(sessions)) == {"NIFTY", "SENSEX"}  # range survived, breakout traded

    # Restart again after the entries: the traded flag stops a second entry.
    third = TradingEngine(settings, sessions)
    third.start_run("live", "Live 2026-01-02", "2026-01-02", resume_run_id=run_id)
    assert third.strategy.is_traded("NIFTY", "2026-01-02")
    assert third.strategy.is_traded("SENSEX", "2026-01-02")
