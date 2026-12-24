"""Simulation (a stored day) and Real (live prices, paper orders) modes."""
import time as clock
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.config import Settings
from app.db import build_database, initialize_database
from app.engine import TradingEngine
from app.history.query import HistoryDB
from app.history.store import HistoryStore, candles_frame
from app.history.upstox import BASE_URL, UpstoxClient
from app.interfaces import FeedStatus, IndexQuote, OptionQuoteData
from app.scheduler import IST
from app.simulation import build_simulation_day, simulation_days, weekly_expiry
from app.upstox_live import LiveFeedError, UpstoxLiveMarketDataProvider, choose_contract

FIXTURE = Path("data/fixtures/replay.json")
FIRST, BREAKOUT = date(2026, 3, 2), date(2026, 3, 3)


def rows(day: date, base: float, step: float, minutes: int = 375) -> list[list]:
    """Flat for the opening range, then ``step`` a minute."""
    out, start = [], datetime(day.year, day.month, day.day, 9, 15, tzinfo=IST)
    for n in range(minutes):
        price = base + max(0, n - 14) * step
        out.append([(start + timedelta(minutes=n)).isoformat(), price, price + 2, price - 2, price + step / 2, 0, 0])
    return out


@pytest.fixture
def history(tmp_path, monkeypatch):
    root = tmp_path / "history"
    store = HistoryStore(root)
    for index, base, step in (("NIFTY", 25000, 1.0), ("SENSEX", 82000, 0.0)):
        data = rows(FIRST, base, 0) + rows(BREAKOUT, base, step) + rows(date(2026, 3, 4), base, 0, minutes=60)
        store.write_index_month(index, date(2026, 3, 1), candles_frame(data))
    monkeypatch.setenv("TRADEWING_HISTORY_ROOT", str(root))
    return root


def settings(tmp_path, **changes):
    return Settings(database_url=f"sqlite:///{tmp_path / 'app.db'}", fixture_path=FIXTURE, replay_speed=0, auto_start=False, **changes)


def wait_done(client):
    for _ in range(500):
        status = client.get("/api/status").json()
        if status["replay_status"] == "completed":
            return status
        clock.sleep(0.02)
    raise AssertionError(status)


def test_simulation_day_events(history):
    db = HistoryDB(history)
    assert simulation_days(db) == [FIRST, BREAKOUT]  # the 60-minute day is not offered
    day = build_simulation_day(db, BREAKOUT)
    assert day.option_prices == "estimated"
    times = [event.timestamp for event in day.events]
    assert times == sorted(times) and times[0][11:19] == "09:15:00" and times[-1][11:19] == "15:30:00"
    calls = [e for e in day.events if isinstance(e, OptionQuoteData) and e.symbol == "NIFTY-2026-03-10-25000-CE"]
    assert calls[-1].bid > calls[0].bid > 0 and all(e.ask > e.bid for e in calls)  # the index rose all day


def test_weekly_expiry_rules():
    assert weekly_expiry("NIFTY", date(2025, 8, 25)) == date(2025, 8, 28)  # Thursday until August 2025
    assert weekly_expiry("NIFTY", date(2026, 12, 21)) == date(2026, 12, 22)  # Tuesday since
    assert weekly_expiry("NIFTY", date(2026, 12, 22)) == date(2026, 12, 29)  # expiry day trades the next one
    assert weekly_expiry("NIFTY", date(2026, 12, 22), "same_expiry") == date(2026, 12, 22)
    assert weekly_expiry("SENSEX", date(2026, 12, 21)) == date(2026, 12, 24)


