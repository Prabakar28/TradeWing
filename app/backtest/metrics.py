from __future__ import annotations

import math

import pandas as pd

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _group_stats(trades: pd.DataFrame) -> dict:
    wins = trades[trades["net_pnl"] > 0]
    return {
        "trades": int(len(trades)),
        "hit_rate_pct": round(100 * len(wins) / len(trades), 1) if len(trades) else 0.0,
        "net_pnl": round(float(trades["net_pnl"].sum()), 2),
        "avg_net_pnl": round(float(trades["net_pnl"].mean()), 2) if len(trades) else 0.0,
    }


def _breakdown(trades: pd.DataFrame, column: str) -> dict:
    return {str(key): _group_stats(group) for key, group in trades.groupby(column, sort=True)}


def _longest_streak(values: list[bool]) -> int:
    longest = current = 0
    for value in values:
        current = current + 1 if value else 0
        longest = max(longest, current)
    return longest


def summarize(trades: pd.DataFrame, days: pd.DataFrame, signals: pd.DataFrame) -> dict:
    """Headline numbers plus breakdowns. Hit rate counts a trade as a win when its net P&L (after charges) is above zero."""
    total_days = int(len(days))
    summary: dict = {
        "days": total_days,
        "days_missing_options": int((days["missing_options"] != "").sum()) if total_days else 0,
        "signals": int(len(signals)),
        "signals_blocked": int((signals["status"] != "ACCEPTED").sum()) if len(signals) else 0,
        "trades": int(len(trades)),
    }
    if trades.empty:
        summary.update({"hit_rate_pct": 0.0, "net_pnl": 0.0, "note": "no trades"})
        return summary

    ordered = trades.sort_values("entry_time")
    wins = ordered[ordered["net_pnl"] > 0]["net_pnl"]
    losses = ordered[ordered["net_pnl"] <= 0]["net_pnl"]
    daily = ordered.groupby("day")["net_pnl"].sum()
    equity = daily.cumsum()
    drawdown = equity - equity.cummax().clip(lower=0)
    loss_total = float(-losses.sum())

    summary.update({
        "days_traded": int(ordered["day"].nunique()),
        "hit_rate_pct": round(100 * len(wins) / len(ordered), 1),
        "wins": int(len(wins)),
        "losses": int(len(losses)),
        "avg_win": round(float(wins.mean()), 2) if len(wins) else 0.0,
        "avg_loss": round(float(losses.mean()), 2) if len(losses) else 0.0,
        "win_loss_ratio": round(float(wins.mean() / -losses.mean()), 2) if len(wins) and len(losses) and losses.mean() < 0 else None,
        "expectancy_per_trade": round(float(ordered["net_pnl"].mean()), 2),
        "profit_factor": round(float(wins.sum()) / loss_total, 2) if loss_total > 0 else (math.inf if len(wins) else None),
        "gross_pnl": round(float(ordered["gross_pnl"].sum()), 2),
        "charges": round(float(ordered["charges"].sum()), 2),
        "net_pnl": round(float(ordered["net_pnl"].sum()), 2),
        "best_trade": round(float(ordered["net_pnl"].max()), 2),
        "worst_trade": round(float(ordered["net_pnl"].min()), 2),
        "max_drawdown": round(float(drawdown.min()), 2),
        "best_day": round(float(daily.max()), 2),
        "worst_day": round(float(daily.min()), 2),
        "losing_days_pct": round(100 * float((daily <= 0).mean()), 1),
        "longest_losing_streak": _longest_streak(list(ordered["net_pnl"] <= 0)),
        "avg_minutes_held": round(float(ordered["minutes_held"].mean()), 1),
    })
    with_labels = ordered.assign(
        weekday=pd.to_datetime(ordered["day"]).dt.dayofweek.map(lambda d: f"{d}-{WEEKDAYS[d]}"),
        expiry_day=ordered["is_expiry_day"].map({True: "expiry day", False: "other days"}),
        entry_hour=ordered["entry_time"].str[11:13] + ":00",
    )
    summary["by_exit_reason"] = _breakdown(with_labels, "exit_reason")
    summary["by_index"] = _breakdown(with_labels, "index_name")
    summary["by_direction"] = _breakdown(with_labels, "direction")
    summary["by_weekday"] = _breakdown(with_labels, "weekday")
    summary["by_expiry_day"] = _breakdown(with_labels, "expiry_day")
    summary["by_entry_hour"] = _breakdown(with_labels, "entry_hour")
    summary["monthly"] = {
        str(month): round(float(value), 2) for month, value in ordered.groupby(ordered["day"].str[:7])["net_pnl"].sum().items()
    }
    return summary


