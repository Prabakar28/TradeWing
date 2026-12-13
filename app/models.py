from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, Float, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Run(Base):
    """One replay or one live trading day. Every signal, order, position, trade and event belongs to a run."""

    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)  # replay | live | legacy
    label: Mapped[str] = mapped_column(String(128))
    market_date: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    started_at: Mapped[str] = mapped_column(String(64), default=utc_now_iso)
    ended_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="running", index=True)  # running | completed | stopped


class StrategyDayState(Base):
    """The opening range and traded flag of one index on one day, so a restart resumes the day."""

    __tablename__ = "strategy_day_state"
    __table_args__ = (UniqueConstraint("run_id", "index_name", "session_date", name="uq_strategy_day_state"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(Integer, index=True)
    index_name: Mapped[str] = mapped_column(String(32))
    session_date: Mapped[str] = mapped_column(String(16))
    range_high: Mapped[float | None] = mapped_column(Float, nullable=True)
    range_low: Mapped[float | None] = mapped_column(Float, nullable=True)
    traded: Mapped[bool] = mapped_column(Boolean, default=False)


class MarketCandle(Base):
    __tablename__ = "market_candles"
    __table_args__ = (UniqueConstraint("timestamp", "index_name", name="uq_candle_timestamp_index"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    timestamp: Mapped[str] = mapped_column(String(64), index=True)
    index_name: Mapped[str] = mapped_column(String(32), index=True)
    open: Mapped[float] = mapped_column(Float)
    high: Mapped[float] = mapped_column(Float)
    low: Mapped[float] = mapped_column(Float)
    close: Mapped[float] = mapped_column(Float)
    volume: Mapped[float] = mapped_column(Float, default=0)


class OptionQuote(Base):
    __tablename__ = "option_quotes"
    __table_args__ = (
        UniqueConstraint(
            "timestamp",
            "index_name",
            "expiry",
            "strike",
            "option_type",
            name="uq_option_quote",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    timestamp: Mapped[str] = mapped_column(String(64), index=True)
    index_name: Mapped[str] = mapped_column(String(32), index=True)
    expiry: Mapped[str] = mapped_column(String(32))
    strike: Mapped[float] = mapped_column(Float)
    option_type: Mapped[str] = mapped_column(String(2))
    bid: Mapped[float] = mapped_column(Float)
    ask: Mapped[float] = mapped_column(Float)
    last_price: Mapped[float] = mapped_column(Float)

    @property
    def symbol(self) -> str:
        return f"{self.index_name}-{self.expiry}-{self.strike:g}-{self.option_type}"


class Signal(Base):
    __tablename__ = "signals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    timestamp: Mapped[str] = mapped_column(String(64), index=True)
    index_name: Mapped[str] = mapped_column(String(32), index=True)
    direction: Mapped[str] = mapped_column(String(8))
    reason: Mapped[str] = mapped_column(Text)
    range_high: Mapped[float] = mapped_column(Float)
    range_low: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(16), default="CREATED")


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    client_order_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    position_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    timestamp: Mapped[str] = mapped_column(String(64), index=True)
    index_name: Mapped[str] = mapped_column(String(32), index=True)
    option_symbol: Mapped[str] = mapped_column(String(128))
    side: Mapped[str] = mapped_column(String(8))
    order_type: Mapped[str] = mapped_column(String(16), default="LIMIT")
    role: Mapped[str] = mapped_column(String(16), default="ENTRY")
    quantity: Mapped[int] = mapped_column(Integer)
    requested_price: Mapped[float] = mapped_column(Float)
    filled_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="PENDING")
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class Fill(Base):
    __tablename__ = "fills"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(Integer, index=True)
    timestamp: Mapped[str] = mapped_column(String(64), index=True)
    quantity: Mapped[int] = mapped_column(Integer)
    price: Mapped[float] = mapped_column(Float)


class Position(Base):
    __tablename__ = "positions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    index_name: Mapped[str] = mapped_column(String(32), index=True)
    option_symbol: Mapped[str] = mapped_column(String(128))
    option_type: Mapped[str] = mapped_column(String(2))
    strike: Mapped[float] = mapped_column(Float)
    expiry: Mapped[str] = mapped_column(String(32))
    quantity: Mapped[int] = mapped_column(Integer)
    entry_time: Mapped[str] = mapped_column(String(64))
    entry_price: Mapped[float] = mapped_column(Float)
    stop_price: Mapped[float] = mapped_column(Float)
    target_price: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(16), default="OPEN", index=True)
    exit_time: Mapped[str | None] = mapped_column(String(64), nullable=True)
    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    realized_pnl: Mapped[float] = mapped_column(Float, default=0)


class Trade(Base):
    __tablename__ = "trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    position_id: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    index_name: Mapped[str] = mapped_column(String(32), index=True)
    option_symbol: Mapped[str] = mapped_column(String(128))
    entry_time: Mapped[str] = mapped_column(String(64))
    exit_time: Mapped[str] = mapped_column(String(64))
    entry_price: Mapped[float] = mapped_column(Float)
    exit_price: Mapped[float] = mapped_column(Float)
    quantity: Mapped[int] = mapped_column(Integer)
    exit_reason: Mapped[str] = mapped_column(String(32))
    gross_pnl: Mapped[float] = mapped_column(Float)
    net_pnl: Mapped[float] = mapped_column(Float)


class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    timestamp: Mapped[str] = mapped_column(String(64), index=True)
    event_type: Mapped[str] = mapped_column(String(32), index=True)
    message: Mapped[str] = mapped_column(Text)
    payload: Mapped[str] = mapped_column(Text, default="{}")
    is_error: Mapped[bool] = mapped_column(Boolean, default=False)
