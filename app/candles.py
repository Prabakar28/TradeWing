from __future__ import annotations

from datetime import datetime, timedelta

from .interfaces import Candle, CandleClosed, IndexQuote

SESSION_OPEN_MINUTES = 9 * 60 + 15


class CandleBuilder:
    """Aggregates index price updates into fixed-interval candles.

    Buckets are anchored to the 09:15 session open, so any interval lines up with the
    opening range. A candle is only released once time has reached its end, either
    from a newer price for that index or from any later event passed to ``advance``.
    That makes acting on a candle before it closes impossible.
    """

    def __init__(self, interval_minutes: int = 5):
        if interval_minutes <= 0:
            raise ValueError("candle interval must be positive")
        self.interval_minutes = interval_minutes
        self.interval = timedelta(minutes=interval_minutes)
        self._open: dict[str, dict] = {}

    def bucket_start(self, moment: datetime) -> datetime:
        minutes = moment.hour * 60 + moment.minute
        offset = (minutes - SESSION_OPEN_MINUTES) % self.interval_minutes
        return moment.replace(second=0, microsecond=0) - timedelta(minutes=offset)

    def add(self, quote: IndexQuote) -> list[CandleClosed]:
        moment = datetime.fromisoformat(quote.timestamp)
        closed = self.advance(moment)
        state = self._open.get(quote.index_name)
        if state is None:
            self._open[quote.index_name] = {
                "start": self.bucket_start(moment),
                "open": quote.price,
                "high": quote.price,
                "low": quote.price,
                "close": quote.price,
                "volume": quote.volume,
            }
        else:
            state["high"] = max(state["high"], quote.price)
            state["low"] = min(state["low"], quote.price)
            state["close"] = quote.price
            state["volume"] += quote.volume
        return closed

    def advance(self, moment: datetime) -> list[CandleClosed]:
        closed: list[CandleClosed] = []
        for index_name, state in list(self._open.items()):
            end = state["start"] + self.interval
            if moment >= end:
                closed.append(
                    CandleClosed(
                        candle=Candle(
                            timestamp=state["start"].isoformat(),
                            index_name=index_name,
                            open=state["open"],
                            high=state["high"],
                            low=state["low"],
                            close=state["close"],
                            volume=state["volume"],
                        ),
                        closed_at=end.isoformat(),
                    )
                )
                del self._open[index_name]
        return closed

    def forming(self, index_name: str) -> Candle | None:
        """The candle still being built, for display only."""
        state = self._open.get(index_name)
        if state is None:
            return None
        return Candle(state["start"].isoformat(), index_name, state["open"], state["high"], state["low"], state["close"], state["volume"])

    def reset(self) -> None:
        self._open.clear()
