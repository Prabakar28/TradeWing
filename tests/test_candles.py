from datetime import datetime

from app.candles import CandleBuilder
from app.interfaces import IndexQuote


def quote(clock, price, name="NIFTY"):
    return IndexQuote(f"2026-01-02T{clock}+05:30", name, price)


def test_candle_is_released_only_at_its_close_time():
    builder = CandleBuilder(5)
    assert builder.add(quote("09:15:01", 100)) == []
    assert builder.add(quote("09:17:00", 105)) == []
    assert builder.add(quote("09:19:59", 99)) == []

    closed = builder.add(quote("09:20:00", 101))

    assert len(closed) == 1
    assert closed[0].closed_at == "2026-01-02T09:20:00+05:30"
    candle = closed[0].candle
    assert (candle.timestamp, candle.open, candle.high, candle.low, candle.close) == (
        "2026-01-02T09:15:00+05:30", 100, 105, 99, 99,
    )


def test_advance_closes_every_index_whose_bucket_ended():
    builder = CandleBuilder(5)
    builder.add(quote("09:16:00", 100, "NIFTY"))
    builder.add(quote("09:16:00", 500, "SENSEX"))

    assert builder.advance(datetime.fromisoformat("2026-01-02T09:19:00+05:30")) == []
    closed = builder.advance(datetime.fromisoformat("2026-01-02T09:21:00+05:30"))

    assert {item.candle.index_name for item in closed} == {"NIFTY", "SENSEX"}


def test_buckets_are_anchored_to_the_0915_open():
    builder = CandleBuilder(10)
    start = builder.bucket_start(datetime.fromisoformat("2026-01-02T09:27:00+05:30"))
    assert start.strftime("%H:%M") == "09:25"
