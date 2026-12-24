from datetime import date, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from app.api import create_app
from app.config import Settings
from app.history.store import HistoryStore, candles_frame
from app.history.upstox import IST


def day_rows(day: date, base: float, minutes: int = 375, start=(9, 15), step: float = 1.0) -> list[list]:
    """Upstox-style rows (newest first): price rises ``step`` a minute from ``base``."""
    rows = []
    first = datetime(day.year, day.month, day.day, *start, tzinfo=IST)
    for n in range(minutes):
        price = base + n * step
        rows.append([(first + timedelta(minutes=n)).isoformat(), price, price + 1, price - 1, price + 0.5, 0, 0])
    return list(reversed(rows))


def client_with_history(tmp_path, monkeypatch) -> TestClient:
    root = tmp_path / "history"
    store = HistoryStore(root)
    rows = day_rows(date(2026, 3, 2), 22000) + day_rows(date(2026, 3, 3), 22400)
    rows += day_rows(date(2026, 3, 3), 23000, minutes=8, start=(9, 7))  # pre-open candles: hidden
    rows += day_rows(date(2026, 3, 4), 22500, minutes=60, start=(18, 0))  # evening special session
    store.write_index_month("NIFTY", date(2026, 3, 1), candles_frame(rows))
    monkeypatch.setenv("TRADEWING_HISTORY_ROOT", str(root))
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'app.db'}", fixture_path=Path("data/fixtures/replay.json"), replay_source="fixture")
    return TestClient(create_app(settings))


def test_summary_and_daily(tmp_path, monkeypatch):
    client = client_with_history(tmp_path, monkeypatch)
    summary = client.get("/api/history/summary").json()
    assert summary["indices"] == [{
        "index": "NIFTY", "first_day": "2026-03-02", "last_day": "2026-03-04", "days": 3,
        "candles": 375 * 2 + 8 + 60, "option_expiries": 0, "option_contracts": 0,
    }]
    daily = client.get("/api/history/daily", params={"index": "NIFTY"}).json()["days"]
    # The evening-only session has no regular-hours candles, so it is not a daily bar.
    assert [d["day"] for d in daily] == ["2026-03-02", "2026-03-03"]
    assert daily[1]["open"] == 22400 and daily[1]["close"] == 22400 + 374 + 0.5


def test_day_groups_candles_and_finds_the_opening_range(tmp_path, monkeypatch):
    client = client_with_history(tmp_path, monkeypatch)
    body = client.get("/api/history/day", params={"index": "NIFTY", "day": "2026-03-03", "interval": 15}).json()
    assert body["outside_hours_dropped"] == 8
    assert len(body["candles"]) == 25
    assert body["candles"][0] == {"t": "09:15", "o": 22400, "h": 22415, "l": 22399, "c": 22414.5}
    orb = body["opening_range"]
    assert orb["until"] == "09:30" and orb["high"] == 22415 and orb["low"] == 22399
    assert orb["breakout"] == {"direction": "UP", "time": "09:30"}
    assert body["stats"]["prev_close"] == 22000 + 374 + 0.5
    assert body["prev_day"] == "2026-03-02" and body["next_day"] == "2026-03-04"


def test_special_session_and_errors(tmp_path, monkeypatch):
    client = client_with_history(tmp_path, monkeypatch)
    body = client.get("/api/history/day", params={"index": "NIFTY", "day": "2026-03-04", "interval": 30}).json()
    assert body["special_session"] is True and body["opening_range"] is None
    assert [c["t"] for c in body["candles"]] == ["18:00", "18:30"]
    assert client.get("/api/history/day", params={"index": "NIFTY", "day": "2026-03-05"}).status_code == 404
    assert client.get("/api/history/day", params={"index": "NIFTY", "day": "2026-03-03", "interval": 7}).status_code == 400


def test_empty_history_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADEWING_HISTORY_ROOT", str(tmp_path / "nothing"))
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'app.db'}", fixture_path=Path("data/fixtures/replay.json"), replay_source="fixture")
    client = TestClient(create_app(settings))
    assert client.get("/api/history/summary").json()["indices"] == []
    assert client.get("/api/history/day", params={"index": "NIFTY", "day": "2026-03-03"}).status_code == 404
