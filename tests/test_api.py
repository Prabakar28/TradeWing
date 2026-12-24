import pytest
from pathlib import Path

from fastapi.testclient import TestClient

from app.api import create_app
from app.config import Settings


def test_dashboard_and_read_endpoints(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'api.db'}",
        fixture_path=Path("data/fixtures/replay.json"),
        replay_speed=0,
        replay_source="fixture",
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
        auto_start=False,
    )
    client = TestClient(create_app(settings), raise_server_exceptions=False)

    response = client.post("/api/simulation/start")

    assert response.status_code == 503
    assert "missing Angel One environment variables" in response.json()["detail"]


def _wait_for_completion(client):
    import time

    for _ in range(200):
        status = client.get("/api/status").json()
        if status["replay_status"] == "completed":
            return status
        time.sleep(0.02)
    raise AssertionError(f"replay did not complete: {status}")


def _replay_settings(tmp_path, name):
    return Settings(
        database_url=f"sqlite:///{tmp_path / name}",
        fixture_path=Path("data/fixtures/replay.json"),
        replay_speed=0,
        replay_source="fixture",
    )


def test_each_replay_is_its_own_run_and_nothing_is_deleted(tmp_path):
    with TestClient(create_app(_replay_settings(tmp_path, "runs.db"))) as client:
        first_run = client.post("/api/simulation/start").json()["run_id"]
        first = _wait_for_completion(client)
        assert first["closed_trades"] == 2

        # Start after a finished replay plays the day again as a new run.
        second_run = client.post("/api/simulation/start").json()["run_id"]
        assert second_run != first_run
        second = _wait_for_completion(client)

        # The current run shows only its own trades, with the same result as the first.
        assert second["closed_trades"] == 2
        assert second["realized_pnl"] == first["realized_pnl"]
        assert len(client.get("/api/trades").json()) == 2

        # The first run is untouched and still readable.
        assert len(client.get(f"/api/trades?run_id={first_run}").json()) == 2
        runs = client.get("/api/runs").json()
        assert runs["current_run_id"] == second_run
        assert {(run["id"], run["status"], run["trade_count"]) for run in runs["runs"]} == {
            (first_run, "completed", 2),
            (second_run, "completed", 2),
        }


def test_replay_again_starts_a_new_run(tmp_path):
    with TestClient(create_app(_replay_settings(tmp_path, "restart.db"))) as client:
        first_run = client.post("/api/simulation/start").json()["run_id"]
        _wait_for_completion(client)
        restarted = client.post("/api/simulation/restart").json()
        assert restarted["run_id"] != first_run
        _wait_for_completion(client)
        assert len(client.get("/api/runs").json()["runs"]) == 2


def test_delete_run_removes_only_that_run(tmp_path):
    with TestClient(create_app(_replay_settings(tmp_path, "delete.db"))) as client:
        first_run = client.post("/api/simulation/start").json()["run_id"]
        _wait_for_completion(client)
        second_run = client.post("/api/simulation/start").json()["run_id"]
        _wait_for_completion(client)

        assert client.delete(f"/api/runs/{first_run}").status_code == 200
        assert client.get(f"/api/trades?run_id={first_run}").status_code == 404
        assert len(client.get(f"/api/trades?run_id={second_run}").json()) == 2
        assert client.delete("/api/runs/999").status_code == 404


def test_replay_runs_on_a_database_that_already_holds_its_candles(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'existing.db'}",
        fixture_path=Path("data/fixtures/replay.json"),
        replay_speed=0,
        replay_source="fixture",
    )
    with TestClient(create_app(settings)) as client:
        client.post("/api/simulation/start")
        _wait_for_completion(client)

    # A server restart against the same database replays the same candles again.
    with TestClient(create_app(settings)) as client:
        client.post("/api/simulation/start")
        status = _wait_for_completion(client)
        assert status["progress"]["current"] == status["progress"]["total"]


