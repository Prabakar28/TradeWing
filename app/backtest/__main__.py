"""Backtest the ORB strategy on downloaded history (see ``python -m app.history``).

    python -m app.backtest --from 2026-06-01 --to 2026-11-30
    python -m app.backtest --from 2026-06-01 --to 2026-11-30 --stop 0.2,0.3 --target 0.3,0.5   # parameter sweep

Each run writes report.md, summary.json, trades.csv, days.csv, signals.csv and backtest.db
to data/backtests/<time>-<name>/.
"""
from __future__ import annotations

import argparse
import itertools
from datetime import date
from pathlib import Path

from ..history.settings import ROOT_DIR, UNDERLYINGS, load_history_settings
from .costs import NO_COSTS, CostModel
from .metrics import comparison_table, render_report
from .runner import BacktestConfig, run_backtest

DEFAULT_OUT = ROOT_DIR / "data" / "backtests"


def _floats(value: str) -> list[float]:
    return [float(item) for item in value.split(",") if item.strip()]


def _ints(value: str) -> list[int]:
    return [int(item) for item in value.split(",") if item.strip()]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.backtest", description="Backtest ORB on stored history.")
    parser.add_argument("--from", dest="start", type=date.fromisoformat, required=True)
    parser.add_argument("--to", dest="end", type=date.fromisoformat, required=True)
    parser.add_argument("--index", default=",".join(UNDERLYINGS), help="NIFTY,SENSEX (default both)")
    parser.add_argument("--orb", type=_ints, default=[15], help="opening range minutes; comma list to sweep")
    parser.add_argument("--stop", type=_floats, default=[0.20], help="stop loss as a fraction of premium; comma list to sweep")
    parser.add_argument("--target", type=_floats, default=[0.30], help="target as a fraction of premium; comma list to sweep")
    parser.add_argument("--spread", type=float, default=0.005, help="modelled bid-ask spread as a fraction of price (default 0.005)")
    parser.add_argument("--strikes", type=int, default=3, help="strikes beyond the day's index range to replay (default 3)")
    parser.add_argument("--lots", type=int, default=1)
    parser.add_argument("--no-costs", action="store_true", help="ignore brokerage, STT and other charges")
    parser.add_argument("--label", default="")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    indices = tuple(name.strip().upper() for name in args.index.split(",") if name.strip())
    unknown = [name for name in indices if name not in UNDERLYINGS]
    if unknown:
        print(f"error: unknown index {unknown}")
        return 1
    history_root = load_history_settings().history_root
    costs = NO_COSTS if args.no_costs else CostModel()

    results = []
    for orb, stop, target in itertools.product(args.orb, args.stop, args.target):
        config = BacktestConfig(
            start=args.start, end=args.end, indices=indices, opening_range_minutes=orb, stop_loss_pct=stop,
            target_pct=target, spread_pct=args.spread, strikes_around=args.strikes, lots=args.lots, label=args.label,
        )
        result = run_backtest(config, history_root, args.out, costs)
        results.append(result)
        print(f"\n{render_report(result.summary, result.warnings)}")
        print(f"Saved to {result.out_dir}")

    if len(results) > 1:
        print("\nParameter sweep, best expectancy first:\n")
        print(comparison_table(results).to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
