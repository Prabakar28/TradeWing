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


@pytest.mark.parametrize("difficulty", ["medium", "hard"])
@pytest.mark.parametrize("setup", list(SETUPS))
@pytest.mark.parametrize("seed", [11, 202])
def test_each_setup_plays_out_as_named(setup, seed, difficulty):
    day = generate_day(seed, {"NIFTY": setup, "SENSEX": setup}, difficulty=difficulty)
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


def test_hard_days_are_noisier_with_fake_breakouts_and_wider_spreads():
    from app.interfaces import IndexQuote, OptionQuoteData

    def stats(difficulty):
        day = generate_day(5, {"NIFTY": "no_breakout", "SENSEX": "no_breakout"}, difficulty=difficulty)
        prices = [e.price for e in day.events if isinstance(e, IndexQuote) and e.index_name == "NIFTY" and e.timestamp.endswith(":58+05:30")]
        high, low = max(prices[:15]), min(prices[:15])
        outside = sum(1 for price in prices[15:] if price > high or price < low)
        moves = sum(abs(b - a) for a, b in zip(prices, prices[1:]))
        spreads = [(e.ask - e.bid) / e.ask for e in day.events if isinstance(e, OptionQuoteData)]
        return outside, moves, sum(spreads) / len(spreads)

    medium, hard = stats("medium"), stats("hard")
    assert medium[0] == 0 and hard[0] >= 3  # wicks beyond the range that close back inside
    assert hard[1] > medium[1] * 1.5
    assert hard[2] > medium[2] * 1.5


def test_unknown_difficulty_is_rejected():
    with pytest.raises(ValueError):
        generate_day(1, difficulty="extreme")
