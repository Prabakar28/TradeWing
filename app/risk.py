from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class RiskDecision:
    allowed: bool
    reason: str


class DefaultRiskManager:
    def __init__(self, max_daily_loss: float = 1000, max_position_quantity: int = 1):
        self.max_daily_loss = max_daily_loss
        self.max_position_quantity = max_position_quantity

    def check_daily_limits(self, realized_pnl: float) -> tuple[bool, str]:
        if realized_pnl <= -abs(self.max_daily_loss):
            return False, f"daily loss limit reached: {realized_pnl:.2f}"
        return True, "daily limits available"

    def validate_entry(
        self,
        index_name: str,
        open_positions: Sequence[dict],
        realized_pnl: float,
    ) -> tuple[bool, str]:
        allowed, reason = self.check_daily_limits(realized_pnl)
        if not allowed:
            return allowed, reason
        if any(position["index_name"] == index_name and position["status"] == "OPEN" for position in open_positions):
            return False, f"open position already exists for {index_name}"
        return True, "entry allowed"

    def validate_exit(self, position: dict) -> tuple[bool, str]:
        if position.get("status") != "OPEN":
            return False, "position is already closed"
        return True, "exit allowed"