def test_simulation_trades_the_chosen_day_and_each_start_is_new(tmp_path, history):
    with TestClient(create_app(settings(tmp_path))) as client:
        assert client.get("/api/simulation/days").json()["days"] == ["2026-03-02", "2026-03-03"]
        first = client.post("/api/simulation/start?day=2026-03-03").json()["run_id"]
        status = wait_done(client)
        assert status["feed_mode"] == "simulation" and status["simulation_day"] == "2026-03-03"
        assert status["option_prices"] == "estimated" and "2026-03-03" in status["run_label"]
        signals = client.get("/api/signals").json()
        assert [(s["index_name"], s["direction"], s["timestamp"][11:16]) for s in signals] == [("NIFTY", "UP", "09:35")]
        trades = client.get("/api/trades").json()
        assert len(trades) == 1 and trades[0]["exit_reason"] == "TARGET"
        nifty = client.get("/api/chart").json()["charts"][0]
        assert len(nifty["candles"]) == 75 and nifty["opening_range"]["until"] == "09:30"
        assert [m["kind"] for m in nifty["marks"]] == ["signal", "exit"]

        second = client.post("/api/simulation/start?day=2026-03-02").json()["run_id"]
        assert second != first
        wait_done(client)
        assert client.get("/api/trades").json() == []  # a flat day: nothing to trade
        assert client.post("/api/simulation/start?day=2026-03-04").status_code == 404


def test_mode_switch(tmp_path, history):
    slow = Settings(database_url=f"sqlite:///{tmp_path / 'm.db'}", fixture_path=FIXTURE, replay_speed=1, auto_start=False)
    with TestClient(create_app(slow)) as client:
        run = client.post("/api/simulation/start?day=2026-03-03").json()["run_id"]
        assert client.post("/api/mode?mode=real").status_code == 409  # stop first
        client.post("/api/simulation/stop")
        assert client.post("/api/mode?mode=real").json()["mode"] == "real"
        status = client.get("/api/status").json()
        assert status["feed_mode"] == "real" and status["run_id"] is None  # no simulated trades shown as real
        assert status["live_order_execution_enabled"] is False
        client.post("/api/mode?mode=simulation")
        assert client.get("/api/status").json()["run_id"] is None  # switching starts from a clean page
        assert client.get(f"/api/status?run_id={run}").json()["run_id"] == run  # the record itself is kept
        assert client.post("/api/mode?mode=other").status_code == 422


# Real mode ---------------------------------------------------------------------------

TODAY = date(2026, 12, 23)


class FakeUpstox:
    def __init__(self):
        self.spot, self.bid, self.status, self.candles = 25000.0, 100.0, 200, []

    def __call__(self, request):
        if self.status != 200:
            return httpx.Response(self.status, json={"status": "error", "errors": [{"message": "no"}]})
        path, key = request.url.path, request.url.params.get("instrument_key", "")
        if path == "/v3/market-quote/ltp":
            data = {
                "NSE_INDEX:Nifty 50": {"instrument_token": "NSE_INDEX|Nifty 50", "last_price": self.spot},
                "BSE_INDEX:SENSEX": {"instrument_token": "BSE_INDEX|SENSEX", "last_price": 82000.0},
            }
        elif path == "/v2/option/contract":
            data = [{"expiry": "2026-12-29", "lot_size": 65 if "Nifty" in key else 20}]
        elif "/intraday/" in path:
            data = {"candles": self.candles}
        else:
            base, step = (25000, 50) if "Nifty" in key else (82000, 100)
            side = {"market_data": {"ltp": self.bid, "bid_price": self.bid, "ask_price": self.bid + 1}}
            data = [{"strike_price": base + step * k, "call_options": side, "put_options": side} for k in range(-10, 11)]
        return httpx.Response(200, json={"status": "success", "data": data})


def live(tmp_path, fake, clock_now):
    client = UpstoxClient("t", http=httpx.Client(base_url=BASE_URL, transport=httpx.MockTransport(fake)), max_retries=0)
    return UpstoxLiveMarketDataProvider(Settings(), client_factory=lambda: client, now=lambda: clock_now[0])


