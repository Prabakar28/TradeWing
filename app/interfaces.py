from __future__ import annotations

from dataclasses import dataclass
from typing import Awaitable, Callable, Protocol, Sequence


@dataclass(frozen=True)
class Candle:
    timestamp: str
    index_name: str
    open: float
    high: float
    low: float
    close: float
    volume: float = 0


@dataclass(frozen=True)
class OptionQuoteData:
    timestamp: str
    index_name: str
    expiry: str
    strike: float
    option_type: str
    bid: float
    ask: float
    last_price: float
    # Units per lot from the exchange (NIFTY 75, SENSEX 20, ...). 1 for practice data.
    lot_size: int = 1

    @property
    def symbol(self) -> str:
        return f"{self.index_name}-{self.expiry}-{self.strike:g}-{self.option_type}"


@dataclass(frozen=True)
class IndexQuote:
    """One index price update (live trade or a replayed price point)."""

    timestamp: str
    index_name: str
    price: float
    volume: float = 0


@dataclass(frozen=True)
class CandleClosed:
    """A finished candle. It may only be acted on at ``closed_at``, never at the candle's start."""

    candle: Candle
    closed_at: str


@dataclass(frozen=True)
class FeedStatus:
    """Heartbeat from a live feed, sent every few seconds whether or not prices arrive.

    ``healthy`` is False while the feed is disconnected or has gone quiet during market
    hours; the engine stops new entries until it is True again. ``timestamp`` is the
    wall-clock time in IST, which also drives the timed 15:15 square-off.
    """

    timestamp: str
    healthy: bool
    reason: str = ""


MarketEvent = IndexQuote | OptionQuoteData | CandleClosed | FeedStatus


@dataclass(frozen=True)
class SignalDecision:
    timestamp: str
    index_name: str
    direction: str
    reason: str
    range_high: float
    range_low: float


@dataclass(frozen=True)
class OrderRequest:
    client_order_id: str
    timestamp: str
    index_name: str
    option_symbol: str
    side: str
    quantity: int
    requested_price: float
    role: str
    reason: str = ""


@dataclass(frozen=True)
class FillResult:
    client_order_id: str
    status: str
    filled_price: float | None
    message: str = ""


EventCallback = Callable[[MarketEvent], Awaitable[None] | None]


class MarketDataProvider(Protocol):
    def subscribe(self, callback: EventCallback) -> None: ...

    async def start_replay(self) -> None: ...

    async def stop_replay(self) -> None: ...

    async def pause_replay(self) -> None: ...

    def get_latest_quote(self) -> MarketEvent | None: ...


class BrokerAdapter(Protocol):
    def place_order(self, request: OrderRequest, quote: OptionQuoteData) -> FillResult: ...

    def modify_order(self, request: OrderRequest) -> FillResult: ...

    def cancel_order(self, request: OrderRequest) -> FillResult: ...

    def get_positions(self) -> Sequence[dict]: ...

    def get_order_status(self, client_order_id: str) -> FillResult | None: ...


class Strategy(Protocol):
    def on_candle(self, candle: Candle) -> SignalDecision | None: ...

    def generate_signal(self, candle: Candle) -> SignalDecision | None: ...


class RiskManager(Protocol):
    def validate_entry(self, index_name: str, open_positions: Sequence[dict], realized_pnl: float) -> tuple[bool, str]: ...

    def validate_exit(self, position: dict) -> tuple[bool, str]: ...

    def check_daily_limits(self, realized_pnl: float) -> tuple[bool, str]: ...


class TradeJournal(Protocol):
    def record_signal(self, decision: SignalDecision) -> None: ...

    def record_order(self, request: OrderRequest, result: FillResult) -> None: ...

    def record_fill(self, fill: FillResult) -> None: ...

    def record_exit(self, position: dict, reason: str) -> None: ...
