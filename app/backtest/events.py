from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

import pandas as pd

from ..history.query import HistoryDB
from ..interfaces import IndexQuote, MarketEvent, OptionQuoteData

# Each 1-minute bar becomes four price points inside its minute. Index bars follow the
# usual path (an up bar dips first, a down bar rallies first). Option bars always visit
# the low before the high: TradeWing only buys options, so when a bar touches both the
# stop and the target the stop is taken. That keeps results on the pessimistic side.
OFFSETS = (timedelta(seconds=0), timedelta(seconds=15), timedelta(seconds=30), timedelta(seconds=45))
MIN_TICK = 0.05


@dataclass(frozen=True)
class DayData:
    day: date
    events: list[MarketEvent]
    expiries: dict[str, date | None]
    missing_options: list[str]
    index_names: list[str]


def bid_ask(price: float, spread_pct: float) -> tuple[float, float]:
    """Candles carry trade prices only; model a spread of ``spread_pct`` of the price, at least one tick."""
    half = max(MIN_TICK / 2, price * spread_pct / 2)
    return max(MIN_TICK, round(price - half, 2)), round(price + half, 2)


def _strike_step(strikes: pd.Series) -> float:
    values = sorted(set(strikes))
    gaps = [b - a for a, b in zip(values, values[1:]) if b > a]
    return min(gaps) if gaps else 0.0


def build_day(db: HistoryDB, day: date, index_names: list[str], strikes_around: int = 3, spread_pct: float = 0.005) -> DayData:
    """All market events for one trading day, in time order, ready for ``TradingEngine.process_event``."""
    timed: list[tuple[pd.Timestamp, int, MarketEvent]] = []
    expiries: dict[str, date | None] = {}
    missing: list[str] = []
    present: list[str] = []
    for index_name in index_names:
        index = db.index_day(index_name, day)
        if index.empty:
            continue
        present.append(index_name)
        for row in index.itertuples(index=False):
            path = (row.open, row.low, row.high, row.close) if row.close >= row.open else (row.open, row.high, row.low, row.close)
            for offset, price in zip(OFFSETS, path):
                timed.append((row.ts + offset, 1, IndexQuote((row.ts + offset).isoformat(), index_name, float(price))))

        expiry = db.nearest_expiry(index_name, day)
        expiries[index_name] = expiry
        options = db.options_day(index_name, day, expiry) if expiry else pd.DataFrame()
        if options.empty:
            missing.append(index_name)
            continue
        step = _strike_step(options["strike"])
        lower = float(index["low"].min()) - strikes_around * step
        upper = float(index["high"].max()) + strikes_around * step
        options = options[(options["strike"] >= lower) & (options["strike"] <= upper)]
        expiry_text = expiry.isoformat()
        for row in options.itertuples(index=False):
            for offset, price in zip(OFFSETS, (row.open, row.low, row.high, row.close)):
                bid, ask = bid_ask(float(price), spread_pct)
                moment = (row.ts + offset).isoformat()
                timed.append((
                    row.ts + offset,
                    0,  # option quotes first at a shared moment, so a candle closing then sees fresh prices
                    OptionQuoteData(moment, index_name, expiry_text, float(row.strike), row.option_type, bid, ask, float(price)),
                ))
    timed.sort(key=lambda item: (item[0], item[1]))
    return DayData(day, [event for _, _, event in timed], expiries, missing, present)


def trading_days(db: HistoryDB, start: date, end: date, index_names: list[str]) -> list[date]:
    placeholders = ", ".join("?" for _ in index_names)
    frame = db.sql(
        f"SELECT DISTINCT CAST(ts AS DATE) AS day FROM index_candles WHERE index_name IN ({placeholders}) "
        "AND CAST(ts AS DATE) BETWEEN ? AND ? ORDER BY 1",
        [*index_names, start, end],
    )
    return [pd.Timestamp(value).date() for value in frame["day"]]