def test_real_mode_paper_trades_on_live_prices(tmp_path):
    fake, now = FakeUpstox(), [datetime(2026, 12, 23, 9, 14, tzinfo=IST)]
    provider = live(tmp_path, fake, now)
    database, sessions = build_database(f"sqlite:///{tmp_path / 'live.db'}")
    initialize_database(database)
    engine = TradingEngine(Settings(), sessions)
    engine.start_run("live", "Live", TODAY.isoformat())
    provider.subscribe(engine.process_event)
    provider._prepare()

    def at(hour, minute, second=0, spot=25000.0, bid=100.0):
        now[0] = datetime(2026, 12, 23, hour, minute, second, tzinfo=IST)
        fake.spot, fake.bid = spot, bid
        provider.poll()

    for minute in range(15, 30):
        at(9, minute, spot=25000 + minute % 3)
    at(9, 30, spot=25001)
    at(9, 34, 55, spot=25020)
    at(9, 35, 0, spot=25020)  # the 09:30 candle closes above the range
    at(9, 40, spot=25060, bid=140)
    at(9, 41, spot=25060, bid=140)
    with sessions() as session:
        trades = engine.journal.trades(session, run_id=engine.run_id)
        assert [(t.option_symbol, t.quantity, t.exit_reason) for t in trades] == [("NIFTY-2026-12-29-25000-CE", 65, "TARGET")]
        assert trades[0].entry_price == 101 and trades[0].exit_price == 140


def test_real_mode_does_not_chase_a_breakout_from_before_the_start(tmp_path):
    fake, now = FakeUpstox(), [datetime(2026, 12, 23, 10, 2, tzinfo=IST)]
    fake.candles = [
        ["2026-12-23T09:40:00+05:30", 1, 25060, 25000, 25050, 0, 0],
        ["2026-12-23T09:20:00+05:30", 1, 25010, 24990, 25000, 0, 0],
        ["2026-12-23T09:15:00+05:30", 1, 25005, 24995, 25000, 0, 0],
    ]
    provider = live(tmp_path, fake, now)
    provider._prepare()
    assert provider.opening_ranges[0] == ("NIFTY", 25010.0, 24990.0, True)
    database, sessions = build_database(f"sqlite:///{tmp_path / 'late.db'}")
    initialize_database(database)
    engine = TradingEngine(Settings(), sessions)
    engine.start_run("live", "Live", TODAY.isoformat())
    engine.seed_opening_range("NIFTY", TODAY.isoformat(), 25010, 24990, True)
    engine.seed_opening_range("SENSEX", TODAY.isoformat(), 25010, 24990, False)
    state = engine.day_state()
    assert state["NIFTY"]["traded"] and not state["SENSEX"]["traded"]


def test_live_feed_reports_failures_and_recovers(tmp_path):
    fake, now, seen = FakeUpstox(), [datetime(2026, 12, 23, 10, 0, tzinfo=IST)], []
    provider = live(tmp_path, fake, now)
    provider.subscribe(seen.append)
    provider._prepare()
    provider._last_data_at = clock.monotonic() - 60
    fake.status = 401
    provider.poll()
    assert len(seen) == 1 and isinstance(seen[0], FeedStatus) and not seen[0].healthy
    assert "login expired" in provider.progress["error"]
    fake.status = 200
    provider.poll()
    assert seen[-1].healthy and provider.progress["error"] is None
    assert any(isinstance(e, IndexQuote) for e in seen)
    now[0] = datetime(2026, 12, 23, 15, 45, tzinfo=IST)
    before = len(seen)
    provider.poll()
    assert len(seen) == before + 1  # after the close: heartbeat only


def test_contract_choice():
    contracts = [{"expiry": "2026-12-22", "lot_size": 65}, {"expiry": "2026-12-29", "lot_size": 65}]
    assert choose_contract(contracts, date(2026, 12, 22), "next_expiry") == ("2026-12-29", 65)
    assert choose_contract(contracts, date(2026, 12, 22), "same_expiry") == ("2026-12-22", 65)
    with pytest.raises(LiveFeedError):
        choose_contract([], TODAY, "next_expiry")