HEADLINE = [
    ("Trading days", "days"), ("Days with a trade", "days_traded"), ("Trades", "trades"),
    ("Hit rate %", "hit_rate_pct"), ("Average win", "avg_win"), ("Average loss", "avg_loss"),
    ("Win/loss size ratio", "win_loss_ratio"), ("Expectancy per trade", "expectancy_per_trade"),
    ("Profit factor", "profit_factor"), ("Gross P&L", "gross_pnl"), ("Charges", "charges"), ("Net P&L", "net_pnl"),
    ("Max drawdown", "max_drawdown"), ("Worst day", "worst_day"), ("Losing days %", "losing_days_pct"),
    ("Longest losing streak", "longest_losing_streak"), ("Average minutes held", "avg_minutes_held"),
    ("Signals", "signals"), ("Signals blocked", "signals_blocked"), ("Days missing option data", "days_missing_options"),
]


def render_report(summary: dict, warnings: list[str] | None = None) -> str:
    config = summary.get("config", {})
    lines = [
        f"# Backtest: {config.get('label') or 'ORB'} {config.get('start')} to {config.get('end')}",
        "",
        f"Indices {', '.join(config.get('indices', []))}; opening range {config.get('opening_range_minutes')} min; "
        f"stop {config.get('stop_loss_pct')}, target {config.get('target_pct')} of premium; "
        f"spread {config.get('spread_pct')}; {config.get('lots')} lot(s). P&L in rupees after charges.",
        "",
    ]
    for warning in warnings or []:
        lines.append(f"> ⚠️ {warning}")
    if warnings:
        lines.append("")
    lines += ["| Metric | Value |", "|---|---|"]
    lines += [f"| {label} | {summary[key]} |" for label, key in HEADLINE if key in summary]
    for title, key in (
        ("By exit reason", "by_exit_reason"), ("By index", "by_index"), ("By direction", "by_direction"),
        ("By weekday", "by_weekday"), ("Expiry day vs other days", "by_expiry_day"), ("By entry hour", "by_entry_hour"),
    ):
        if key not in summary:
            continue
        lines += ["", f"## {title}", "", "| Group | Trades | Hit rate % | Net P&L | Avg per trade |", "|---|---|---|---|---|"]
        lines += [
            f"| {group} | {stats['trades']} | {stats['hit_rate_pct']} | {stats['net_pnl']} | {stats['avg_net_pnl']} |"
            for group, stats in summary[key].items()
        ]
    if summary.get("monthly"):
        lines += ["", "## Monthly net P&L", "", "| Month | Net P&L |", "|---|---|"]
        lines += [f"| {month} | {value} |" for month, value in summary["monthly"].items()]
    return "\n".join(lines) + "\n"


def comparison_table(results: list) -> pd.DataFrame:
    """One row per configuration, best expectancy first, for parameter sweeps."""
    rows = []
    for result in results:
        s, c = result.summary, result.config
        rows.append({
            "orb_min": c.opening_range_minutes, "stop": c.stop_loss_pct, "target": c.target_pct,
            "trades": s.get("trades", 0), "hit_rate_%": s.get("hit_rate_pct", 0.0),
            "expectancy": s.get("expectancy_per_trade", 0.0), "profit_factor": s.get("profit_factor"),
            "net_pnl": s.get("net_pnl", 0.0), "max_drawdown": s.get("max_drawdown", 0.0),
        })
    return pd.DataFrame(rows).sort_values("expectancy", ascending=False).reset_index(drop=True)
