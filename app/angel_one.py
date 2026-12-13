from __future__ import annotations

import asyncio
import inspect
import json
import logging
import threading
import time as wall_time
import urllib.request
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .config import Settings
from .interfaces import EventCallback, FeedStatus, IndexQuote, MarketEvent, OptionQuoteData

IST = ZoneInfo("Asia/Kolkata")
SNAP_QUOTE_MODE = 3  # LTP + quote + best-5 depth, which gives a real bid and ask
MARKET_OPEN, MARKET_CLOSE = time(9, 15), time(15, 30)
HEARTBEAT_SECONDS = 5
RECONNECT_MAX_DELAY = 60
RELOGIN_EVERY_N_FAILURES = 3

# index -> (index exchange, index ws type, option exchange, option ws type)
INDEX_SPECS = {
    "NIFTY": ("NSE", 1, "NFO", 2),
    "SENSEX": ("BSE", 3, "BFO", 4),
}

logger = logging.getLogger(__name__)


class AngelOneConfigurationError(RuntimeError):
    """Raised when live market-data configuration is incomplete or invalid."""


@dataclass(frozen=True)
class Instrument:
    token: str
    symbol: str
    name: str
    exchange: str
    instrument_type: str
    expiry: date | None = None
    strike: float | None = None
    option_type: str | None = None
    lot_size: int = 1


