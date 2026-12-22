"""Live feed tab endpoints: source switch, today's check, live quote, and errors."""

from datetime import date

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import Settings
from app.feed_api import feed_router
from app.feed_check import Bar, FeedError, OptionRow, OptionSnapshot, Quote

TODAY = date.today().isoformat()


class FakeSource:
    def __init__(self, name, price):
        self.name, self.price, self.calls = name, price, 0

    def quote(self, index_name):
        self.calls += 1
        return Quote(self.price, self.price - 50)

    def candles(self, index_name, day, minutes):
        rows = [("09:15", 100, 110, 95, 105), ("09:20", 105, 108, 100, 101), ("09:25", 101, 104, 99, 103),
                ("09:30", 103, 120, 102, 118), ("15:31", 118, 118, 118, 118)]
        return [Bar(f"{TODAY}T{t}:00+05:30", o, h, l, c) for t, o, h, l, c in rows]

    def options(self, index_name, spot, today):
        return OptionSnapshot("2099-01-06", 65, [OptionRow(100, "CE", 5, 4.9, 5.1), OptionRow(100, "PE", 4, 3.9, 4.1)])


def client(settings=None, **factories):
    app = FastAPI()
    app.include_router(feed_router(settings or Settings(), factories))
    return TestClient(app)


def test_default_source_comes_from_the_switch_and_can_be_overridden():
    made = []
    upstox, angel = FakeSource("Upstox", 25000), FakeSource("Angel One", 25001)
    api = client(Settings(live_data_source="upstox"),
                 upstox=lambda s: made.append("upstox") or upstox, angel_one=lambda s: made.append("angel") or angel)
    assert api.get("/api/feed/sources").json()["default"] == "upstox"
    assert api.get("/api/feed/quote").json()["price"] == 25000
    assert api.get("/api/feed/quote?source=angel_one").json()["price"] == 25001
    api.get("/api/feed/quote")
    assert made == ["upstox", "angel"]  # each source logs in once and is reused


def test_check_returns_candles_opening_range_breakout_and_options():
    api = client(upstox=lambda s: FakeSource("Upstox", 118))
    body = api.get("/api/feed/check?index=NIFTY&interval=5").json()
    assert body["source_name"] == "Upstox" and body["quote"] == {"price": 118, "previous_close": 68}
    assert len(body["candles"]) == 4 and body["outside_hours_dropped"] == 1
    assert body["opening_range"]["high"] == 110 and body["opening_range"]["low"] == 95
    assert body["opening_range"]["breakout"] == {"direction": "UP", "time": "09:30", "close": 118}
    assert body["options"]["lot_size"] == 65 and len(body["options"]["rows"]) == 2


def test_missing_login_is_a_clear_503_and_bad_input_is_422():
    def no_login(_settings):
        raise FeedError("Angel One login details are missing")

    api = client(angel_one=no_login)
    response = api.get("/api/feed/quote?source=angel_one")
    assert response.status_code == 503 and "login details are missing" in response.json()["detail"]
    assert client().get("/api/feed/quote?source=zerodha").status_code == 422
    assert client().get("/api/feed/quote?index=BANKNIFTY").status_code == 422


def test_a_failed_request_drops_the_source_so_the_next_one_logs_in_again():
    made = []

    class Expired(FakeSource):
        def quote(self, index_name):
            raise RuntimeError("401 token expired")

    api = client(upstox=lambda s: made.append(1) or Expired("Upstox", 1))
    assert api.get("/api/feed/quote").status_code == 502
    api.get("/api/feed/quote")
    assert len(made) == 2
