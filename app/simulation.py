"""Simulation mode: one stored trading day from data/history, as engine events.

Index prices are the downloaded 1-minute candles. Option prices are the recorded ones when
that day has been downloaded; otherwise they are ESTIMATED with Black-Scholes from the index
price, using volatility measured over the 20 trading days before (never the day itself).
Estimated premiums show how the strategy behaves, not what a real trade would have earned.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

import pandas as pd

from .backtest.events import bid_ask
from .history.query import HistoryDB
from .interfaces import IndexQuote, MarketEvent, OptionQuoteData
from .scenarios import INDICES, bs_price, quote_prices
from .scheduler import IST

SESSION_OPEN = time(9, 15)
SESSION_MINUTES = 375
FULL_DAY_CANDLES = 360  # leaves out Muhurat and other short sessions
LOOKBACK_MONTHS = 6
# Each 1-minute bar becomes four prices. The last one is two seconds before the minute ends,
# so when the next minute's first index price closes a candle, option quotes are 2 s old.
OFFSETS = (0, 20, 40, 58)
SPREAD_PCT = 0.004
REGULAR = "strftime(ts, '%H:%M') BETWEEN '09:15' AND '15:29'"


@dataclass(frozen=True)
class SimulationDay:
    day: date
    events: list[MarketEvent]
    option_prices: str  # "estimated", "recorded" or "mixed"


def simulation_days(db: HistoryDB, months: int = LOOKBACK_MONTHS) -> list[date]:
    """Full trading days stored for every index, within ``months`` of the last stored day."""
    frame = db.sql(
        f"WITH d AS (SELECT CAST(ts AS DATE) AS day, index_name, count(*) AS n FROM index_candles WHERE {REGULAR} GROUP BY 1, 2), "
        "f AS (SELECT day FROM d WHERE n >= ? GROUP BY day HAVING count(*) >= ?) "
        "SELECT day FROM f WHERE day > (SELECT max(day) FROM f) - to_months(CAST(? AS INTEGER)) ORDER BY day",
        [FULL_DAY_CANDLES, len(INDICES), months],
    )
    return [pd.Timestamp(value).date() for value in frame["day"]]


def weekly_expiry(index_name: str, day: date, rule: str = "next_expiry") -> date:
    """The weekly expiry traded on ``day``. Holiday shifts are ignored (prices are estimates anyway)."""
    if index_name == "NIFTY":
        weekday = 3 if day < date(2025, 9, 1) else 1
    else:
        weekday = 4 if day < date(2025, 1, 1) else 1 if day < date(2025, 9, 1) else 3
    ahead = (weekday - day.weekday()) % 7
    if ahead == 0 and rule == "next_expiry":
        ahead = 7
    return day + timedelta(days=ahead)


def estimated_volatility(db: HistoryDB, index_name: str, day: date) -> float:
    frame = db.sql(
        f"SELECT arg_max(close, ts) AS close FROM index_candles WHERE index_name = ? AND CAST(ts AS DATE) < ? "
        f"AND CAST(ts AS DATE) > ? AND {REGULAR} GROUP BY CAST(ts AS DATE) ORDER BY CAST(ts AS DATE)",
        [index_name, day, day - timedelta(days=40)],
    )
    closes = [float(value) for value in frame["close"]][-21:]
    moves = [math.log(b / a) for a, b in zip(closes, closes[1:])]
    if len(moves) < 10:
        return 0.14
    mean = sum(moves) / len(moves)
    realised = math.sqrt(sum((m - mean) ** 2 for m in moves) / (len(moves) - 1)) * math.sqrt(252)
    return min(0.35, max(0.10, realised * 1.15))  # options usually price in a little more than recent moves


def build_simulation_day(db: HistoryDB, day: date, expiry_rule: str = "next_expiry") -> SimulationDay:
    session_open = datetime.combine(day, SESSION_OPEN, tzinfo=IST)
    session_close = session_open + timedelta(minutes=SESSION_MINUTES)
    # Sort key: time, then index prices before option prices (see OFFSETS).
    timed: list[tuple[datetime, int, MarketEvent]] = []
    kinds: set[str] = set()
    for spec in INDICES:
        bars = db.index_day(spec.name, day)
        points: list[tuple[datetime, float]] = []
        for row in bars.itertuples(index=False):
            start = row.ts.to_pydatetime().astimezone(IST)
            if not session_open <= start < session_close:
                continue
            path = (row.open, row.low, row.high, row.close) if row.close >= row.open else (row.open, row.high, row.low, row.close)
            points += [(start + timedelta(seconds=s), float(price)) for s, price in zip(OFFSETS, path)]
        if not points:
            raise ValueError(f"no {spec.name} candles stored for {day.isoformat()}")
        for moment, price in points:
            timed.append((moment, 0, IndexQuote(moment.isoformat(), spec.name, price)))
        # One price at the bell closes the 15:25 candle.
        timed.append((session_close, 0, IndexQuote(session_close.isoformat(), spec.name, points[-1][1])))

        recorded = db.options_day(spec.name, day)
        if not recorded.empty:
            kinds.add("recorded")
            for row in recorded.itertuples(index=False):
                start = row.ts.to_pydatetime().astimezone(IST)
                if not session_open <= start < session_close:
                    continue
                expiry = pd.Timestamp(row.expiry).date().isoformat()
                for seconds, price in zip(OFFSETS, (row.open, row.low, row.high, row.close)):
                    moment = start + timedelta(seconds=seconds)
                    bid, ask = bid_ask(float(price), SPREAD_PCT)
                    timed.append((moment, 1, OptionQuoteData(
                        moment.isoformat(), spec.name, expiry, float(row.strike), row.option_type, bid, ask, float(price))))
            continue

        kinds.add("estimated")
        expiry = weekly_expiry(spec.name, day, expiry_rule)
        expiry_text = expiry.isoformat()
        expires_at = datetime.combine(expiry, time(15, 30), tzinfo=IST)
        volatility = estimated_volatility(db, spec.name, day)
        step = spec.strike_step
        prices = [price for _, price in points]
        first = math.floor(min(prices) / step) * step - step
        last = math.ceil(max(prices) / step) * step + step
        for moment, price in points:
            years = max((expires_at - moment).total_seconds(), 600) / (365 * 86400)
            stamp = moment.isoformat()
            for strike in range(first, last + 1, step):
                for option_type in ("CE", "PE"):
                    mid = bs_price(price, strike, years, volatility, option_type)
                    bid, ask = quote_prices(mid, SPREAD_PCT)
                    timed.append((moment, 1, OptionQuoteData(
                        stamp, spec.name, expiry_text, float(strike), option_type, bid, ask, round(mid, 2))))
    timed.sort(key=lambda item: (item[0], item[1]))
    return SimulationDay(day, [event for _, _, event in timed], kinds.pop() if len(kinds) == 1 else "mixed")
