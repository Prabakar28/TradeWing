from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from typing import Callable

import pandas as pd
from sqlalchemy import select

from ..config import Settings
from ..db import build_database, initialize_database
from ..engine import TradingEngine
from ..history.query import HistoryDB
from ..models import Position, Signal, Trade
from .costs import EXCHANGE_BY_INDEX, CostModel
from .events import build_day, trading_days
from .metrics import render_report, summarize


@dataclass(frozen=True)
class BacktestConfig:
    start: date
    end: date
    indices: tuple[str, ...] = ("NIFTY", "SENSEX")
    opening_range_minutes: int = 15
    stop_loss_pct: float = 0.20
    target_pct: float = 0.30
    spread_pct: float = 0.005
    strikes_around: int = 3
    lots: int = 1
    label: str = ""

    def name(self) -> str:
        params = f"orb{self.opening_range_minutes}-sl{self.stop_loss_pct:g}-tg{self.target_pct:g}"
        return f"{self.label}-{params}" if self.label else params


@dataclass
class BacktestResult:
    config: BacktestConfig
    trades: pd.DataFrame
    days: pd.DataFrame
    signals: pd.DataFrame
    summary: dict
    out_dir: Path | None = None
    warnings: list[str] = field(default_factory=list)


def run_backtest(
    config: BacktestConfig,
    history_root: Path,
    out_root: Path | None = None,
    costs: CostModel | None = None,
    progress: Callable[[str], None] = print,
) -> BacktestResult:
    """Replay stored history day by day through the real TradingEngine, then price and measure the trades.

    The engine trades one unit per signal; lot size and charges are applied afterwards
    from the contract list, so P&L is per ``lots`` lots and net of costs.
    """
    costs = costs or CostModel()
    db = HistoryDB(history_root)
    out_dir = None
    if out_root is not None:
        out_dir = Path(out_root) / f"{datetime.now():%Y%m%d-%H%M%S}-{config.name()}"
        out_dir.mkdir(parents=True, exist_ok=True)
        database_url = f"sqlite:///{out_dir / 'backtest.db'}"
    else:
        database_url = "sqlite://"
    database, sessions = build_database(database_url)
    initialize_database(database)
    settings = replace(
        Settings(),
        database_url=database_url,
        market_data_provider="replay",
        opening_range_minutes=config.opening_range_minutes,
        candle_interval_minutes=5,
        stop_loss_pct=config.stop_loss_pct,
        target_pct=config.target_pct,
        max_daily_loss=1e12,  # the engine counts P&L per unit; daily limits are judged on the lot-based report
        max_position_quantity=1,  # quotes carry lot_size 1, so the engine trades one unit; lots are applied in _trade_row
        # History has one candle per traded minute, and an illiquid strike can skip minutes. The live
        # 15-second staleness guard would block those entries, so allow a quote up to two minutes old.
        max_quote_age_seconds=120,
    )
    engine = TradingEngine(settings, sessions)
    run_id = engine.start_run("backtest", f"Backtest {config.name()} {config.start}..{config.end}", None)

    warnings: list[str] = []
    day_rows: list[dict] = []
    days = trading_days(db, config.start, config.end, list(config.indices))
    if not days:
        warnings.append(f"no index candles stored between {config.start} and {config.end}")
    for number, day in enumerate(days, start=1):
        engine.reset()
        data = build_day(db, day, list(config.indices), config.strikes_around, config.spread_pct)
        for event in data.events:
            engine.process_event(event)
        forced = engine.emergency_square_off()  # only if option data ended before 15:15
        day_rows.append({
            "day": day,
            "indices": ",".join(data.index_names),
            "missing_options": ",".join(data.missing_options),
            "events": len(data.events),
            "forced_closes": forced,
        })
        if number % 20 == 0 or number == len(days):
            progress(f"{config.name()}: {number}/{len(days)} days")
    engine.finish_run("completed")

    lot_sizes = _lot_sizes(db)
    with sessions() as session:
        rows = session.execute(
            select(Trade, Position).join(Position, Trade.position_id == Position.id).where(Trade.run_id == run_id).order_by(Trade.id)
        ).all()
        signal_rows = session.execute(select(Signal).where(Signal.run_id == run_id).order_by(Signal.id)).scalars().all()

    trades = pd.DataFrame([_trade_row(trade, position, lot_sizes, config.lots, costs) for trade, position in rows])
    signals = pd.DataFrame([
        {"timestamp": s.timestamp, "day": s.timestamp[:10], "index_name": s.index_name, "direction": s.direction, "status": s.status, "reason": s.reason}
        for s in signal_rows
    ])
    day_frame = pd.DataFrame(day_rows)
    missing_lots = sorted({f"{t['index_name']} {t['expiry']}" for t in trades.to_dict("records") if not t["lot_size_known"]}) if not trades.empty else []
    if missing_lots:
        warnings.append("lot size unknown, P&L uses 1 unit for: " + ", ".join(missing_lots))
    missing_days = int((day_frame["missing_options"] != "").sum()) if not day_frame.empty else 0
    if missing_days:
        warnings.append(f"{missing_days} of {len(day_frame)} days had no option candles for at least one index; signals there were blocked")

    summary = summarize(trades, day_frame, signals)
    summary["config"] = {**asdict(config), "start": str(config.start), "end": str(config.end)}
    summary["costs"] = asdict(costs)
    result = BacktestResult(config, trades, day_frame, signals, summary, out_dir, warnings)
    if out_dir is not None:
        trades.to_csv(out_dir / "trades.csv", index=False)
        day_frame.to_csv(out_dir / "days.csv", index=False)
        signals.to_csv(out_dir / "signals.csv", index=False)
        (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
        (out_dir / "report.md").write_text(render_report(summary, warnings))
    return result


def _lot_sizes(db: HistoryDB) -> dict[tuple[str, str], int]:
    frame = db.sql("SELECT DISTINCT index_name, CAST(expiry AS DATE) AS expiry, lot_size FROM contracts")
    return {(row.index_name, pd.Timestamp(row.expiry).date().isoformat()): int(row.lot_size) for row in frame.itertuples() if row.lot_size}


def _trade_row(trade: Trade, position: Position, lot_sizes: dict, lots: int, costs: CostModel) -> dict:
    lot_size = lot_sizes.get((trade.index_name, position.expiry))
    quantity = lots * (lot_size or 1)
    gross = round((trade.exit_price - trade.entry_price) * quantity, 2)
    charges = costs.charges(trade.entry_price, trade.exit_price, quantity, EXCHANGE_BY_INDEX.get(trade.index_name, "NSE")) if lot_size else 0.0
    entry = datetime.fromisoformat(trade.entry_time)
    exit_ = datetime.fromisoformat(trade.exit_time)
    return {
        "day": entry.date().isoformat(),
        "index_name": trade.index_name,
        "direction": "UP" if position.option_type == "CE" else "DOWN",
        "option_type": position.option_type,
        "strike": position.strike,
        "expiry": position.expiry,
        "is_expiry_day": entry.date().isoformat() == position.expiry,
        "entry_time": trade.entry_time,
        "exit_time": trade.exit_time,
        "minutes_held": round((exit_ - entry).total_seconds() / 60, 1),
        "entry_price": trade.entry_price,
        "exit_price": trade.exit_price,
        "exit_reason": trade.exit_reason,
        "lot_size": lot_size or 1,
        "lot_size_known": lot_size is not None,
        "quantity": quantity,
        "gross_pnl": gross,
        "charges": charges,
        "net_pnl": round(gross - charges, 2),
        "return_pct": round((trade.exit_price / trade.entry_price - 1) * 100, 2) if trade.entry_price else 0.0,
    }
