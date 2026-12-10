from __future__ import annotations

from .interfaces import FillResult, OptionQuoteData, OrderRequest


class LiveTradingDisabled(RuntimeError):
    """Raised whenever Phase 1 code attempts to place a live order."""


class MockBrokerAdapter:
    def __init__(self):
        self.orders: dict[str, FillResult] = {}

    def place_order(self, request: OrderRequest, quote: OptionQuoteData) -> FillResult:
        price = quote.ask if request.side == "BUY" else quote.bid
        result = FillResult(
            client_order_id=request.client_order_id,
            status="FILLED",
            filled_price=price,
            message="simulated fill",
        )
        self.orders[request.client_order_id] = result
        return result

    def modify_order(self, request: OrderRequest) -> FillResult:
        result = FillResult(request.client_order_id, "MODIFIED", request.requested_price, "simulated modification")
        self.orders[request.client_order_id] = result
        return result

    def cancel_order(self, request: OrderRequest) -> FillResult:
        result = FillResult(request.client_order_id, "CANCELLED", None, "simulated cancellation")
        self.orders[request.client_order_id] = result
        return result

    def get_positions(self) -> list[dict]:
        return []

    def get_order_status(self, client_order_id: str) -> FillResult | None:
        return self.orders.get(client_order_id)


class DisabledLiveBrokerAdapter:
    def _reject(self, *_args, **_kwargs):
        raise LiveTradingDisabled("live broker execution is disabled in Phase 1")

    place_order = _reject
    modify_order = _reject
    cancel_order = _reject

    def get_positions(self) -> list[dict]:
        return []

    def get_order_status(self, client_order_id: str) -> None:
        return None
