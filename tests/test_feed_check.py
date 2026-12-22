"""Live feed checker: the source switch, Upstox responses (shaped like the real ones) and the summary."""

from datetime import date, datetime

import httpx
import pytest

from app.config import Settings, live_data_source_name
from app.feed_check import (
    IST, AngelOneSource, Bar, FeedError, UpstoxSource, first_breakout, main, market_open, opening_range, watch,
)
from app.history.upstox import UpstoxClient

TODAY = date.today()


def candle(clock, o, h, l, c):
    return [f"{TODAY}T{clock}:00+05:30", o, h, l, c, 0, 0]


# Upstox sends newest first, and includes a few candles after the close.
CANDLES = [
    candle("15:32", 25466, 25467, 25465, 25465),
    candle("09:35", 25440, 25445, 25400, 25410),
    candle("09:30", 25455, 25460, 25445, 25450),
    candle("09:25", 25470, 25500, 25450, 25455),
    candle("09:20", 25560, 25600, 25460, 25470),
    candle("09:15", 25570, 25609, 25500, 25560),
]
CONTRACTS = [{"expiry": TODAY.isoformat(), "lot_size": 65}, {"expiry": "2099-01-06", "lot_size": 65}]
CHAIN = [
    {"strike_price": s, "call_options": {"market_data": {"ltp": 100 + i, "bid_price": 99 + i, "ask_price": 101 + i, "oi": 10}},
     "put_options": {"market_data": {"ltp": 90 - i, "bid_price": 89 - i, "ask_price": 91 - i, "oi": 10}}}
    for i, s in enumerate((25300, 25350, 25400, 25450, 25500))
]


def upstox(requests):
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if path == "/v3/market-quote/ltp":
            data = {"NSE_INDEX:Nifty 50": {"last_price": 25410.0, "cp": 25500.0}}
        elif path.startswith("/v3/historical-candle/intraday/"):
            data = {"candles": CANDLES}
        elif path == "/v2/option/contract":
            data = CONTRACTS
        elif path == "/v2/option/chain":
            data = CHAIN
        else:
            return httpx.Response(404, json={"status": "error", "errors": [{"message": "unknown"}]})
        return httpx.Response(200, json={"status": "success", "data": data})

    client = UpstoxClient("token", http=httpx.Client(base_url="https://api.upstox.com", transport=httpx.MockTransport(handler)))
    return UpstoxSource(client)


def test_switch_accepts_both_sources_and_common_spellings():
    assert live_data_source_name("Upstox") == "upstox"
    assert live_data_source_name("angel") == "angel_one"
    assert live_data_source_name("angel-one") == "angel_one"
    with pytest.raises(ValueError):
        live_data_source_name("zerodha")


def test_upstox_today_end_to_end(tmp_path, capsys):
    requests = []
    code = main(["--out", str(tmp_path)], Settings(), upstox(requests))
    out = capsys.readouterr().out
    assert code == 0
    assert "Source: Upstox" in out
    assert "Last price:      25,410.00  (-90.00 from yesterday's close)" in out
    assert "Candles:         5  (09:15 to 09:35)" in out and "1 candles outside 09:15–15:30 left out" in out
    assert "Opening range:   25,450.00 – 25,609.00" in out
    assert "DOWN at 09:35" in out and "buy a PE" in out
    # Expiry day: the next expiry is used, with its lot size, and the strikes around 25,410.
    assert "expiry 2099-01-06, lot size 65" in out
    assert [r.url.params["expiry_date"] for r in requests if r.url.path == "/v2/option/chain"] == ["2099-01-06"]
    assert "25350   CE" in out and "25450   PE" in out and "25300" not in out
    assert (tmp_path / f"upstox_NIFTY_{TODAY}_1min.csv").read_text().count("\n") == 6


def test_angel_source_reads_ltp_and_candles():
    class Smart:
        def ltpData(self, exchange, symbol, token):
            assert (exchange, token) == ("NSE", "99926000")
            return {"data": {"ltp": 25410.0, "close": 25500.0}}

        def getCandleData(self, params):
            assert params["interval"] == "FIVE_MINUTE"
            return {"status": True, "data": [[f"{TODAY}T09:15:00+05:30", 1, 2, 0.5, 1.5, 10]]}

    source = AngelOneSource(Smart())
    assert source.quote("NIFTY").price == 25410.0
    assert source.candles("NIFTY", TODAY, 5)[0].close == 1.5
    with pytest.raises(FeedError):
        source.candles("NIFTY", TODAY, 2)


def test_switch_picks_angel_and_names_missing_login(capsys):
    settings = Settings(live_data_source="angel_one", angel_api_key="", angel_client_code="", angel_pin="", angel_totp_secret="")
    assert main([], settings) == 1
    assert "api_key, client_code, pin, totp_secret" in capsys.readouterr().err


def test_opening_range_and_breakout_helpers():
    bars = [Bar(f"{TODAY}T{t}:00+05:30", o, h, l, c) for t, o, h, l, c in (
        ("09:15", 10, 12, 9, 11), ("09:25", 11, 13, 10, 12), ("09:30", 12, 12.5, 11, 12), ("09:35", 12, 15, 12, 14),
    )]
    assert opening_range(bars) == (13, 9)
    assert first_breakout(bars, 13, 9)[0] == "UP"


def test_watch_polls_until_time_is_up(capsys):
    requests = []
    reads = watch(upstox(requests), "NIFTY", seconds=0.05, every=0.01, sleep=lambda _s: None,
                  now=lambda: datetime(2026, 12, 21, 21, 0, tzinfo=IST))
    assert reads >= 1 and "Market is closed now" in capsys.readouterr().out
    assert market_open(datetime(2026, 12, 21, 11, 0, tzinfo=IST)) and not market_open(datetime(2026, 12, 20, 11, 0, tzinfo=IST))
