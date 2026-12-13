from datetime import date, datetime, timedelta

import httpx
import pytest

from app.history.downloader import download_index, download_options, expiry_windows, select_strikes
from app.history.query import HistoryDB
from app.history.settings import HistorySettings
from app.history.store import HistoryStore, candles_frame
from app.history.upstox import (
    IST,
    PlanRequiredError,
    RateLimiter,
    UpstoxClient,
    UpstoxError,
    load_saved_token,
    save_token,
    token_expiry,
)

EXPIRIES = ["2026-03-05", "2026-03-12", "2026-03-19"]


def minute_rows(day: date, base: float, count: int = 3) -> list[list]:
    """Upstox-style rows, newest first, starting 09:15 IST."""
    rows = []
    for minute in range(count):
        stamp = datetime(day.year, day.month, day.day, 9, 15 + minute, tzinfo=IST).isoformat()
        price = base + minute
        rows.append([stamp, price, price + 2, price - 2, price + 1, 100, 0])
    return list(reversed(rows))


def trading_days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=n) for n in range((end - start).days + 1) if (start + timedelta(days=n)).weekday() < 5]


class FakeUpstox:
    """Just enough of the Upstox API for the downloaders. Index trades 22,000-22,100."""

    def __init__(self, plan: bool = True, fail_first_with_429: bool = False):
        self.plan = plan
        self.fail_first_with_429 = fail_first_with_429
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        if self.fail_first_with_429:
            self.fail_first_with_429 = False
            return httpx.Response(429, json={"status": "error", "errors": [{"errorCode": "UDAPI10005", "message": "Too many requests"}]})
        if path.startswith("/v3/historical-candle/"):
            parts = path.split("/")
            to_day, from_day = date.fromisoformat(parts[-2]), date.fromisoformat(parts[-1])
            rows = [row for day in trading_days(from_day, to_day) for row in minute_rows(day, 22000 + day.day)]
            return ok({"candles": rows})
        if path.startswith("/v2/expired-instruments/") and not self.plan:
            return httpx.Response(403, json={"status": "error", "errors": [{"errorCode": "UDAPI1149", "message": "Upstox Plus only"}]})
        if path == "/v2/expired-instruments/expiries":
            return ok(EXPIRIES)
        if path == "/v2/expired-instruments/option/contract":
            expiry = request.url.params["expiry_date"]
            return ok([
                {
                    "instrument_key": f"NSE_FO|{int(strike)}{kind}|{expiry}",
                    "strike_price": strike,
                    "instrument_type": kind,
                    "lot_size": 75,
                    "trading_symbol": f"NIFTY {int(strike)} {kind}",
                    "weekly": True,
                }
                for strike in range(21000, 23050, 50)
                for kind in ("CE", "PE")
            ])
        if path.startswith("/v2/expired-instruments/historical-candle/"):
            parts = path.split("/")
            to_day, from_day = date.fromisoformat(parts[-2]), date.fromisoformat(parts[-1])
            return ok({"candles": [row for day in trading_days(from_day, to_day) for row in minute_rows(day, 50, 2)]})
        return httpx.Response(404, json={"status": "error", "errors": [{"errorCode": "X", "message": path}]})


def ok(data) -> httpx.Response:
    return httpx.Response(200, json={"status": "success", "data": data})


def make_client(fake: FakeUpstox) -> UpstoxClient:
    http = httpx.Client(base_url="https://api.upstox.com", transport=httpx.MockTransport(fake))
    return UpstoxClient("token", http=http, limiter=RateLimiter(windows=((1000, 1.0),)), sleep=lambda _: None)


def test_candles_frame_sorts_oldest_first_in_ist():
    frame = candles_frame(minute_rows(date(2026, 3, 2), 100))
    assert list(frame["close"]) == [101, 102, 103]
    assert str(frame["ts"].dt.tz) == "Asia/Kolkata"


def test_index_download_writes_months_and_skips_finished_ones(tmp_path):
    fake = FakeUpstox()
    client, store = make_client(fake), HistoryStore(tmp_path)

    first = download_index(client, store, "NIFTY", date(2026, 1, 10), date(2026, 2, 20), today=date(2026, 3, 1), progress=lambda _: None)
    assert first.files_written == 2
    assert store.index_path("NIFTY", date(2026, 1, 1)).exists()
    # The whole month is fetched, not just from the 10th, so the month file is complete.
    assert any(path.endswith("/2026-01-31/2026-01-01") for path in fake.paths)

    calls = len(fake.paths)
    again = download_index(client, store, "NIFTY", date(2026, 1, 10), date(2026, 2, 20), today=date(2026, 3, 1), progress=lambda _: None)
    assert again.skipped == 2 and len(fake.paths) == calls


def test_current_month_is_refreshed_every_run(tmp_path):
    fake = FakeUpstox()
    client, store = make_client(fake), HistoryStore(tmp_path)
    download_index(client, store, "NIFTY", date(2026, 3, 1), date(2026, 3, 10), today=date(2026, 3, 10), progress=lambda _: None)
    summary = download_index(client, store, "NIFTY", date(2026, 3, 1), date(2026, 3, 10), today=date(2026, 3, 10), progress=lambda _: None)
    assert summary.files_written == 1 and summary.skipped == 0


