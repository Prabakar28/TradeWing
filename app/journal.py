from __future__ import annotations

import json

from sqlalchemy import delete, desc, func, select
from sqlalchemy.orm import Session

from .interfaces import Candle, SignalDecision
from .models import Event, Fill, MarketCandle, OptionQuote, Order, Position, Run, Signal, Trade, utc_now_iso


class SqlTradeJournal:
    def record_candle(self, session: Session, candle: Candle) -> None:
        # A candle is stored once per index and start time; replaying a day that is
        # already in the database must not fail on the unique constraint.
        exists = session.execute(
            select(MarketCandle.id).where(
                MarketCandle.timestamp == candle.timestamp,
                MarketCandle.index_name == candle.index_name,
            )
        ).first()
        if exists:
            return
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

    def event(
        self,
        session: Session,
        event_type: str,
        message: str,
        payload: dict | None = None,
        is_error: bool = False,
        run_id: int | None = None,
    ) -> None:
        session.add(
            Event(
                run_id=run_id,
                timestamp=utc_now_iso(),
                event_type=event_type,
                message=message,
                payload=json.dumps(payload or {}, sort_keys=True),
                is_error=is_error,
            )
        )

    def record_signal(self, session: Session, decision: SignalDecision, status: str = "CREATED", run_id: int | None = None) -> Signal:
        signal = Signal(
            run_id=run_id,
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

    @staticmethod
    def _scoped(query, model, run_id: int | None):
        return query.where(model.run_id == run_id) if run_id is not None else query

    def latest(self, session: Session, model, limit: int = 100, run_id: int | None = None) -> list[dict]:
        query = self._scoped(select(model), model, run_id).order_by(desc(model.id)).limit(limit)
        return [self.serialize(row) for row in session.execute(query).scalars().all()]

    def open_positions(self, session: Session, run_id: int | None = None) -> list[Position]:
        query = self._scoped(select(Position).where(Position.status == "OPEN"), Position, run_id)
        return session.execute(query.order_by(Position.id)).scalars().all()

    def trades(self, session: Session, limit: int = 100, run_id: int | None = None) -> list[Trade]:
        query = self._scoped(select(Trade), Trade, run_id).order_by(desc(Trade.id)).limit(limit)
        return session.execute(query).scalars().all()

    def orders(self, session: Session, limit: int = 100, run_id: int | None = None) -> list[Order]:
        query = self._scoped(select(Order), Order, run_id).order_by(desc(Order.id)).limit(limit)
        return session.execute(query).scalars().all()

    def positions(self, session: Session, limit: int = 100, run_id: int | None = None) -> list[Position]:
        query = self._scoped(select(Position), Position, run_id).order_by(desc(Position.id)).limit(limit)
        return session.execute(query).scalars().all()

    def fills(self, session: Session, limit: int = 100) -> list[Fill]:
        return session.execute(select(Fill).order_by(desc(Fill.id)).limit(limit)).scalars().all()

    # Runs -----------------------------------------------------------------

    def create_run(self, session: Session, kind: str, label: str, market_date: str | None) -> Run:
        run = Run(kind=kind, label=label, market_date=market_date, started_at=utc_now_iso(), status="running")
        session.add(run)
        session.flush()
        return run

    def finish_run(self, session: Session, run_id: int, status: str) -> None:
        run = session.get(Run, run_id)
        if run is not None and run.status == "running":
            run.status = status
            run.ended_at = utc_now_iso()

    def latest_run(self, session: Session) -> Run | None:
        return session.execute(select(Run).order_by(desc(Run.id)).limit(1)).scalar_one_or_none()

    def latest_live_run(self, session: Session, market_date: str) -> Run | None:
        query = select(Run).where(Run.kind == "live", Run.market_date == market_date)
        return session.execute(query.order_by(desc(Run.id)).limit(1)).scalar_one_or_none()

    def open_live_run(self, session: Session, market_date: str) -> Run | None:
        query = select(Run).where(Run.kind == "live", Run.market_date == market_date, Run.status == "running")
        return session.execute(query.order_by(desc(Run.id)).limit(1)).scalar_one_or_none()

    def runs(self, session: Session, limit: int = 50, replay_limit: int | None = None) -> list[dict]:
        """Newest first. With ``replay_limit``, only that many replay runs are listed; live days are all kept.

        Older replay runs stay in the database; they are just not listed.
        """
        pnl = (
            select(Trade.run_id, func.count(Trade.id).label("trades"), func.coalesce(func.sum(Trade.net_pnl), 0.0).label("pnl"))
            .group_by(Trade.run_id)
            .subquery()
        )
        rows = session.execute(
            select(Run, pnl.c.trades, pnl.c.pnl).outerjoin(pnl, pnl.c.run_id == Run.id).order_by(desc(Run.id)).limit(limit)
        ).all()
        if replay_limit is not None:
            kept, replays = [], 0
            for row in rows:
                if row[0].kind != "live":
                    replays += 1
                    if replays > replay_limit:
                        continue
                kept.append(row)
            rows = kept
        return [
            {**self.serialize(run), "trade_count": int(trades or 0), "realized_pnl": round(float(total or 0), 4)}
            for run, trades, total in rows
        ]

    def delete_run(self, session: Session, run_id: int) -> None:
        order_ids = select(Order.id).where(Order.run_id == run_id)
        session.execute(delete(Fill).where(Fill.order_id.in_(order_ids)))
        for model in (Order, Trade, Position, Signal, Event):
            session.execute(delete(model).where(model.run_id == run_id))
        session.execute(delete(Run).where(Run.id == run_id))
