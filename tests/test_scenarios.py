import tempfile

import pytest
from sqlalchemy import select

from app.config import Settings
from app.data import event_time
from app.db import build_database, initialize_database
from app.engine import TradingEngine
from app.models import Position
from app.scenarios import SETUPS, generate_day

EXPECTED_EXIT = {
    "breakout_target": "TARGET",
    "false_breakout_stop": "STOP_LOSS",
    "breakout_square_off": "SQUARE_OFF",
    "no_breakout": None,
    "late_breakout": None,
}


def play(day):
    url = f"sqlite:///{tempfile.mkdtemp()}/scenario.db"
    db_engine, sessions = build_database(url)
    initialize_database(db_engine)
    engine = TradingEngine(Settings(database_url=url), sessions)
    for event in day.events:
        engine.process_event(event)
    with sessions() as session:
        return {position.index_name: position.exit_reason for position in session.execute(select(Position)).scalars()}


@pytest.mark.parametrize("setup", list(SETUPS))
@pytest.mark.parametrize("seed", [11, 202])
def test_each_setup_plays_out_as_named(setup, seed):
    day = generate_day(seed, {"NIFTY": setup, "SENSEX": setup})
    exits = play(day)
    for index in ("NIFTY", "SENSEX"):
        assert exits.get(index) == EXPECTED_EXIT[setup], (seed, index, setup, day.setups[index])


def test_same_seed_gives_the_same_day_and_events_are_in_time_order():
    first, second = generate_day(7), generate_day(7)
    assert first.events == second.events
    assert first.setups == second.setups
    times = [event_time(event) for event in first.events]
    assert times == sorted(times)
    assert times[0].endswith("09:15:58+05:30") and times[-1].endswith("15:30:00+05:30")


def test_unforced_days_mix_setups():
    seen = {setup for seed in range(1, 30) for setup, _ in generate_day(seed).setups.values()}
    assert seen == set(SETUPS)
