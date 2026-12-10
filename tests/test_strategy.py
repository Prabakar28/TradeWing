from pathlib import Path

from app.data import load_fixture
from app.strategy import ORBStrategy


def test_orb_waits_for_range_and_emits_one_signal_per_index():
    ticks = load_fixture(Path("data/fixtures/replay.json"))
    strategy = ORBStrategy()

    early_signals = [decision for tick in ticks[:3] for candle in tick.candles if (decision := strategy.on_candle(candle))]
    assert early_signals == []

    breakout_signals = [decision for candle in ticks[3].candles if (decision := strategy.on_candle(candle))]
    assert {(signal.index_name, signal.direction) for signal in breakout_signals} == {
        ("NIFTY", "UP"),
        ("SENSEX", "DOWN"),
    }

    assert all(strategy.on_candle(candle) is None for candle in ticks[4].candles)