def test_expiry_windows_cover_days_each_expiry_was_nearest():
    expiries = [date.fromisoformat(value) for value in EXPIRIES]
    windows = expiry_windows(expiries, expiries[1:])
    assert windows[date(2026, 3, 12)] == (date(2026, 3, 6), date(2026, 3, 12))
    assert expiry_windows(expiries, expiries[:1])[date(2026, 3, 5)] == (date(2026, 2, 27), date(2026, 3, 5))


def test_select_strikes_keeps_range_plus_n_steps():
    contracts = [{"strike_price": s, "instrument_type": t} for s in range(21000, 23050, 50) for t in ("CE", "PE")]
    selected = select_strikes(contracts, low=22010, high=22090, strikes_around=2)
    assert sorted({c["strike_price"] for c in selected}) == [21950, 22000, 22050, 22100, 22150]
    assert len(selected) == 10


def test_option_download_fetches_only_near_money_contracts_and_resumes(tmp_path):
    fake = FakeUpstox()
    client, store = make_client(fake), HistoryStore(tmp_path)

    summary = download_options(client, store, "NIFTY", strikes_around=2, today=date(2026, 3, 13), progress=lambda _: None)

    # Expiries before "today": 03-05 and 03-12. The index trades about 22,000-22,100 in the fake.
    assert summary.files_written > 0
    assert store.contracts_path("NIFTY", date(2026, 3, 12)).exists()
    strikes = {float(path.stem.split("_")[1]) for path in (tmp_path / "options" / "NIFTY" / "2026-03-12").glob("*.parquet")}
    assert min(strikes) >= 21900 and max(strikes) <= 22250
    candle_calls = [p for p in fake.paths if p.startswith("/v2/expired-instruments/historical-candle/")]
    assert all(p.endswith("/2026-03-12/2026-03-06") for p in candle_calls if "|2026-03-12" in p)

    calls = len(fake.paths)
    again = download_options(client, store, "NIFTY", strikes_around=2, today=date(2026, 3, 13), progress=lambda _: None)
    new_calls = fake.paths[calls:]
    assert again.files_written == 0
    assert not any("historical-candle" in p or "option/contract" in p for p in new_calls)


def test_plan_error_is_reported_clearly(tmp_path):
    client = make_client(FakeUpstox(plan=False))
    with pytest.raises(PlanRequiredError):
        download_options(client, HistoryStore(tmp_path), "NIFTY", today=date(2026, 3, 13), progress=lambda _: None)


def test_rate_limit_response_is_retried():
    client = make_client(FakeUpstox(fail_first_with_429=True))
    assert client.expiries("NSE_INDEX|Nifty 50")[0] == date(2026, 3, 5)
    assert client.requests_made == 2


def test_other_errors_are_raised():
    client = make_client(FakeUpstox())
    with pytest.raises(UpstoxError):
        client._get("/v2/unknown")


def test_rate_limiter_waits_when_a_window_is_full():
    now = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(windows=((2, 1.0), (3, 60.0)), clock=lambda: now[0], sleep=sleep)
    for _ in range(3):
        limiter.acquire()
    assert sleeps == [1.0]  # third call waits for the 1-second window
    limiter.acquire()
    assert now[0] == pytest.approx(60.0)  # fourth call waits for the 60-second window


def test_token_expires_at_0330_ist_and_is_cached(tmp_path):
    assert token_expiry(datetime(2026, 3, 4, 10, 0, tzinfo=IST)) == datetime(2026, 3, 5, 3, 30, tzinfo=IST)
    assert token_expiry(datetime(2026, 3, 4, 2, 30, tzinfo=IST)) == datetime(2026, 3, 4, 3, 30, tzinfo=IST)

    settings = HistorySettings(history_root=tmp_path)
    save_token(settings, "abc", datetime(2026, 3, 4, 10, 0, tzinfo=IST))
    assert load_saved_token(settings, now=datetime(2026, 3, 5, 3, 0, tzinfo=IST)) == "abc"
    assert load_saved_token(settings, now=datetime(2026, 3, 5, 3, 31, tzinfo=IST)) is None
    assert oct(settings.token_file.stat().st_mode)[-3:] == "600"


def test_duckdb_views_answer_coverage_and_day_queries(tmp_path):
    fake = FakeUpstox()
    client, store = make_client(fake), HistoryStore(tmp_path)
    download_options(client, store, "NIFTY", strikes_around=1, today=date(2026, 3, 13), progress=lambda _: None)

    db = HistoryDB(tmp_path)
    coverage = db.coverage()
    assert coverage.loc[0, "index_name"] == "NIFTY"
    assert coverage.loc[0, "expiries"] == 2

    day = date(2026, 3, 9)
    assert len(db.index_day("NIFTY", day)) == 3
    assert db.nearest_expiry("NIFTY", day) == date(2026, 3, 12)
    options = db.options_day("NIFTY", day)
    assert not options.empty and set(options["option_type"]) == {"CE", "PE"}


def test_empty_store_is_queryable(tmp_path):
    assert HistoryDB(tmp_path).coverage().empty
