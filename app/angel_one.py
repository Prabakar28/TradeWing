from __future__ import annotations

import asyncio
import inspect
import json
import threading
import urllib.request
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .config import Settings
from .interfaces import Candle, MarketTick, OptionQuoteData, TickCallback


IST = ZoneInfo("Asia/Kolkata")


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
    )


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


class AngelOneLiveMarketDataProvider:
    """Angel One SmartAPI feed adapter for paper-trading decisions.

    This class only authenticates for market data and opens a WebSocket feed.
    It deliberately has no order-placement methods; the trading engine receives
    a MockBrokerAdapter in Phase 1.
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self._subscribers: list[TickCallback] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._paused = False
        self._status = "stopped"
        self._last_error: str | None = None
        self._latest: MarketTick | None = None
        self._tick_count = 0
        self._smart_api = None
        self._websocket = None
        self._token_to_instrument: dict[str, Instrument] = {}
        self._option_quotes: dict[str, OptionQuoteData] = {}
        self._candle_state: dict[str, dict[str, Any]] = {}
        self._exchange_types: dict[str, tuple[int, int]] = {}

    def subscribe(self, callback: TickCallback) -> None:
        self._subscribers.append(callback)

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
        self._thread = threading.Thread(target=self._connect_websocket, name="angel-one-feed", daemon=True)
        self._thread.start()

    async def stop_replay(self) -> None:
        self._stop_event.set()
        self._paused = False
        websocket = self._websocket
        if websocket is not None:
            close = getattr(websocket, "close_connection", None)
            if callable(close):
                close()
        if self._thread and self._thread is not threading.current_thread():
            await asyncio.to_thread(self._thread.join, 5)
        self._status = "stopped"

    async def pause_replay(self) -> None:
        if self._status == "running":
            self._paused = True

    async def resume_replay(self) -> None:
        if self._status in {"running", "paused"}:
            self._paused = False
            self._status = "running"

    def get_latest_quote(self) -> MarketTick | None:
        return self._latest

    @property
    def status(self) -> str:
        if self._paused:
            return "paused"
        return self._status

    @property
    def progress(self) -> dict[str, Any]:
        return {"current": self._tick_count, "total": None, "source": "angel_one", "error": self._last_error}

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

    def _prepare_feed(self) -> None:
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
        feed_token = data.get("feedToken") or smart_api.getfeedToken()
        rows = self._download_instrument_master()
        instruments = [normalize_instrument(row) for row in rows]
        selected = self._select_instruments(smart_api, instruments)
        if not selected:
            raise AngelOneConfigurationError("could not resolve NIFTY/SENSEX index or option contracts from instrument master")

        try:
            from SmartApi.smartWebSocketV2 import SmartWebSocketV2
        except ImportError as exc:
            raise AngelOneConfigurationError("SmartAPI WebSocket dependency is not installed") from exc

        self._smart_api = smart_api
        self._token_to_instrument = {item.token: item for item in selected}
        self._websocket = SmartWebSocketV2(
            data["jwtToken"],
            self.settings.angel_api_key,
            self.settings.angel_client_code,
            feed_token,
        )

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

    def _select_instruments(self, smart_api, instruments: list[Instrument]) -> list[Instrument]:
        selected: list[Instrument] = []
        index_specs = {
            "NIFTY": ("NSE", 1, "NFO", 2),
            "SENSEX": ("BSE", 3, "BFO", 4),
        }
        for index_name, (index_exchange, index_exchange_type, option_exchange, option_exchange_type) in index_specs.items():
            index_candidates = [
                item for item in instruments
                if item.exchange == index_exchange
                and item.option_type is None
                and (item.symbol.upper() == index_name or item.name.upper() == index_name)
            ]
            if not index_candidates:
                continue
            index = index_candidates[0]
            spot = self._fetch_ltp(smart_api, index_exchange, index.symbol, index.token)
            if spot is None:
                continue
            option_candidates = [
                item for item in instruments
                if item.exchange == option_exchange
                and item.option_type in {"CE", "PE"}
                and item.strike is not None
                and item.expiry is not None
                and item.expiry >= date.today()
                and (item.name.upper() == index_name or item.symbol.upper().startswith(index_name))
            ]
            if not option_candidates:
                continue
            nearest_expiry = min(item.expiry for item in option_candidates if item.expiry is not None)
            expiry_options = [item for item in option_candidates if item.expiry == nearest_expiry]
            strikes = sorted({item.strike for item in expiry_options if item.strike is not None}, key=lambda value: abs(value - spot))
            selected_strikes = set(strikes[: max(1, self.settings.angel_option_strike_window)])
            selected.extend([index])
            selected.extend(item for item in expiry_options if item.strike in selected_strikes)
            # Keep exchange type available for subscription construction.
            self._exchange_types[index_name] = (index_exchange_type, option_exchange_type)
        return selected

    def _fetch_ltp(self, smart_api, exchange: str, symbol: str, token: str) -> float | None:
        response = smart_api.ltpData(exchange, symbol, token) or {}
        data = response.get("data") or {}
        try:
            return float(data["ltp"])
        except (KeyError, TypeError, ValueError):
            return None

    def _connect_websocket(self) -> None:
        websocket = self._websocket
        if websocket is None:
            self._status = "error"
            self._last_error = "WebSocket was not initialized"
            return
        websocket.on_data = self._on_data
        websocket.on_open = self._on_open
        websocket.on_error = self._on_error
        websocket.on_close = self._on_close
        try:
            websocket.connect()
        except Exception as exc:
            if not self._stop_event.is_set():
                self._status = "error"
                self._last_error = str(exc)

    def _on_open(self, *_args) -> None:
        grouped: dict[int, list[str]] = defaultdict(list)
        for token, instrument in self._token_to_instrument.items():
            index_name = "NIFTY" if instrument.name.upper() == "NIFTY" or instrument.symbol.upper().startswith("NIFTY") else "SENSEX"
            exchange_types = self._exchange_types.get(index_name)
            if instrument.option_type is None:
                exchange_type = exchange_types[0] if exchange_types else 1
            else:
                exchange_type = exchange_types[1] if exchange_types else 2
            grouped[exchange_type].append(token)
        token_list = [{"exchangeType": exchange_type, "tokens": tokens} for exchange_type, tokens in grouped.items()]
        self._websocket.subscribe("tradewing", 2, token_list)

    def _on_error(self, *_args) -> None:
        if not self._stop_event.is_set():
            self._status = "error"
            self._last_error = "Angel One WebSocket error"

    def _on_close(self, *_args) -> None:
        if not self._stop_event.is_set():
            self._status = "stopped"

    def _on_data(self, *_args) -> None:
        payload = _args[-1] if _args else None
        if self._paused or not isinstance(payload, dict):
            return
        token = str(payload.get("token") or "")
        instrument = self._token_to_instrument.get(token)
        price = _price_from_feed(payload.get("last_traded_price"))
        if instrument is None or price is None:
            return
        timestamp = _feed_timestamp(payload.get("exchange_timestamp"))
        if instrument.option_type in {"CE", "PE"}:
            bid = self._best_price(payload.get("best_5_buy_data")) or price
            ask = self._best_price(payload.get("best_5_sell_data")) or price
            self._option_quotes[token] = OptionQuoteData(
                timestamp=timestamp.isoformat(),
                index_name="NIFTY" if instrument.exchange == "NFO" else "SENSEX",
                expiry=instrument.expiry.isoformat() if instrument.expiry else "",
                strike=instrument.strike or 0,
                option_type=instrument.option_type,
                bid=bid,
                ask=ask,
                last_price=price,
            )
            return
        self._update_candle(instrument, price, timestamp)

    @staticmethod
    def _best_price(value: Any) -> float | None:
        if not isinstance(value, list) or not value:
            return None
        item = value[0]
        return _price_from_feed(item.get("price")) if isinstance(item, dict) else None

    def _update_candle(self, instrument: Instrument, price: float, timestamp: datetime) -> None:
        index_name = instrument.symbol.upper() if instrument.symbol.upper() in {"NIFTY", "SENSEX"} else instrument.name.upper()
        if index_name not in {"NIFTY", "SENSEX"}:
            return
        bucket = timestamp.replace(minute=(timestamp.minute // 5) * 5, second=0, microsecond=0)
        current = self._candle_state.get(index_name)
        if current and current["bucket"] != bucket:
            candle = Candle(
                timestamp=current["bucket"].isoformat(),
                index_name=index_name,
                open=current["open"],
                high=current["high"],
                low=current["low"],
                close=current["close"],
                volume=current["volume"],
            )
            self._emit(MarketTick(
                # The candle is completed at the new bucket boundary. Use the
                # boundary timestamp for exits/square-off while keeping the
                # candle's own start timestamp for strategy calculations.
                timestamp=timestamp.isoformat(),
                candles=(candle,),
                option_quotes=tuple(self._option_quotes.values()),
            ))
            current = None
        if current is None:
            self._candle_state[index_name] = {
                "bucket": bucket, "open": price, "high": price, "low": price, "close": price, "volume": 0
            }
        else:
            current["high"] = max(current["high"], price)
            current["low"] = min(current["low"], price)
            current["close"] = price

    def _emit(self, tick: MarketTick) -> None:
        self._latest = tick
        self._tick_count += 1
        for callback in self._subscribers:
            result = callback(tick)
            if inspect.isawaitable(result) and self._loop is not None:
                future = asyncio.run_coroutine_threadsafe(result, self._loop)
                future.result(timeout=10)
