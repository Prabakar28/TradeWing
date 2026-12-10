from __future__ import annotations

from datetime import datetime, time

from .interfaces import Candle, SignalDecision


def parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value)


class ORBStrategy:
    def __init__(self, opening_range_minutes: int = 15, candle_interval_minutes: int = 5):
        self.opening_range_minutes = opening_range_minutes
        self.candle_interval_minutes = candle_interval_minutes
        self._ranges: dict[tuple[str, str], dict[str, float]] = {}
        self._traded_sessions: set[tuple[str, str]] = set()

    def reset(self) -> None:
        self._ranges.clear()
        self._traded_sessions.clear()

    def on_candle(self, candle: Candle) -> SignalDecision | None:
        return self.generate_signal(candle)

    def generate_signal(self, candle: Candle) -> SignalDecision | None:
        timestamp = parse_timestamp(candle.timestamp)
        session_key = (candle.index_name, timestamp.date().isoformat())
        market_time = timestamp.time().replace(tzinfo=None)
        opening_start = time(9, 15)
        opening_end_minutes = 9 * 60 + 15 + self.opening_range_minutes
        current_minutes = market_time.hour * 60 + market_time.minute

        if current_minutes < 9 * 60 + 15:
            return None

        if current_minutes < opening_end_minutes:
            opening_range = self._ranges.setdefault(
                session_key,
                {"high": candle.high, "low": candle.low},
            )
            opening_range["high"] = max(opening_range["high"], candle.high)
            opening_range["low"] = min(opening_range["low"], candle.low)
            return None

        if market_time < time(9, 30) or market_time > time(14, 30):
            return None
        if session_key in self._traded_sessions or session_key not in self._ranges:
            return None

        opening_range = self._ranges[session_key]
        if candle.close > opening_range["high"]:
            self._traded_sessions.add(session_key)
            return SignalDecision(
                timestamp=candle.timestamp,
                index_name=candle.index_name,
                direction="UP",
                reason=f"ORB upside breakout above {opening_range['high']:.2f}",
                range_high=opening_range["high"],
                range_low=opening_range["low"],
            )
        if candle.close < opening_range["low"]:
            self._traded_sessions.add(session_key)
            return SignalDecision(
                timestamp=candle.timestamp,
                index_name=candle.index_name,
                direction="DOWN",
                reason=f"ORB downside breakout below {opening_range['low']:.2f}",
                range_high=opening_range["high"],
                range_low=opening_range["low"],
            )
        return None
