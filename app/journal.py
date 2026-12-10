from __future__ import annotations

import json

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from .interfaces import MarketTick, SignalDecision
from .models import Event, Fill, MarketCandle, OptionQuote, Order, Position, Signal, Trade, utc_now_iso


class SqlTradeJournal:
    def record_tick(self, session: Session, tick: MarketTick) -> None:
        for candle in tick.candles:
            session.add(
                MarketCandle(
                    timestamp=candle.timestamp,
                    index_name=candle.index_name,
                    open=candle.open,
                    high=candle.high,
                    low=candle.low,
                    close=candle.close,
                    volume=candle.volume,
                )
            )
        for quote in tick.option_quotes:
            session.add(
                OptionQuote(
                    timestamp=quote.timestamp,
                    index_name=quote.index_name,
                    expiry=quote.expiry,
                    strike=quote.strike,
                    option_type=quote.option_type,
                    bid=quote.bid,
                    ask=quote.ask,
                    last_price=quote.last_price,
                )
            )

    def event(self, session: Session, event_type: str, message: str, payload: dict | None = None, is_error: bool = False) -> None:
        session.add(
            Event(
                timestamp=utc_now_iso(),
                event_type=event_type,
                message=message,
                payload=json.dumps(payload or {}, sort_keys=True),
                is_error=is_error,
            )
        )

    def record_signal(self, session: Session, decision: SignalDecision, status: str = "CREATED") -> Signal:
        signal = Signal(
            timestamp=decision.timestamp,
            index_name=decision.index_name,
            direction=decision.direction,
            reason=decision.reason,
            range_high=decision.range_high,
            range_low=decision.range_low,
            status=status,
        )
        session.add(signal)
        return signal

    @staticmethod
    def serialize(model) -> dict:
        return {column.name: getattr(model, column.name) for column in model.__table__.columns}

    def latest(self, session: Session, model, limit: int = 100) -> list[dict]:
        rows = session.execute(select(model).order_by(desc(model.id)).limit(limit)).scalars().all()
        return [self.serialize(row) for row in rows]

    def open_positions(self, session: Session) -> list[Position]:
        return session.execute(select(Position).where(Position.status == "OPEN").order_by(Position.id)).scalars().all()

    def trades(self, session: Session, limit: int = 100) -> list[Trade]:
        return session.execute(select(Trade).order_by(desc(Trade.id)).limit(limit)).scalars().all()

    def orders(self, session: Session, limit: int = 100) -> list[Order]:
        return session.execute(select(Order).order_by(desc(Order.id)).limit(limit)).scalars().all()

    def positions(self, session: Session, limit: int = 100) -> list[Position]:
        return session.execute(select(Position).order_by(desc(Position.id)).limit(limit)).scalars().all()

    def fills(self, session: Session, limit: int = 100) -> list[Fill]:
        return session.execute(select(Fill).order_by(desc(Fill.id)).limit(limit)).scalars().all()
