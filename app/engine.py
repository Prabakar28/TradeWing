from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import func, select

from .broker import MockBrokerAdapter
from .config import Settings
from .interfaces import MarketTick, OptionQuoteData, OrderRequest, SignalDecision
from .journal import SqlTradeJournal
from .models import Fill, Order, Position, Trade
from .risk import DefaultRiskManager
from .strategy import ORBStrategy, parse_timestamp


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class TradingEngine:
    def __init__(self, settings: Settings, session_factory, broker=None):
        self.settings = settings
        self.session_factory = session_factory
        self.broker = broker or MockBrokerAdapter()
        self.journal = SqlTradeJournal()
        self.strategy = ORBStrategy(settings.opening_range_minutes, settings.candle_interval_minutes)
        self.risk = DefaultRiskManager(settings.max_daily_loss, settings.max_position_quantity)
        self.last_tick: MarketTick | None = None
        self.processed_ticks = 0
        self.system_status = "idle"

    def reset(self) -> None:
        self.strategy.reset()
        self.last_tick = None
        self.processed_ticks = 0
        self.system_status = "idle"

    def process_tick(self, tick: MarketTick) -> None:
        self.last_tick = tick
        self.processed_ticks += 1
        self.system_status = "running"
        with self.session_factory() as session:
            self.journal.record_tick(session, tick)
            self._handle_open_positions(session, tick)
            for candle in tick.candles:
                decision = self.strategy.on_candle(candle)
                if decision:
                    self._handle_signal(session, decision, candle.close, tick.option_quotes)
            session.commit()

    def _handle_signal(self, session, decision: SignalDecision, underlying_price: float, quotes: tuple[OptionQuoteData, ...]) -> None:
        realized_pnl = self._realized_pnl(session, decision.timestamp[:10])
        open_positions = [
            {"index_name": position.index_name, "status": position.status}
            for position in self.journal.open_positions(session)
        ]
        allowed, reason = self.risk.validate_entry(decision.index_name, open_positions, realized_pnl)
        signal = self.journal.record_signal(session, decision, "ACCEPTED" if allowed else "BLOCKED")
        if not allowed:
            self.journal.event(session, "RISK_BLOCK", reason, {"signal_id": signal.id, "index_name": decision.index_name})
            return

        option_type = "CE" if decision.direction == "UP" else "PE"
        quote = self._select_atm_quote(quotes, decision.index_name, option_type, underlying_price)
        if quote is None:
            signal.status = "BLOCKED"
            self.journal.event(session, "SIGNAL_BLOCKED", "no matching option quote", {"index_name": decision.index_name})
            return

        entry_request = OrderRequest(
            client_order_id=new_id("ENTRY"),
            timestamp=decision.timestamp,
            index_name=decision.index_name,
            option_symbol=quote.symbol,
            side="BUY",
            quantity=self.settings.max_position_quantity,
            requested_price=quote.ask,
            role="ENTRY",
            reason=decision.reason,
        )
        result = self.broker.place_order(entry_request, quote)
        order = Order(
            client_order_id=entry_request.client_order_id,
            timestamp=entry_request.timestamp,
            index_name=entry_request.index_name,
            option_symbol=entry_request.option_symbol,
            side=entry_request.side,
            order_type="LIMIT",
            role=entry_request.role,
            quantity=entry_request.quantity,
            requested_price=entry_request.requested_price,
            filled_price=result.filled_price,
            status=result.status,
            reason=entry_request.reason,
        )
        session.add(order)
        session.flush()
        if result.status != "FILLED" or result.filled_price is None:
            self.journal.event(session, "ORDER_REJECTED", result.message, {"order_id": entry_request.client_order_id}, True)
            return

        session.add(Fill(order_id=order.id, timestamp=decision.timestamp, quantity=entry_request.quantity, price=result.filled_price))
        position = Position(
            index_name=decision.index_name,
            option_symbol=quote.symbol,
            option_type=quote.option_type,
            strike=quote.strike,
            expiry=quote.expiry,
            quantity=entry_request.quantity,
            entry_time=decision.timestamp,
            entry_price=result.filled_price,
            stop_price=round(result.filled_price * (1 - self.settings.stop_loss_pct), 4),
            target_price=round(result.filled_price * (1 + self.settings.target_pct), 4),
            status="OPEN",
        )
        session.add(position)
        session.flush()
        for role, price in (("STOP", position.stop_price), ("TARGET", position.target_price)):
            session.add(
                Order(
                    client_order_id=new_id(role),
                    position_id=position.id,
                    timestamp=decision.timestamp,
                    index_name=decision.index_name,
                    option_symbol=quote.symbol,
                    side="SELL",
                    order_type="LIMIT",
                    role=role,
                    quantity=entry_request.quantity,
                    requested_price=price,
                    status="WORKING",
                    reason=f"OCO {role.lower()} for position {position.id}",
                )
            )
        self.journal.event(
            session,
            "POSITION_OPENED",
            f"opened {quote.symbol}",
            {"position_id": position.id, "stop_price": position.stop_price, "target_price": position.target_price},
        )

    def _handle_open_positions(self, session, tick: MarketTick) -> None:
        current_time = parse_timestamp(tick.timestamp).time().replace(tzinfo=None)
        for position in list(self.journal.open_positions(session)):
            quote = next((item for item in tick.option_quotes if item.symbol == position.option_symbol), None)
            if quote is None:
                continue
            reason = None
            if current_time >= datetime.strptime("15:15", "%H:%M").time():
                reason = "SQUARE_OFF"
            elif quote.bid <= position.stop_price:
                reason = "STOP_LOSS"
            elif quote.bid >= position.target_price:
                reason = "TARGET"
            if reason:
                self._close_position(session, position, quote, tick.timestamp, reason)

    def _close_position(self, session, position: Position, quote: OptionQuoteData, timestamp: str, reason: str) -> None:
        allowed, _ = self.risk.validate_exit({"status": position.status})
        if not allowed:
            return
        exit_price = quote.bid
        triggered_role = "STOP" if reason == "STOP_LOSS" else "TARGET" if reason == "TARGET" else "EXIT"
        working_orders = session.execute(
            select(Order).where(Order.position_id == position.id, Order.status == "WORKING")
        ).scalars().all()
        triggered_order = next((order for order in working_orders if order.role == triggered_role), None)
        if triggered_order is None:
            triggered_order = Order(
                client_order_id=new_id("EXIT"),
                position_id=position.id,
                timestamp=timestamp,
                index_name=position.index_name,
                option_symbol=position.option_symbol,
                side="SELL",
                order_type="LIMIT",
                role="EXIT",
                quantity=position.quantity,
                requested_price=exit_price,
                status="FILLED",
                filled_price=exit_price,
                reason=reason,
            )
            session.add(triggered_order)
            session.flush()
        else:
            triggered_order.status = "FILLED"
            triggered_order.filled_price = exit_price
            triggered_order.timestamp = timestamp
            triggered_order.reason = reason
        for order in working_orders:
            if order.id != triggered_order.id:
                order.status = "CANCELLED"
                order.reason = f"OCO cancelled after {reason}"
        session.add(Fill(order_id=triggered_order.id, timestamp=timestamp, quantity=position.quantity, price=exit_price))
        position.status = "CLOSED"
        position.exit_time = timestamp
        position.exit_price = exit_price
        position.exit_reason = reason
        position.realized_pnl = round((exit_price - position.entry_price) * position.quantity, 4)
        session.add(
            Trade(
                position_id=position.id,
                index_name=position.index_name,
                option_symbol=position.option_symbol,
                entry_time=position.entry_time,
                exit_time=timestamp,
                entry_price=position.entry_price,
                exit_price=exit_price,
                quantity=position.quantity,
                exit_reason=reason,
                gross_pnl=position.realized_pnl,
                net_pnl=position.realized_pnl,
            )
        )
        self.journal.event(session, "POSITION_CLOSED", f"closed position {position.id}: {reason}", {"pnl": position.realized_pnl})

    def emergency_square_off(self) -> int:
        tick = self.last_tick
        if tick is None:
            return 0
        closed = 0
        with self.session_factory() as session:
            for position in list(self.journal.open_positions(session)):
                quote = next((item for item in tick.option_quotes if item.symbol == position.option_symbol), None)
                if quote:
                    self._close_position(session, position, quote, tick.timestamp, "EMERGENCY")
                    closed += 1
            session.commit()
        return closed

    @staticmethod
    def _select_atm_quote(quotes: tuple[OptionQuoteData, ...], index_name: str, option_type: str, underlying_price: float):
        candidates = [quote for quote in quotes if quote.index_name == index_name and quote.option_type == option_type]
        return min(candidates, key=lambda quote: abs(quote.strike - underlying_price), default=None)

    @staticmethod
    def _realized_pnl(session, session_date: str) -> float:
        value = session.execute(
            select(func.coalesce(func.sum(Trade.net_pnl), 0.0)).where(Trade.exit_time.like(f"{session_date}%"))
        ).scalar_one()
        return float(value or 0)

    def snapshot(self) -> dict:
        with self.session_factory() as session:
            open_positions = self.journal.open_positions(session)
            trades = self.journal.trades(session)
            total_pnl = session.execute(select(func.coalesce(func.sum(Trade.net_pnl), 0.0))).scalar_one()
            return {
                "status": self.system_status,
                "processed_ticks": self.processed_ticks,
                "last_timestamp": self.last_tick.timestamp if self.last_tick else None,
                "open_positions": len(open_positions),
                "closed_trades": len(trades),
                "realized_pnl": round(float(total_pnl or 0), 4),
            }
