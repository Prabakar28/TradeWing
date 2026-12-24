"""Read-only endpoints for the dashboard's Live feed tab (same code as ``python -m app.feed_check``).

    GET /api/feed/check?source=upstox&index=NIFTY&interval=5   today's candles, opening range, options
    GET /api/feed/quote?source=upstox&index=NIFTY              the latest price, for live polling

``source`` defaults to ``live_data_source`` in tradewing.local.json. A logged-in source is
kept for later requests; if a request fails it is dropped, so the next one logs in again.
Nothing here can place an order.
"""
from __future__ import annotations

import threading
from datetime import date, datetime
from typing import Callable

from fastapi import APIRouter, HTTPException, Query

from .config import LIVE_DATA_SOURCES, Settings, live_data_source_name
from .feed_check import (
    INDICES, IST, MARKET_CLOSE, MARKET_OPEN, SOURCES, FeedError, FeedSource, _clock, first_breakout, market_open,
    opening_range,
)

SOURCE_NAMES = {"upstox": "Upstox", "angel_one": "Angel One"}
CANDLE_SIZES = (1, 3, 5, 15)


def feed_router(settings: Settings, factories: dict[str, Callable[[Settings], FeedSource]] | None = None) -> APIRouter:
    router = APIRouter(prefix="/api/feed")
    factories = factories or SOURCES
    sources: dict[str, FeedSource] = {}
    lock = threading.Lock()

    def pick(source: str | None) -> str:
        try:
            return live_data_source_name(source or settings.live_data_source)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    def connect(key: str) -> FeedSource:
        with lock:
            # A source running without a login is rebuilt each time, so a new login is picked up at once.
            if key not in sources or getattr(sources[key], "login_missing", False):
                try:
                    sources[key] = factories[key](settings)
                except FeedError as exc:
                    raise HTTPException(503, str(exc)) from exc
                except Exception as exc:
                    raise HTTPException(502, f"could not connect to {SOURCE_NAMES[key]}: {exc}") from exc
            return sources[key]

    def call(key: str, fn):
        source = connect(key)
        try:
            return fn(source)
        except HTTPException:
            raise
        except FeedError as exc:
            sources.pop(key, None)
            raise HTTPException(502, str(exc)) from exc
        except Exception as exc:  # expired login, network error, unexpected payload
            sources.pop(key, None)
            raise HTTPException(502, f"{SOURCE_NAMES[key]} request failed: {exc}") from exc

    def check_index(index: str) -> str:
        name = index.upper()
        if name not in INDICES:
            raise HTTPException(422, f"index must be one of {', '.join(INDICES)}")
        return name

    @router.get("/sources")
    def list_sources():
        return {
            "default": settings.live_data_source,
            "sources": [{"key": key, "name": SOURCE_NAMES[key]} for key in LIVE_DATA_SOURCES],
            "indices": list(INDICES),
            "intervals": list(CANDLE_SIZES),
        }

    @router.get("/quote")
    def quote(source: str | None = None, index: str = "NIFTY"):
        key, name = pick(source), check_index(index)
        last, delayed = call(key, lambda s: (s.quote(name), getattr(s, "login_missing", False)))
        now = datetime.now(IST)
        return {
            "source": key, "index": name, "time": now.isoformat(timespec="seconds"), "market_open": market_open(now),
            "price": last.price if last else None, "delayed": delayed,
            "previous_close": last.previous_close if last else None,
        }

    @router.get("/check")
    def check(source: str | None = None, index: str = "NIFTY", interval: int = Query(5, ge=1, le=60), options: bool = True):
        key, name = pick(source), check_index(index)
        today = date.today()
        now = datetime.now(IST)

        def run(src: FeedSource):
            last = src.quote(name)
            raw = src.candles(name, today, interval)
            bars = [bar for bar in raw if MARKET_OPEN <= _clock(bar) < MARKET_CLOSE]
            snapshot, options_error = None, None
            spot = last.price if last else (bars[-1].close if bars else None)
            if options and spot is not None:
                try:
                    snapshot = src.options(name, spot, today)
                except Exception as exc:  # option prices are a bonus
                    options_error = str(exc)
            return last, raw, bars, snapshot, options_error, getattr(src, "login_missing", False)

        last, raw, bars, snapshot, options_error, delayed = call(key, run)
        stats = None
        if bars:
            stats = {
                "open": bars[0].open, "high": max(b.high for b in bars), "low": min(b.low for b in bars),
                "last_close": bars[-1].close, "first": bars[0].timestamp[11:16], "last": bars[-1].timestamp[11:16],
                "candles": len(bars),
            }
        orb = None
        rng = opening_range(bars, settings.opening_range_minutes)
        if rng:
            high, low = rng
            hit = first_breakout(bars, high, low, settings.opening_range_minutes)
            orb = {
                "minutes": settings.opening_range_minutes, "high": high, "low": low,
                "breakout": {"direction": hit[0], "time": hit[1].timestamp[11:16], "close": hit[1].close} if hit else None,
            }
        return {
            "source": key, "source_name": SOURCE_NAMES[key] + (" (no login)" if delayed else ""), "delayed": delayed, "index": name, "day": today.isoformat(),
            "interval": interval, "time": now.isoformat(timespec="seconds"), "market_open": market_open(now),
            "quote": {"price": last.price, "previous_close": last.previous_close} if last else None,
            "stats": stats, "opening_range": orb, "outside_hours_dropped": len(raw) - len(bars),
            "candles": [{"t": b.timestamp, "o": b.open, "h": b.high, "l": b.low, "c": b.close} for b in bars],
            "options": None if snapshot is None else {
                "expiry": snapshot.expiry, "lot_size": snapshot.lot_size,
                "rows": [r.__dict__ for r in snapshot.rows],
            },
            "options_error": options_error,
            "options_supported": key == "upstox",
        }

    return router
