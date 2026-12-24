"""Live prices from Upstox for Real mode. Read-only: nothing here can place an order.

Every few seconds it reads both index prices and the option chain around the money over
REST, and emits them as engine events with a ``FeedStatus`` heartbeat. Option prices need
the daily Upstox login.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time as wall_time
from datetime import date, datetime, time, timedelta
from typing import Any, Callable
from urllib.parse import quote

import httpx

from .config import Settings
from .history.settings import UNDERLYINGS, load_history_settings
from .history.upstox import BASE_URL, UpstoxClient, UpstoxError, resolve_token
from .interfaces import EventCallback, FeedStatus, IndexQuote, MarketEvent, OptionQuoteData
from .scheduler import IST

logger = logging.getLogger(__name__)

POLL_SECONDS = 5  # three requests per poll: well inside Upstox's 2,000 per 30 minutes
STRIKES_EACH_SIDE = 6
MARKET_OPEN, MARKET_CLOSE = time(9, 15), time(15, 30)


class LiveFeedError(RuntimeError):
    """The live feed cannot start; the message says what to do."""


def in_market_hours(now: datetime) -> bool:
    return now.weekday() < 5 and MARKET_OPEN <= now.time() < MARKET_CLOSE


def _default_client() -> UpstoxClient:
    try:
        token = resolve_token(load_history_settings())
    except UpstoxError as exc:
        raise LiveFeedError(
            "Real mode needs today's Upstox login for option prices. Run `python3 -m app.history login`, then press Start."
        ) from exc
    # No long retries: a late price is useless, and the next poll is seconds away.
    return UpstoxClient(token, http=httpx.Client(base_url=BASE_URL, timeout=8), max_retries=0)


class UpstoxLiveMarketDataProvider:
    def __init__(
        self,
        settings: Settings,
        client_factory: Callable[[], UpstoxClient] = _default_client,
        now: Callable[[], datetime] = lambda: datetime.now(IST),
        poll_seconds: float = POLL_SECONDS,
    ):
        self.settings = settings
        self._client_factory = client_factory
        self._now = now
        self._poll_seconds = poll_seconds
        self._subscribers: list[EventCallback] = []
        self._client: UpstoxClient | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._paused = False
        self._status = "stopped"
        self._last_error: str | None = None
        self._latest: MarketEvent | None = None
        self._count = 0
        self._last_data_at: float | None = None
        self._contracts: dict[str, tuple[str, int]] = {}  # index -> (expiry, lot size)
        self._strikes: dict[str, set[float]] = {}  # every strike quoted so far, so open positions keep a price
        # (index, high, low, breakout_missed) read from today's candles at start.
        self.opening_ranges: list[tuple[str, float, float, bool]] = []

    def subscribe(self, callback: EventCallback) -> None:
        self._subscribers.append(callback)

    # Lifecycle ----------------------------------------------------------------

    async def prepare(self) -> None:
        """Log in and look up contracts. Raises LiveFeedError if the feed cannot run."""
        if self._thread and self._thread.is_alive():
            return
        self._status, self._last_error = "starting", None
        try:
            await asyncio.to_thread(self._prepare)
        except Exception as exc:
            self._status, self._last_error = "error", str(exc)
            if isinstance(exc, UpstoxError):
                raise LiveFeedError(f"Upstox refused the request: {exc}") from exc
            raise

    async def start_replay(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        if self._client is None:
            await self.prepare()
        self._stop_event.clear()
        self._paused = False
        self._last_data_at = wall_time.monotonic()
        self._status = "running"
        self._thread = threading.Thread(target=self._loop, name="upstox-feed", daemon=True)
        self._thread.start()

    async def stop_replay(self) -> None:
        self._stop_event.set()
        self._paused = False
        if self._thread and self._thread is not threading.current_thread():
            await asyncio.to_thread(self._thread.join, 20)
        self._client = None  # the next start logs in again
        self._status = "stopped"

    async def pause_replay(self) -> None:
        if self._status == "running":
            self._paused = True

    async def resume_replay(self) -> None:
        self._paused = False

    def get_latest_quote(self) -> MarketEvent | None:
        return self._latest

    @property
    def status(self) -> str:
        return "paused" if self._paused else self._status

    @property
    def progress(self) -> dict[str, Any]:
        return {"current": self._count, "total": None, "source": "upstox", "error": self._last_error}

    # Set-up --------------------------------------------------------------------

    def _prepare(self) -> None:
        client = self._client_factory()
        now = self._now()
        today = now.date()
        self._contracts, self._strikes, self.opening_ranges = {}, {}, []
        for index_name, key in UNDERLYINGS.items():
            contracts = client._get("/v2/option/contract", {"instrument_key": key}) or []
            self._contracts[index_name] = choose_contract(contracts, today, self.settings.expiry_day_rule, index_name)
            if in_market_hours(now):
                seeded = self._read_opening_range(client, index_name, key, now)
                if seeded:
                    self.opening_ranges.append(seeded)
        self._client = client

    def _read_opening_range(self, client, index_name: str, key: str, now: datetime) -> tuple[str, float, float, bool] | None:
        """Today's opening range from Upstox's candles, and whether a breakout already happened before we started."""
        minutes = self.settings.candle_interval_minutes
        data = client._get(f"/v3/historical-candle/intraday/{quote(key, safe='')}/minutes/{minutes}") or {}
        rows = sorted(data.get("candles") or [], key=lambda row: row[0])
        opens = datetime.combine(now.date(), MARKET_OPEN, tzinfo=IST)
        range_end = opens + timedelta(minutes=self.settings.opening_range_minutes)
        high = low = None
        missed = False
        for row in rows:
            start = datetime.fromisoformat(row[0])
            if opens <= start < range_end:
                high = float(row[2]) if high is None else max(high, float(row[2]))
                low = float(row[3]) if low is None else min(low, float(row[3]))
            elif start >= range_end and high is not None and start + timedelta(minutes=minutes) <= now:
                missed = missed or float(row[4]) > high or float(row[4]) < low
        return None if high is None else (index_name, high, low, missed)

    # Polling -------------------------------------------------------------------

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            self.poll()
            self._stop_event.wait(self._poll_seconds)

    def poll(self) -> None:
        now = self._now()
        if in_market_hours(now) and not self._paused:
            try:
                events = self._read_prices()
                self._last_error = None
                self._last_data_at = wall_time.monotonic()
                for event in events:
                    self._emit(event)
            except (UpstoxError, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                self._last_error = str(exc)
                logger.warning("Upstox poll failed: %s", exc)
                if getattr(exc, "status_code", None) == 401:
                    self._last_error = "Upstox login expired. Run `python3 -m app.history login`, then Stop and Start."
            except Exception as exc:  # an engine error must not end the feed
                self._last_error = f"could not process prices: {exc}"
                logger.exception("processing Upstox prices failed")
        healthy, reason = self._health(now)
        try:
            self._emit(FeedStatus(self._now().isoformat(), healthy, reason), count=False)
        except Exception:
            logger.exception("heartbeat failed")

    def _health(self, now: datetime) -> tuple[bool, str]:
        if self._paused:
            return False, "paused"
        if in_market_hours(now) and self._last_data_at is not None:
            silent = wall_time.monotonic() - self._last_data_at
            if silent > self.settings.feed_stale_seconds:
                return False, f"no prices for {silent:.0f}s"
        return True, ""

    def _read_prices(self) -> list[MarketEvent]:
        events: list[MarketEvent] = []
        # Stamped with the time each request was sent, so a slow reply never looks fresher than it is.
        stamp = self._now().isoformat()
        quotes = self._client._get("/v3/market-quote/ltp", {"instrument_key": ",".join(UNDERLYINGS.values())}) or {}
        spots: dict[str, float] = {}
        for item_key, item in quotes.items():
            for index_name, key in UNDERLYINGS.items():
                if key in (item.get("instrument_token"), item_key.replace(":", "|")):
                    spots[index_name] = float(item["last_price"])
        missing = set(UNDERLYINGS) - set(spots)
        if missing:
            raise ValueError(f"no price returned for {', '.join(sorted(missing))}")
        for index_name, spot in spots.items():
            events.append(IndexQuote(stamp, index_name, spot))
        for index_name, spot in spots.items():
            expiry, lot_size = self._contracts[index_name]
            stamp = self._now().isoformat()
            chain = self._client._get("/v2/option/chain", {"instrument_key": UNDERLYINGS[index_name], "expiry_date": expiry}) or []
            nearest = sorted((float(row["strike_price"]) for row in chain), key=lambda strike: abs(strike - spot))
            wanted = self._strikes.setdefault(index_name, set())
            wanted.update(nearest[: 2 * STRIKES_EACH_SIDE + 1])
            for row in chain:
                strike = float(row["strike_price"])
                if strike not in wanted:
                    continue
                for side, option_type in (("call_options", "CE"), ("put_options", "PE")):
                    market = (row.get(side) or {}).get("market_data") or {}
                    bid, ask = float(market.get("bid_price") or 0), float(market.get("ask_price") or 0)
                    if bid <= 0 or ask <= 0:
                        continue  # no two-sided market: never let a zero bid look like a stop-out
                    events.append(OptionQuoteData(
                        stamp, index_name, expiry, strike, option_type, bid, ask, float(market.get("ltp") or 0), lot_size))
        return events

    def _emit(self, event: MarketEvent, count: bool = True) -> None:
        if count:
            self._latest = event
            self._count += 1
        for callback in self._subscribers:
            callback(event)


def choose_contract(contracts: list[dict], today: date, expiry_day_rule: str, index_name: str = "") -> tuple[str, int]:
    """(expiry, lot size) to trade today: the nearest expiry, or the one after it on expiry day."""
    expiries = sorted({c["expiry"] for c in contracts if c.get("expiry") and c["expiry"] >= today.isoformat()})
    if not expiries:
        raise LiveFeedError(f"Upstox returned no {index_name} option contracts".replace("  ", " "))
    expiry = expiries[0]
    if expiry == today.isoformat() and expiry_day_rule == "next_expiry" and len(expiries) > 1:
        expiry = expiries[1]
    lot_size = next((int(c["lot_size"]) for c in contracts if c["expiry"] == expiry and c.get("lot_size")), 0)
    if lot_size <= 0:
        raise LiveFeedError(f"Upstox returned no lot size for {index_name} {expiry}")
    return expiry, lot_size
