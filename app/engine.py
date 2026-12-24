from __future__ import annotations

import threading
import uuid
from dataclasses import replace
from datetime import time

from sqlalchemy import func, select

from .broker import MockBrokerAdapter
from .candles import CandleBuilder
from .config import Settings
from .interfaces import CandleClosed, FeedStatus, IndexQuote, MarketEvent, OptionQuoteData, OrderRequest, SignalDecision
from .journal import SqlTradeJournal
from .models import Fill, Order, Position, StrategyDayState, Trade
from .risk import DefaultRiskManager
from .strategy import ORBStrategy, parse_timestamp


SQUARE_OFF_TIME = time(15, 15)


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
        self.candles = CandleBuilder(settings.candle_interval_minutes)
        self.quote_book: dict[str, OptionQuoteData] = {}
        self.last_event_time: str | None = None
        self.processed_events = 0
        self.system_status = "idle"
        # Live events arrive on the WebSocket thread while API calls (square-off,
        # snapshot) run on the event loop; one lock keeps engine state consistent.
        self._lock = threading.RLock()
        self.run_id: int | None = None
        self._open_symbols: set[str] = set()
        # Set by FeedStatus heartbeats from a live feed; replay never sends them.
        self.feed_healthy = True
        self.feed_reason = ""
        # (index, day, kind) of entry skips already recorded, so retries stay quiet.
        self._recorded_skips: set[tuple[str, str, str]] = set()
        # Candles closed in this run since it (re)started, for the dashboard chart.
        self.session_candles: dict[str, list] = {}

    def reset(self) -> None:
        """Clear in-memory market state. Stored records are never touched."""
        with self._lock:
            self.strategy.reset()
            self.candles.reset()
            self.quote_book.clear()
            self.last_event_time = None
            self.processed_events = 0
            self.system_status = "idle"
            self.feed_healthy = True
            self.feed_reason = ""
            self._recorded_skips.clear()
            self.session_candles = {}
            self._open_symbols = self._load_open_symbols()
            self._load_day_state()

    def start_run(self, kind: str, label: str, market_date: str | None = None, resume_run_id: int | None = None) -> int:
        """Begin a new run (or continue ``resume_run_id``) with fresh strategy and candle state.

        Each replay gets its own run, so replaying the same day again never mixes its
        trades, P&L or daily loss limit with an earlier replay.
        """
        with self._lock:
            with self.session_factory() as session:
                if self.run_id is not None and self.run_id != resume_run_id:
                    self.journal.finish_run(session, self.run_id, "stopped")
                if resume_run_id is not None:
                    run_id = resume_run_id
                else:
                    run_id = self.journal.create_run(session, kind, label, market_date).id
                session.commit()
            self.run_id = run_id
            self.reset()
            return run_id

    def finish_run(self, status: str = "completed") -> None:
        with self._lock:
            if self.run_id is None:
                return
            with self.session_factory() as session:
                self.journal.finish_run(session, self.run_id, status)
                session.commit()
            self.system_status = status

    def process_event(self, event: MarketEvent) -> None:
        """Single entry point for market data.

        Option prices update the quote book first, so a candle that closes on the same
        event enters at current prices. Exits are checked on every option price, not
        only when a candle closes.
        """
        with self._lock:
            if self.run_id is None:
                kind = "live" if self.settings.market_data_provider == "angel_one" else "replay"
                self.start_run(kind, f"{kind.title()} run")
            if isinstance(event, FeedStatus):
                self._on_feed_status(event)
                return
            self.processed_events += 1
            self.system_status = "running"
            if isinstance(event, CandleClosed):
                moment = event.closed_at
                closed = [*self.candles.advance(parse_timestamp(moment)), event]
            elif isinstance(event, IndexQuote):
                moment = event.timestamp
                closed = self.candles.add(event)
            else:
                moment = event.timestamp
                self.quote_book[event.symbol] = event
                closed = self.candles.advance(parse_timestamp(moment))
            self.last_event_time = moment

            for candle_closed in closed:
                self._on_candle_closed(candle_closed, moment)

            if not self._open_symbols:
                return
            if parse_timestamp(moment).time().replace(tzinfo=None) >= SQUARE_OFF_TIME:
                self._check_exits(moment)
            elif isinstance(event, OptionQuoteData) and event.symbol in self._open_symbols:
                self._check_exits(moment, symbol=event.symbol)

    def _on_feed_status(self, status: FeedStatus) -> None:
        """Track feed health and run the timed square-off, even when no prices arrive."""
        if status.healthy != self.feed_healthy:
            with self.session_factory() as session:
                event_type = "FEED_UP" if status.healthy else "FEED_DOWN"
                message = "prices flowing again; entries allowed" if status.healthy else f"feed unhealthy ({status.reason}); new entries paused"
                self.journal.event(session, event_type, message, {"reason": status.reason}, not status.healthy, run_id=self.run_id)
                session.commit()
        self.feed_healthy = status.healthy
        self.feed_reason = status.reason
        if self._open_symbols and parse_timestamp(status.timestamp).time().replace(tzinfo=None) >= SQUARE_OFF_TIME:
            self._check_exits(status.timestamp)

    def seed_opening_range(self, index_name: str, session_date: str, high: float, low: float, breakout_missed: bool) -> None:
        """Take the opening range from recorded candles when a live run starts after 09:15.

        A breakout that happened before this run started is not chased: the index is marked
        as done for the day. State this run already saved (a reconnect) is kept.
        """
        with self._lock:
            known = {(row["index_name"], row["session_date"]): row for row in self.strategy.export_state()}
            row = known.get((index_name, session_date))
            if row and row["range_high"] is not None:
                high, low = max(high, row["range_high"]), min(low, row["range_low"])
            self.strategy.load_state([{
                "index_name": index_name, "session_date": session_date, "range_high": high, "range_low": low,
                "traded": bool(breakout_missed and row is None),
            }])
            with self.session_factory() as session:
                self._save_day_state(session)
                if breakout_missed and row is None:
                    self.journal.event(
                        session, "BREAKOUT_MISSED", f"{index_name} broke its opening range before this run started; not chasing it today",
                        {"index_name": index_name}, run_id=self.run_id,
                    )
                session.commit()

    def day_state(self) -> dict[str, dict]:
        """Latest opening range and traded flag per index."""
        with self._lock:
            return {row["index_name"]: row for row in self.strategy.export_state()}

    def _on_candle_closed(self, closed: CandleClosed, now: str) -> None:
        self.session_candles.setdefault(closed.candle.index_name, []).append(closed.candle)
        with self.session_factory() as session:
            self.journal.record_candle(session, closed.candle)
            in_opening_range = self._in_opening_range(closed.candle.timestamp)
            decision = self.strategy.on_candle(closed.candle)
            if in_opening_range:
                self._save_day_state(session)
            if decision:
                # The strategy saw the candle that started at candle.timestamp, but the
                # earliest moment anything can be done about it is when it closed.
                self._handle_signal(session, replace(decision, timestamp=closed.closed_at), closed.candle.close, now)
            session.commit()

    def _in_opening_range(self, candle_start: str) -> bool:
        moment = parse_timestamp(candle_start).time()
        minutes = moment.hour * 60 + moment.minute
        return 9 * 60 + 15 <= minutes < 9 * 60 + 15 + self.settings.opening_range_minutes

    def _check_exits(self, moment: str, symbol: str | None = None) -> None:
        current_time = parse_timestamp(moment).time().replace(tzinfo=None)
        with self.session_factory() as session:
            for position in list(self.journal.open_positions(session, self.run_id)):
                if symbol is not None and position.option_symbol != symbol:
                    continue
                quote = self.quote_book.get(position.option_symbol)
                if quote is None:
                    continue
                reason = None
                if current_time >= SQUARE_OFF_TIME:
                    reason = "SQUARE_OFF"
                elif parse_timestamp(quote.timestamp) <= parse_timestamp(position.entry_time):
                    # Never stop out or take profit on the price snapshot the position was opened at.
                    continue
                elif quote.bid <= position.stop_price:
                    reason = "STOP_LOSS"
                elif quote.bid >= position.target_price:
                    reason = "TARGET"
                if reason:
                    self._close_position(session, position, quote, moment, reason)
            session.commit()

    def _handle_signal(self, session, decision: SignalDecision, underlying_price: float, now: str | None = None) -> None:
        realized_pnl = self._realized_pnl(session, decision.timestamp[:10], self.run_id)
        open_positions = [
            {"index_name": position.index_name, "status": position.status}
            for position in self.journal.open_positions(session, self.run_id)
        ]
        allowed, reason = self.risk.validate_entry(decision.index_name, open_positions, realized_pnl)
        option_type = "CE" if decision.direction == "UP" else "PE"
        quote = None
        skip = None
        if allowed:
            quote = self._select_atm_quote(tuple(self.quote_book.values()), decision.index_name, option_type, underlying_price)
            skip = self._entry_problem(decision, quote, underlying_price, now or decision.timestamp)
            if skip:
                key = (decision.index_name, self._session_date(decision), skip[0])
                if key in self._recorded_skips:
                    return  # same problem as last candle; already recorded, retry quietly
                self._recorded_skips.add(key)
        signal = self.journal.record_signal(session, decision, "ACCEPTED" if allowed and not skip else "BLOCKED", run_id=self.run_id)
        if not allowed:
            self.journal.event(session, "RISK_BLOCK", reason, {"signal_id": signal.id, "index_name": decision.index_name}, run_id=self.run_id)
            if not self.risk.check_daily_limits(realized_pnl)[0]:
                # Out of risk for the day: no point retrying this index on later candles.
                self._mark_traded(session, decision)
            return

        if skip:
            # Not marked as traded: the next candle that still closes beyond the range retries.
            self.journal.event(
                session, "SIGNAL_BLOCKED", skip[1], {"index_name": decision.index_name, "kind": skip[0]}, run_id=self.run_id
            )
            return

        entry_request = OrderRequest(
            client_order_id=new_id("ENTRY"),
            timestamp=decision.timestamp,
            index_name=decision.index_name,
            option_symbol=quote.symbol,
            side="BUY",
            # max_position_quantity counts lots; the exchange quantity is lots x lot size.
            quantity=self.settings.max_position_quantity * max(1, quote.lot_size),
            requested_price=quote.ask,
            role="ENTRY",
            reason=decision.reason,
        )
        result = self.broker.place_order(entry_request, quote)
        order = Order(
            run_id=self.run_id,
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
            self.journal.event(session, "ORDER_REJECTED", result.message, {"order_id": entry_request.client_order_id}, True, run_id=self.run_id)
            return

        session.add(Fill(order_id=order.id, timestamp=decision.timestamp, quantity=entry_request.quantity, price=result.filled_price))
        position = Position(
            run_id=self.run_id,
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
        self._open_symbols.add(position.option_symbol)
        self._mark_traded(session, decision)
        for role, price in (("STOP", position.stop_price), ("TARGET", position.target_price)):
            session.add(
                Order(
                    run_id=self.run_id,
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
            run_id=self.run_id,
        )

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
                run_id=self.run_id,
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
        self._open_symbols.discard(position.option_symbol)
        position.exit_time = timestamp
        position.exit_price = exit_price
        position.exit_reason = reason
        position.realized_pnl = round((exit_price - position.entry_price) * position.quantity, 4)
        session.add(
            Trade(
                run_id=self.run_id,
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
        self.journal.event(session, "POSITION_CLOSED", f"closed position {position.id}: {reason}", {"pnl": position.realized_pnl}, run_id=self.run_id)

    def emergency_square_off(self) -> int:
        with self._lock:
            if self.last_event_time is None:
                return 0
            closed = 0
            with self.session_factory() as session:
                for position in list(self.journal.open_positions(session, self.run_id)):
                    quote = self.quote_book.get(position.option_symbol)
                    if quote:
                        self._close_position(session, position, quote, self.last_event_time, "EMERGENCY")
                        closed += 1
                session.commit()
            return closed

    def _entry_problem(
        self, decision: SignalDecision, quote: OptionQuoteData | None, underlying: float, now: str
    ) -> tuple[str, str] | None:
        """(kind, message) explaining why an entry must be skipped right now, or None if it may go ahead."""
        if not self.feed_healthy:
            return "feed_down", f"feed unhealthy ({self.feed_reason or 'no reason given'})"
        max_age = self.settings.max_quote_age_seconds
        late = (parse_timestamp(now) - parse_timestamp(decision.timestamp)).total_seconds()
        if late > max_age:
            return "late_candle", f"breakout candle closed {late:.0f}s ago (prices were delayed); not chasing it"
        if quote is None:
            return "no_quote", "no matching option quote"
        age = (parse_timestamp(now) - parse_timestamp(quote.timestamp)).total_seconds()
        if age > max_age:
            return "stale_quote", f"option quote for {quote.symbol} is {age:.0f}s old (limit {max_age:.0f}s)"
        step = self._strike_step(decision.index_name)
        if step > 0 and abs(quote.strike - underlying) > step * 1.01:
            distance = abs(quote.strike - underlying)
            return "far_strike", f"nearest {quote.option_type} strike {quote.strike:g} is {distance:.0f} from spot {underlying:.2f}; strikes have not caught up"
        if quote.ask <= 0 or quote.bid <= 0:
            return "no_market", f"no two-sided market for {quote.symbol}"
        return None

    def _strike_step(self, index_name: str) -> float:
        strikes = sorted({quote.strike for quote in self.quote_book.values() if quote.index_name == index_name})
        gaps = [b - a for a, b in zip(strikes, strikes[1:]) if b > a]
        return min(gaps) if gaps else 0.0

    def _mark_traded(self, session, decision: SignalDecision) -> None:
        self.strategy.mark_traded(decision.index_name, self._session_date(decision))
        self._save_day_state(session)

    @staticmethod
    def _session_date(decision: SignalDecision) -> str:
        return parse_timestamp(decision.timestamp).date().isoformat()

    def _save_day_state(self, session) -> None:
        if self.run_id is None:
            return
        for row in self.strategy.export_state():
            stored = session.execute(
                select(StrategyDayState).where(
                    StrategyDayState.run_id == self.run_id,
                    StrategyDayState.index_name == row["index_name"],
                    StrategyDayState.session_date == row["session_date"],
                )
            ).scalar_one_or_none()
            if stored is None:
                stored = StrategyDayState(run_id=self.run_id, index_name=row["index_name"], session_date=row["session_date"])
                session.add(stored)
            stored.range_high = row["range_high"]
            stored.range_low = row["range_low"]
            stored.traded = row["traded"]

    def _load_day_state(self) -> None:
        if self.run_id is None:
            return
        with self.session_factory() as session:
            rows = session.execute(select(StrategyDayState).where(StrategyDayState.run_id == self.run_id)).scalars().all()
            self.strategy.load_state([
                {
                    "index_name": row.index_name,
                    "session_date": row.session_date,
                    "range_high": row.range_high,
                    "range_low": row.range_low,
                    "traded": row.traded,
                }
                for row in rows
            ])

    def _load_open_symbols(self) -> set[str]:
        if self.run_id is None:
            return set()
        with self.session_factory() as session:
            return {position.option_symbol for position in self.journal.open_positions(session, self.run_id)}

    @staticmethod
    def _select_atm_quote(quotes: tuple[OptionQuoteData, ...], index_name: str, option_type: str, underlying_price: float):
        candidates = [quote for quote in quotes if quote.index_name == index_name and quote.option_type == option_type]
        return min(candidates, key=lambda quote: abs(quote.strike - underlying_price), default=None)

    @staticmethod
    def _realized_pnl(session, session_date: str, run_id: int | None) -> float:
        value = session.execute(
            select(func.coalesce(func.sum(Trade.net_pnl), 0.0)).where(
                Trade.exit_time.like(f"{session_date}%"), Trade.run_id == run_id
            )
        ).scalar_one()
        return float(value or 0)

    def snapshot(self, run_id: int | None = None) -> dict:
        """Summary of one run: the one asked for, else the current run, else the latest."""
        with self.session_factory() as session:
            if run_id is None:
                run_id = self.run_id
            if run_id is None:
                latest = self.journal.latest_run(session)
                run_id = latest.id if latest else None
            open_positions = self.journal.open_positions(session, run_id) if run_id is not None else []
            trades = self.journal.trades(session, limit=100000, run_id=run_id) if run_id is not None else []
            is_current = run_id == self.run_id
            return {
                "status": self.system_status,
                "run_id": run_id,
                "current_run_id": self.run_id,
                "processed_ticks": self.processed_events if is_current else None,
                "last_timestamp": self.last_event_time if is_current else None,
                "open_positions": len(open_positions),
                "closed_trades": len(trades),
                "realized_pnl": round(sum(trade.net_pnl for trade in trades), 4),
            }