def test_replay_again_is_refused_for_live_feed(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'live.db'}",
        fixture_path=Path("data/fixtures/replay.json"),
        market_data_provider="angel_one",
        auto_start=False,
    )
    client = TestClient(create_app(settings))
    assert client.post("/api/simulation/restart").status_code == 409


def test_records_from_before_runs_are_kept_under_a_legacy_run(tmp_path):
    import sqlite3

    db = tmp_path / "old.db"
    connection = sqlite3.connect(db)
    connection.executescript(
        """
        CREATE TABLE trades (id INTEGER PRIMARY KEY, position_id INTEGER UNIQUE, index_name VARCHAR(32),
            option_symbol VARCHAR(128), entry_time VARCHAR(64), exit_time VARCHAR(64), entry_price FLOAT,
            exit_price FLOAT, quantity INTEGER, exit_reason VARCHAR(32), gross_pnl FLOAT, net_pnl FLOAT);
        INSERT INTO trades VALUES (1, 1, 'NIFTY', 'X', 't', 't', 10, 13, 1, 'TARGET', 3, 3);
        """
    )
    connection.commit()
    connection.close()

    settings = Settings(database_url=f"sqlite:///{db}", fixture_path=Path("data/fixtures/replay.json"))
    client = TestClient(create_app(settings))

    runs = client.get("/api/runs").json()["runs"]
    assert [(run["kind"], run["trade_count"]) for run in runs] == [("legacy", 1)]
    assert client.get(f"/api/pnl?run_id={runs[0]['id']}").json()["realized_pnl"] == 3


@pytest.mark.parametrize("level", ["medium", "hard"])
def test_generated_source_plays_a_full_day_with_its_setups_in_the_run_name(tmp_path, level):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'random.db'}",
        fixture_path=Path("data/fixtures/replay.json"),
        replay_speed=0,
        replay_source=level,
    )
    with TestClient(create_app(settings)) as client:
        run_id = client.post("/api/simulation/start").json()["run_id"]
        status = _wait_for_completion(client)
        assert status["progress"]["total"] > 10000  # a full 09:15-15:30 day
        assert status["replay_seed"] is not None
        run = next(r for r in client.get("/api/runs").json()["runs"] if r["id"] == run_id)
        assert run["label"].startswith(f"{level.title()} day")
        assert f"seed {status['replay_seed']}" in run["label"]

        client.post("/api/simulation/start")
        second = _wait_for_completion(client)
        assert second["replay_seed"] != status["replay_seed"]


def test_speed_and_source_can_be_changed(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'speed.db'}",
        fixture_path=Path("data/fixtures/replay.json"),
        replay_source="fixture",
    )
    client = TestClient(create_app(settings))
    assert client.get("/api/status").json()["replay_speed"] == 150
    assert client.post("/api/simulation/speed?speed=60").json()["speed"] == 60
    assert client.get("/api/status").json()["replay_speed"] == 60
    assert client.post("/api/simulation/speed?speed=-1").status_code == 422
    assert client.post("/api/simulation/source?source=hard").status_code == 200
    assert client.get("/api/status").json()["replay_source"] == "hard"
    # "random" from older config files means medium.
    assert client.post("/api/simulation/source?source=random").json()["source"] == "medium"
    assert client.post("/api/simulation/source?source=nope").status_code == 422


def test_run_history_lists_only_the_last_five_replays(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'history.db'}",
        fixture_path=Path("data/fixtures/replay.json"),
        replay_speed=0,
        replay_source="fixture",
    )
    with TestClient(create_app(settings)) as client:
        for _ in range(7):
            client.post("/api/simulation/start")
            _wait_for_completion(client)
        data = client.get("/api/runs").json()
    ids = [run["id"] for run in data["runs"]]
    assert data["replay_history_limit"] == 5
    assert len(ids) == 5
    assert ids == sorted(ids, reverse=True)
    assert data["current_run_id"] == ids[0]
