from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CostModel:
    """Approximate Indian charges for one bought-then-sold index option trade.

    Defaults follow common discount-broker rates for index options. Check them against
    your broker's current charge sheet; they change.
    """

    brokerage_per_order: float = 20.0
    stt_sell_pct: float = 0.001            # STT on the sell-side premium
    exchange_txn_pct: dict[str, float] | None = None  # by exchange, on premium, both sides
    sebi_per_crore: float = 10.0
    stamp_buy_pct: float = 0.00003         # stamp duty on the buy-side premium
    gst_pct: float = 0.18                  # on brokerage + exchange + SEBI charges

    def txn_pct(self, exchange: str) -> float:
        rates = self.exchange_txn_pct or {"NSE": 0.0003503, "BSE": 0.000325}
        return rates.get(exchange, rates["NSE"])

    def charges(self, entry_price: float, exit_price: float, quantity: int, exchange: str) -> float:
        buy_value = entry_price * quantity
        sell_value = exit_price * quantity
        turnover = buy_value + sell_value
        brokerage = 2 * self.brokerage_per_order
        exchange_charges = turnover * self.txn_pct(exchange)
        sebi = turnover * self.sebi_per_crore / 1e7
        stt = sell_value * self.stt_sell_pct
        stamp = buy_value * self.stamp_buy_pct
        gst = (brokerage + exchange_charges + sebi) * self.gst_pct
        return round(brokerage + exchange_charges + sebi + stt + stamp + gst, 2)


NO_COSTS = CostModel(brokerage_per_order=0, stt_sell_pct=0, exchange_txn_pct={"NSE": 0, "BSE": 0}, sebi_per_crore=0, stamp_buy_pct=0)

EXCHANGE_BY_INDEX = {"NIFTY": "NSE", "SENSEX": "BSE"}
