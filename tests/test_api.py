from pathlib import Path

from fastapi.testclient import TestClient

from app.api import create_app
from app.config import Settings


def test_dashboard_and_read_endpoints(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'api.db'}",
        fixture_path=Path("data/fixtures/replay.json"),
        replay_delay_seconds=0,
    )
    client = TestClient(create_app(settings))

    dashboard = client.get("/")
    assert dashboard.status_code == 200
    assert "TradeWing" in dashboard.text

    status = client.get("/api/status")
    assert status.status_code == 200
    assert status.json()["mode"] == "paper"
    assert status.json()["replay_status"] == "stopped"

    config = client.get("/api/config")
    assert config.status_code == 200
    assert config.json()["opening_range_minutes"] == 15

    assert client.get("/api/signals").json() == []
    assert client.get("/api/positions").json() == []
    assert client.get("/api/trades").json() == []


def test_angel_one_start_reports_missing_configuration(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'angel.db'}",
        fixture_path=Path("data/fixtures/replay.json"),
        market_data_provider="angel_one",
    )
    client = TestClient(create_app(settings), raise_server_exceptions=False)

    response = client.post("/api/simulation/start")

    assert response.status_code == 503
    assert "missing Angel One environment variables" in response.json()["detail"]
