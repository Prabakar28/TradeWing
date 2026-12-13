from pathlib import Path

from app.data import load_fixture
from app.interfaces import CandleClosed
from app.strategy import ORBStrategy


def test_orb_waits_for_range_and_emits_one_signal_per_index():
    candles = [event.candle for event in load_fixture(Path("data/fixtures/replay.json")) if isinstance(event, CandleClosed)]
    by_start = {}
    for candle in candles:
        by_start.setdefault(candle.timestamp[11:16], []).append(candle)
    strategy = ORBStrategy()

    early = [d for start in ("09:15", "09:20", "09:25") for c in by_start[start] if (d := strategy.on_candle(c))]
    assert early == []

    breakout = [d for c in by_start["09:30"] if (d := strategy.on_candle(c))]
    assert {(signal.index_name, signal.direction) for signal in breakout} == {("NIFTY", "UP"), ("SENSEX", "DOWN")}

    # Until the engine reports a filled entry, a candle that still closes beyond the
    # range signals again (a skipped entry is retried) ...
    assert strategy.on_candle(by_start["09:35"][0]) is not None

    # ... and once the trade is marked, that index is done for the day.
    for signal in breakout:
        strategy.mark_traded(signal.index_name, signal.timestamp[:10])
    later = [c for start in ("09:35", "09:40", "09:45") for c in by_start[start]]
    assert all(strategy.on_candle(candle) is None for candle in later)
