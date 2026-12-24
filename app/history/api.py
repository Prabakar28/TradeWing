"""Read-only endpoints for the History tab: browse the downloaded index candles.

pandas and DuckDB are imported only when a request comes in, so the trading app
still starts on a machine without the history extras installed.
"""
from __future__ import annotations

from datetime import date, time
from pathlib import Path
from typing import Callable

from fastapi import APIRouter, HTTPException, Query

INTERVALS = (1, 3, 5, 15, 30, 60)
MARKET_OPEN = time(9, 15)
MARKET_CLOSE = time(15, 30)
# Regular session filter in SQL (DuckDB cannot cast TIMESTAMPTZ to TIME directly).
REGULAR = "strftime(ts, '%H:%M') BETWEEN '09:15' AND '15:29'"


def _open_db(root: Path):
    try:
        from .query import HistoryDB
    except ImportError as error:  # pandas / duckdb / pyarrow missing
        raise HTTPException(503, f"History viewer needs the history extras (pip install -r requirements.txt): {error}")
    return HistoryDB(root)


def _day(value) -> str:
    """DuckDB DATE columns come back as Timestamps through pandas: keep just the date."""
    return str(value)[:10]


def _round(value, digits: int = 2):
    return None if value is None else round(float(value), digits)


def history_router(root: Callable[[], Path], opening_range_minutes: int) -> APIRouter:
    router = APIRouter(prefix="/api/history")

    @router.get("/summary")
    def summary() -> dict:
        """What is stored: per index the date range, trading days and candle count, plus option data."""
        db = _open_db(root())
        frame = db.sql(
            "SELECT index_name, CAST(min(ts) AS DATE) AS first_day, CAST(max(ts) AS DATE) AS last_day, "
            "count(DISTINCT CAST(ts AS DATE)) AS days, count(*) AS candles FROM index_candles GROUP BY 1 ORDER BY 1"
        )
        options = db.sql(
            "SELECT index_name, count(DISTINCT expiry) AS expiries, count(DISTINCT instrument_key) AS contracts, "
            "count(*) AS candles FROM option_candles GROUP BY 1"
        )
        option_rows = {row.index_name: row for row in options.itertuples()}
        indices = []
        for row in frame.itertuples():
            opt = option_rows.get(row.index_name)
            indices.append({
                "index": row.index_name,
                "first_day": _day(row.first_day),
                "last_day": _day(row.last_day),
                "days": int(row.days),
                "candles": int(row.candles),
                "option_expiries": int(opt.expiries) if opt else 0,
                "option_contracts": int(opt.contracts) if opt else 0,
            })
        return {"root": str(root()), "indices": indices, "intervals": list(INTERVALS),
                "opening_range_minutes": opening_range_minutes}

    @router.get("/daily")
    def daily(index: str = Query(...), start: date | None = None, end: date | None = None) -> dict:
        """One row per trading day (regular session only): open, high, low, close."""
        db = _open_db(root())
        frame = db.sql(
            "SELECT CAST(ts AS DATE) AS day, arg_min(open, ts) AS open, max(high) AS high, min(low) AS low, "
            "arg_max(close, ts) AS close, count(*) AS candles FROM index_candles "
            f"WHERE index_name = ? AND {REGULAR} "
            "AND (? IS NULL OR CAST(ts AS DATE) >= ?) AND (? IS NULL OR CAST(ts AS DATE) <= ?) "
            "GROUP BY 1 ORDER BY 1",
            [index, start, start, end, end],
        )
        days = [
            {"day": _day(r.day), "open": _round(r.open), "high": _round(r.high), "low": _round(r.low),
             "close": _round(r.close), "candles": int(r.candles)}
            for r in frame.itertuples()
        ]
        return {"index": index, "days": days}

    @router.get("/day")
    def day(index: str = Query(...), day: date = Query(...), interval: int = 5) -> dict:
        """Candles for one trading day, grouped to ``interval`` minutes from 09:15, with the ORB levels."""
        if interval not in INTERVALS:
            raise HTTPException(400, f"interval must be one of {list(INTERVALS)}")
        db = _open_db(root())
        import pandas as pd

        frame = db.index_day(index, day)
        if frame.empty:
            raise HTTPException(404, f"No {index} candles stored for {day.isoformat()}")
        frame = frame.sort_values("ts")
        clock = frame["ts"].dt.time
        regular = frame[(clock >= MARKET_OPEN) & (clock < MARKET_CLOSE)]
        # Special sessions (Muhurat trading) fall outside 09:15-15:30: show them as they are.
        special = regular.empty
        session = frame if special else regular
        dropped = len(frame) - len(session)

        start = session["ts"].iloc[0].normalize() + (
            session["ts"].iloc[0] - session["ts"].iloc[0].normalize() if special
            else pd.Timedelta(hours=9, minutes=15)
        )
        minutes = ((session["ts"] - start).dt.total_seconds() // 60).astype(int)
        bucket = start + pd.to_timedelta((minutes // interval) * interval, unit="m")
        grouped = session.assign(bucket=bucket).groupby("bucket", sort=True).agg(
            open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"))
        candles = [
            {"t": ts.strftime("%H:%M"), "o": _round(r.open), "h": _round(r.high), "l": _round(r.low), "c": _round(r.close)}
            for ts, r in grouped.iterrows()
        ]

        opening = None
        if not special:
            orb_end = start + pd.Timedelta(minutes=opening_range_minutes)
            window = session[session["ts"] < orb_end]
            after = session[session["ts"] >= orb_end]
            if not window.empty:
                high, low = float(window["high"].max()), float(window["low"].min())
                up = after[after["high"] > high]
                down = after[after["low"] < low]
                first_up = up["ts"].iloc[0] if not up.empty else None
                first_down = down["ts"].iloc[0] if not down.empty else None
                breakout = None
                if first_up is not None and (first_down is None or first_up <= first_down):
                    breakout = {"direction": "UP", "time": first_up.strftime("%H:%M")}
                elif first_down is not None:
                    breakout = {"direction": "DOWN", "time": first_down.strftime("%H:%M")}
                opening = {"minutes": opening_range_minutes, "until": orb_end.strftime("%H:%M"),
                           "high": _round(high), "low": _round(low), "width": _round(high - low), "breakout": breakout}

        previous = db.sql(
            "SELECT arg_max(close, ts) AS close FROM index_candles WHERE index_name = ? "
            "AND CAST(ts AS DATE) = (SELECT max(CAST(ts AS DATE)) FROM index_candles WHERE index_name = ? "
            f"AND CAST(ts AS DATE) < ? AND {REGULAR}) AND {REGULAR}",
            [index, index, day],
        )["close"].iloc[0]
        neighbours = db.sql(
            "SELECT (SELECT max(CAST(ts AS DATE)) FROM index_candles WHERE index_name = ? AND CAST(ts AS DATE) < ?) AS prev, "
            "(SELECT min(CAST(ts AS DATE)) FROM index_candles WHERE index_name = ? AND CAST(ts AS DATE) > ?) AS next",
            [index, day, index, day],
        ).iloc[0]

        def iso(value):
            return None if value is None or pd.isna(value) else pd.Timestamp(value).date().isoformat()

        open_, close = float(session["open"].iloc[0]), float(session["close"].iloc[-1])
        prev_close = None if previous is None or previous != previous else float(previous)
        return {
            "index": index, "day": day.isoformat(), "interval": interval, "special_session": special,
            "outside_hours_dropped": int(dropped),
            "stats": {
                "open": _round(open_), "high": _round(session["high"].max()), "low": _round(session["low"].min()),
                "close": _round(close), "prev_close": _round(prev_close),
                "change": _round(close - prev_close) if prev_close else None,
                "change_pct": _round(100 * (close - prev_close) / prev_close) if prev_close else None,
                "range": _round(session["high"].max() - session["low"].min()), "minutes": int(len(session)),
            },
            "opening_range": opening,
            "prev_day": iso(neighbours["prev"]), "next_day": iso(neighbours["next"]),
            "candles": candles,
        }

    return router