def parse_expiry(value: Any) -> date | None:
    if not value:
        return None
    text = str(value).strip().upper()
    for fmt in ("%d%b%Y", "%d%b%y", "%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def parse_strike(value: Any) -> float | None:
    try:
        strike = float(value)
    except (TypeError, ValueError):
        return None
    # The Angel One instrument master stores option strikes in paise-like
    # scaled units (for example, 2300000 for a 23000 strike).
    return strike / 100 if abs(strike) >= 100000 else strike


def parse_lot_size(value: Any) -> int:
    try:
        lot = int(float(value))
    except (TypeError, ValueError):
        return 1
    return lot if lot > 0 else 1


def normalize_instrument(row: dict[str, Any]) -> Instrument:
    symbol = str(row.get("symbol") or row.get("tradingsymbol") or "")
    name = str(row.get("name") or "")
    option_type = str(row.get("optiontype") or row.get("option_type") or "").upper() or None
    if option_type not in {"CE", "PE"}:
        option_type = "CE" if symbol.upper().endswith("CE") else "PE" if symbol.upper().endswith("PE") else None
    return Instrument(
        token=str(row.get("token") or row.get("symboltoken") or ""),
        symbol=symbol,
        name=name,
        exchange=str(row.get("exch_seg") or row.get("exchange") or "").upper(),
        instrument_type=str(row.get("instrumenttype") or row.get("instrument_type") or "").upper(),
        expiry=parse_expiry(row.get("expiry")),
        strike=parse_strike(row.get("strike")),
        option_type=option_type,
        lot_size=parse_lot_size(row.get("lotsize") or row.get("lot_size")),
    )


def find_index_instrument(instruments: list[Instrument], index_name: str) -> Instrument | None:
    """The index itself (not a future, option or similarly named index such as NIFTYNXT50)."""
    exchange = INDEX_SPECS[index_name][0]
    candidates = [
        item for item in instruments
        if item.exchange == exchange
        and item.option_type is None
        and item.expiry is None
        and (item.name.upper() == index_name or item.symbol.upper() == index_name)
    ]
    # Prefer rows the master marks as an index.
    candidates.sort(key=lambda item: item.instrument_type not in {"AMXIDX", "INDEX"})
    return candidates[0] if candidates else None


def index_options(instruments: list[Instrument], index_name: str, today: date) -> list[Instrument]:
    """Live options whose underlying is exactly this index (name match, never a prefix)."""
    exchange = INDEX_SPECS[index_name][2]
    return [
        item for item in instruments
        if item.exchange == exchange
        and item.option_type in {"CE", "PE"}
        and item.strike is not None
        and item.expiry is not None
        and item.expiry >= today
        and item.name.upper() == index_name
    ]


def choose_expiry(options: list[Instrument], today: date, rule: str) -> date | None:
    """Nearest expiry, or the one after it on expiry day when ``rule`` is "next_expiry"."""
    expiries = sorted({item.expiry for item in options if item.expiry is not None})
    if not expiries:
        return None
    if rule == "next_expiry" and expiries[0] == today and len(expiries) > 1:
        return expiries[1]
    return expiries[0]


def strike_step(strikes: list[float]) -> float:
    ordered = sorted(set(strikes))
    gaps = [b - a for a, b in zip(ordered, ordered[1:]) if b > a]
    return min(gaps) if gaps else 0.0


def strikes_around(strikes: list[float], spot: float, each_side: int) -> set[float]:
    ordered = sorted(set(strikes))
    if not ordered:
        return set()
    centre = min(range(len(ordered)), key=lambda i: abs(ordered[i] - spot))
    low, high = max(0, centre - each_side), min(len(ordered), centre + each_side + 1)
    return set(ordered[low:high])


def best_bid_ask(side_a: Any, side_b: Any, fallback: float) -> tuple[float, float]:
    """Top of book from SnapQuote depth.

    SmartAPI's parser labels the two depth sides inconsistently between versions, so
    take the lower top price as the bid and the higher one as the ask. With no depth
    (illiquid strike, or a non-SnapQuote packet) both fall back to the last price.
    """
    tops = [price for price in (_top_price(side_a), _top_price(side_b)) if price]
    if len(tops) == 2:
        return min(tops), max(tops)
    if len(tops) == 1:
        return tops[0], tops[0]
    return fallback, fallback


def _top_price(side: Any) -> float | None:
    if not isinstance(side, list):
        return None
    prices = [_price_from_feed(level.get("price")) for level in side if isinstance(level, dict)]
    prices = [price for price in prices if price and price > 0]
    return prices[0] if prices else None


def _price_from_feed(value: Any) -> float | None:
    try:
        return float(value) / 100
    except (TypeError, ValueError):
        return None


def _feed_timestamp(value: Any) -> datetime:
    try:
        return datetime.fromtimestamp(float(value) / 1000, tz=timezone.utc).astimezone(IST)
    except (TypeError, ValueError, OverflowError, OSError):
        return datetime.now(tz=IST)


def in_market_hours(moment: datetime) -> bool:
    return moment.weekday() < 5 and MARKET_OPEN <= moment.time() < MARKET_CLOSE


@dataclass
class _Chain:
    """The option contracts of one index for the chosen expiry, and which are subscribed."""

    index_name: str
    options: list[Instrument]
    step: float
    centre: float
    subscribed: set[str]


class AngelOneLiveMarketDataProvider:
    """Angel One SmartAPI market-data feed.

    Logs in, picks the index and option contracts, and streams SnapQuote prices as
    ``IndexQuote`` and ``OptionQuoteData`` events. It never places orders.

    A supervisor thread keeps the WebSocket connected: when it drops it reconnects with
    growing delays and logs in again after repeated failures. A heartbeat thread emits
    ``FeedStatus`` every few seconds so the engine knows when prices have stopped (and
    can run its timed square-off), and forces a reconnect if a connected feed goes
    silent during market hours. The subscribed strikes follow the index as it moves.
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self._subscribers: list[EventCallback] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._heartbeat: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lock = threading.RLock()
        self._paused = False
        self._status = "stopped"
        self._last_error: str | None = None
        self._latest: MarketEvent | None = None
        self._tick_count = 0
        self._reconnects = 0
        self._smart_api = None
        self._session: dict[str, str] = {}
        self._websocket = None
        self._connected = False
        self._failures = 0
        self._last_data_at: float | None = None
        self._token_to_instrument: dict[str, Instrument] = {}
        self._chains: dict[str, _Chain] = {}
        self._index_tokens: dict[str, str] = {}

    def subscribe(self, callback: EventCallback) -> None:
        self._subscribers.append(callback)

    # Lifecycle ----------------------------------------------------------------

    async def start_replay(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._validate_settings()
        self._loop = asyncio.get_running_loop()
        self._stop_event.clear()
        self._paused = False
        self._last_error = None
        self._status = "starting"
        try:
            await asyncio.to_thread(self._prepare_feed)
        except Exception as exc:
            self._status = "error"
            self._last_error = str(exc)
            raise
        self._status = "running"
        self._thread = threading.Thread(target=self._supervise, name="angel-one-feed", daemon=True)
        self._thread.start()
        self._heartbeat = threading.Thread(target=self._heartbeat_loop, name="angel-one-heartbeat", daemon=True)
        self._heartbeat.start()

    async def stop_replay(self) -> None:
        self._stop_event.set()
        self._paused = False
        self._close_socket()
        for thread in (self._thread, self._heartbeat):
            if thread and thread is not threading.current_thread():
                await asyncio.to_thread(thread.join, 5)
        self._connected = False
        self._status = "stopped"

    async def pause_replay(self) -> None:
        if self._status == "running":
            self._paused = True

    async def resume_replay(self) -> None:
        if self._status in {"running", "paused", "reconnecting"}:
            self._paused = False

    def get_latest_quote(self) -> MarketEvent | None:
        return self._latest

    @property
    def status(self) -> str:
        if self._paused:
            return "paused"
        return self._status

    @property
    def progress(self) -> dict[str, Any]:
        return {
            "current": self._tick_count,
            "total": None,
            "source": "angel_one",
            "error": self._last_error,
            "connected": self._connected,
            "reconnects": self._reconnects,
            "seconds_since_last_price": None if self._last_data_at is None else round(wall_time.monotonic() - self._last_data_at, 1),
        }

    def _validate_settings(self) -> None:
        missing = [
            name
            for name, value in (
                ("ANGEL_API_KEY", self.settings.angel_api_key),
                ("ANGEL_CLIENT_CODE", self.settings.angel_client_code),
                ("ANGEL_PIN", self.settings.angel_pin),
                ("ANGEL_TOTP_SECRET", self.settings.angel_totp_secret),
            )
            if not value
        ]
        if missing:
            raise AngelOneConfigurationError("missing Angel One environment variables: " + ", ".join(missing))

    # Login and contract selection -------------------------------------------------

    def _login(self) -> None:
        try:
            import pyotp
            from SmartApi import SmartConnect
        except ImportError as exc:
            raise AngelOneConfigurationError(
                "Angel One dependencies are not installed; run `pip install -r requirements.txt`"
            ) from exc
        smart_api = SmartConnect(self.settings.angel_api_key)
        totp = pyotp.TOTP(self.settings.angel_totp_secret).now()
        response = smart_api.generateSession(self.settings.angel_client_code, self.settings.angel_pin, totp)
        data = (response or {}).get("data") or {}
        if not data.get("jwtToken"):
            message = (response or {}).get("message") or "Angel One session login failed"
            raise AngelOneConfigurationError(str(message))
        self._smart_api = smart_api
        self._session = {
            "jwt": data["jwtToken"],
            "feed": data.get("feedToken") or smart_api.getfeedToken(),
        }

    def _prepare_feed(self) -> None:
        self._login()
        instruments = [normalize_instrument(row) for row in self._download_instrument_master()]
        self._select_instruments(self._smart_api, instruments)
        if not self._token_to_instrument:
            raise AngelOneConfigurationError("could not resolve NIFTY/SENSEX index or option contracts from instrument master")
        try:
            from SmartApi.smartWebSocketV2 import SmartWebSocketV2  # noqa: F401
        except ImportError as exc:
            raise AngelOneConfigurationError("SmartAPI WebSocket dependency is not installed") from exc

    def _download_instrument_master(self) -> list[dict[str, Any]]:
        request = urllib.request.Request(
            self.settings.angel_instrument_master_url,
            headers={"User-Agent": "TradeWing/0.1"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.load(response)
        if not isinstance(payload, list):
            raise AngelOneConfigurationError("Angel One instrument master returned an unexpected payload")
        return payload

    def _select_instruments(self, smart_api, instruments: list[Instrument], today: date | None = None) -> list[Instrument]:
        today = today or datetime.now(IST).date()
        selected: list[Instrument] = []
        for index_name, (index_exchange, _ws, _opt_exchange, _opt_ws) in INDEX_SPECS.items():
            index = find_index_instrument(instruments, index_name)
            if index is None:
                logger.warning("no %s index row in the instrument master", index_name)
                continue
            spot = self._fetch_ltp(smart_api, index_exchange, index.symbol, index.token)
            if spot is None:
                logger.warning("could not read the %s spot price", index_name)
                continue
            options = index_options(instruments, index_name, today)
            expiry = choose_expiry(options, today, self.settings.expiry_day_rule)
            if expiry is None:
                continue
            chain_options = [item for item in options if item.expiry == expiry]
            step = strike_step([item.strike for item in chain_options if item.strike is not None])
            window = strikes_around([item.strike for item in chain_options], spot, self.settings.angel_option_strike_window)
            subscribed = {item.token for item in chain_options if item.strike in window}
            self._chains[index_name] = _Chain(index_name, chain_options, step, spot, subscribed)
            self._index_tokens[index_name] = index.token
            selected.append(index)
            selected.extend(item for item in chain_options if item.token in subscribed)
        self._token_to_instrument = {item.token: item for item in selected}
        for chain in self._chains.values():
            for item in chain.options:
                self._token_to_instrument.setdefault(item.token, item)
        return selected

    def _fetch_ltp(self, smart_api, exchange: str, symbol: str, token: str) -> float | None:
        response = smart_api.ltpData(exchange, symbol, token) or {}
        data = response.get("data") or {}
        try:
            return float(data["ltp"])
        except (KeyError, TypeError, ValueError):
            return None

    def _subscribed_tokens(self) -> dict[int, list[str]]:
        grouped: dict[int, list[str]] = defaultdict(list)
        for index_name, token in self._index_tokens.items():
            grouped[INDEX_SPECS[index_name][1]].append(token)
        for index_name, chain in self._chains.items():
            grouped[INDEX_SPECS[index_name][3]].extend(sorted(chain.subscribed))
        return grouped

    # Connection supervision -----------------------------------------------------

    def _new_websocket(self):
        from SmartApi.smartWebSocketV2 import SmartWebSocketV2

        # max_retry_attempt=0: the library's own retry sleeps and reconnects inside its
        # error callback; the supervisor below owns reconnecting instead.
        websocket = SmartWebSocketV2(
            self._session["jwt"],
            self.settings.angel_api_key,
            self.settings.angel_client_code,
            self._session["feed"],
            max_retry_attempt=0,
        )
        websocket.on_data = self._on_data
        websocket.on_open = self._on_open
        websocket.on_error = self._on_error
        websocket.on_close = self._on_close
        return websocket

    def _supervise(self) -> None:
        self._failures = 0
        while not self._stop_event.is_set():
            try:
                self._websocket = self._new_websocket()
                self._websocket.connect()  # blocks until the connection closes
            except Exception as exc:
                self._last_error = f"WebSocket: {exc}"
                logger.warning("Angel One WebSocket failed: %s", exc)
            self._connected = False
            if self._stop_event.is_set():
                break
            self._failures += 1
            self._reconnects += 1
            self._status = "reconnecting"
            if self._failures % RELOGIN_EVERY_N_FAILURES == 0:
                try:
                    self._login()
                    logger.info("Angel One session refreshed after %s failed connections", self._failures)
                except Exception as exc:
                    self._last_error = f"re-login failed: {exc}"
            delay = min(RECONNECT_MAX_DELAY, 2 ** min(self._failures, 6))
            logger.warning("Angel One feed disconnected; reconnecting in %ss", delay)
            self._stop_event.wait(delay)

    def _close_socket(self) -> None:
        websocket = self._websocket
        if websocket is not None:
            close = getattr(websocket, "close_connection", None)
            if callable(close):
                try:
                    close()
                except Exception:  # already closed
                    pass

    def _heartbeat_loop(self) -> None:
        while not self._stop_event.wait(HEARTBEAT_SECONDS):
            now = datetime.now(IST)
            healthy, reason = self._health(now)
            if not healthy and self._connected and in_market_hours(now):
                # Connected but silent: the socket is probably half-dead. Force a reconnect.
                logger.warning("Angel One feed silent; forcing a reconnect (%s)", reason)
                self._close_socket()
            self._emit(FeedStatus(timestamp=now.isoformat(), healthy=healthy, reason=reason), count=False)

    def _health(self, now: datetime) -> tuple[bool, str]:
        if not self._connected:
            return False, "disconnected"
        if self._paused:
            return False, "paused"
        if in_market_hours(now):
            if self._last_data_at is None:
                return False, "no prices received yet"
            silent = wall_time.monotonic() - self._last_data_at
            if silent > self.settings.feed_stale_seconds:
                return False, f"no prices for {silent:.0f}s"
        return True, ""

    # WebSocket callbacks ----------------------------------------------------------

    def _on_open(self, *_args) -> None:
        self._connected = True
        self._failures = 0
        self._status = "running"
        self._last_data_at = wall_time.monotonic()
        token_list = [{"exchangeType": kind, "tokens": tokens} for kind, tokens in self._subscribed_tokens().items()]
        self._websocket.subscribe("tradewing", SNAP_QUOTE_MODE, token_list)

    def _on_error(self, *args) -> None:
        if not self._stop_event.is_set():
            self._last_error = "Angel One WebSocket error: " + " ".join(str(arg) for arg in args if isinstance(arg, str))

    def _on_close(self, *_args) -> None:
        self._connected = False

    def _on_data(self, *_args) -> None:
        payload = _args[-1] if _args else None
        if not isinstance(payload, dict):
            return
        self._last_data_at = wall_time.monotonic()
        if self._paused:
            return
        token = str(payload.get("token") or "")
        instrument = self._token_to_instrument.get(token)
        price = _price_from_feed(payload.get("last_traded_price"))
        if instrument is None or price is None:
            return
        timestamp = _feed_timestamp(payload.get("exchange_timestamp"))
        if instrument.option_type in {"CE", "PE"}:
            bid, ask = best_bid_ask(payload.get("best_5_buy_data"), payload.get("best_5_sell_data"), price)
            self._emit(OptionQuoteData(
                timestamp=timestamp.isoformat(),
                index_name=instrument.name.upper(),
                expiry=instrument.expiry.isoformat() if instrument.expiry else "",
                strike=instrument.strike or 0,
                option_type=instrument.option_type,
                bid=bid,
                ask=ask,
                last_price=price,
                lot_size=instrument.lot_size,
            ))
            return
        index_name = next((name for name, index_token in self._index_tokens.items() if index_token == token), None)
        if index_name is None:
            return
        # Candles are built by the engine's CandleBuilder, the same code replay uses.
        self._emit(IndexQuote(timestamp=timestamp.isoformat(), index_name=index_name, price=price))
        self._follow_spot(index_name, price)

    def _follow_spot(self, index_name: str, spot: float) -> None:
        """Re-centre the subscribed strikes once the index has moved two strikes away."""
        chain = self._chains.get(index_name)
        if chain is None or chain.step <= 0 or abs(spot - chain.centre) < 2 * chain.step:
            return
        with self._lock:
            window = strikes_around([item.strike for item in chain.options], spot, self.settings.angel_option_strike_window)
            wanted = {item.token for item in chain.options if item.strike in window}
            added, removed = wanted - chain.subscribed, chain.subscribed - wanted
            chain.centre = spot
            chain.subscribed = wanted
            websocket = self._websocket
            if websocket is None or not self._connected:
                return  # the next _on_open subscribes the new window
            ws_type = INDEX_SPECS[index_name][3]
            try:
                if added:
                    websocket.subscribe("tradewing", SNAP_QUOTE_MODE, [{"exchangeType": ws_type, "tokens": sorted(added)}])
                if removed:
                    websocket.unsubscribe("tradewing", SNAP_QUOTE_MODE, [{"exchangeType": ws_type, "tokens": sorted(removed)}])
                logger.info("%s strikes re-centred on %.0f (+%d -%d)", index_name, spot, len(added), len(removed))
            except Exception as exc:
                self._last_error = f"re-subscribe failed: {exc}"

    def _emit(self, event: MarketEvent, count: bool = True) -> None:
        if count:
            self._latest = event
            self._tick_count += 1
        for callback in self._subscribers:
            result = callback(event)
            if inspect.isawaitable(result) and self._loop is not None:
                future = asyncio.run_coroutine_threadsafe(result, self._loop)
                future.result(timeout=10)
