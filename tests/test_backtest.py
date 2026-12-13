from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from app.backtest.__main__ import main as backtest_main
from app.backtest.costs import NO_COSTS, CostModel
from app.backtest.events import bid_ask, build_day
from app.backtest.metrics import summarize
from app.backtest.runner import BacktestConfig, run_backtest
from app.history.query import HistoryDB
from app.history.store import HistoryStore
from app.interfaces import IndexQuote, OptionQuoteData

IST = "Asia/Kolkata"
EXPIRY = date(2026, 3, 10)
UP_DAY, DOWN_DAY = date(2026, 3, 9), date(2026, 3, 10)
LOT = 65


def minutes(day: date) -> list[pd.Timestamp]:
    start = pd.Timestamp(datetime(day.year, day.month, day.day, 9, 15), tz=IST)
    return [start + timedelta(minutes=n) for n in range(375)]  # 09:15 .. 15:29


def bars(stamps, prices) -> pd.DataFrame:
    return pd.DataFrame({
        "ts": stamps, "open": prices, "high": [p + 1 for p in prices], "low": [p - 1 for p in prices],
        "close": prices, "volume": 0, "oi": 0,
    })


def index_prices(day: date) -> list[float]:
    """Opening range 21,990-22,010 until 09:30, then a breakout candle and a flat day beyond it."""
    move = 40 if day == UP_DAY else -40
    prices = []
    for stamp in minutes(day):
        clock = stamp.hour * 60 + stamp.minute
        prices.append(22000.0 + (5 if clock % 2 else -5) if clock < 9 * 60 + 30 else 22000.0 + move)
    return prices


def option_prices(day: date, kind: str) -> list[float]:
    """The contract in the breakout direction sits at 100, then jumps (CE, up day) or drops (PE, down day) at 09:40."""
    prices = []
    for stamp in minutes(day):
        after = stamp.hour * 60 + stamp.minute >= 9 * 60 + 40
        if day == UP_DAY and kind == "CE" and after:
            prices.append(140.0)
        elif day == DOWN_DAY and kind == "PE" and after:
            prices.append(70.0)
        else:
            prices.append(100.0)
    return prices


@pytest.fixture
def history(tmp_path):
    store = HistoryStore(tmp_path)
    store.write_index_month("NIFTY", date(2026, 3, 1), pd.concat([bars(minutes(d), index_prices(d)) for d in (UP_DAY, DOWN_DAY)]))
    contracts = [
        {"strike_price": float(strike), "instrument_type": kind, "lot_size": LOT,
         "trading_symbol": f"NIFTY {strike} {kind}", "instrument_key": f"NSE_FO|{strike}{kind}|10-03-2026"}
        for strike in range(21800, 22250, 50) for kind in ("CE", "PE")
    ]
    store.write_contracts("NIFTY", EXPIRY, contracts)
    for contract in contracts:
        frame = pd.concat([bars(minutes(d), option_prices(d, contract["instrument_type"])) for d in (UP_DAY, DOWN_DAY)])
        store.write_option("NIFTY", EXPIRY, contract, frame)
    return tmp_path


def test_day_events_are_ordered_and_pessimistic(history):
    day = build_day(HistoryDB(history), UP_DAY, ["NIFTY"], strikes_around=1)
    stamps = [event.timestamp for event in day.events]
    assert stamps == sorted(stamps, key=pd.Timestamp)
    assert day.expiries == {"NIFTY": EXPIRY} and day.missing_options == []

    first_option = [e for e in day.events if isinstance(e, OptionQuoteData) and e.strike == 22000 and e.option_type == "CE"][:4]
    assert [e.last_price for e in first_option] == [100, 99, 101, 100]  # open, low, high, close: low first
    assert isinstance(day.events[0], OptionQuoteData)  # options before the index at a shared moment
    assert any(isinstance(e, IndexQuote) for e in day.events)


def test_bid_ask_spread_is_at_least_a_tick():
    assert bid_ask(100, 0.005) == (99.75, 100.25)
    bid, ask = bid_ask(1.0, 0.005)
    assert ask - bid == pytest.approx(0.05)


def test_backtest_trades_breakouts_through_the_engine(history):
    config = BacktestConfig(start=UP_DAY, end=DOWN_DAY, indices=("NIFTY",), strikes_around=2)
    result = run_backtest(config, history, costs=NO_COSTS, progress=lambda _: None)

    trades = result.trades.set_index("day")
    assert len(trades) == 2 and result.warnings == []
    up, down = trades.loc[UP_DAY.isoformat()], trades.loc[DOWN_DAY.isoformat()]

    # Entry at the 09:35 close of the 09:30 breakout candle, at the ask of the ATM strike.
    assert up["entry_time"] == "2026-03-09T09:35:00+05:30"
    assert (up["option_type"], up["strike"], up["entry_price"]) == ("CE", 22050, 100.25)
    assert up["exit_reason"] == "TARGET" and up["exit_time"] == "2026-03-09T09:40:00+05:30"
    assert up["gross_pnl"] == pytest.approx((bid_ask(140, 0.005)[0] - 100.25) * LOT, abs=0.01)

    assert (down["option_type"], down["strike"]) == ("PE", 21950)
    assert down["exit_reason"] == "STOP_LOSS" and bool(down["is_expiry_day"]) is True
    assert down["quantity"] == LOT

    summary = result.summary
    assert summary["trades"] == 2 and summary["hit_rate_pct"] == 50.0
    assert set(summary["by_exit_reason"]) == {"TARGET", "STOP_LOSS"}


def test_costs_reduce_net_pnl(history):
    config = BacktestConfig(start=UP_DAY, end=UP_DAY, indices=("NIFTY",))
    result = run_backtest(config, history, costs=CostModel(), progress=lambda _: None)
    trade = result.trades.iloc[0]
    assert 40 < trade["charges"] < 100  # ₹40 brokerage plus small statutory charges
    assert trade["net_pnl"] == pytest.approx(trade["gross_pnl"] - trade["charges"])


def test_days_without_option_data_are_flagged(history, tmp_path_factory):
    db_root = history
    for path in (db_root / "options").rglob("*.parquet"):
        path.unlink()
    result = run_backtest(BacktestConfig(start=UP_DAY, end=UP_DAY, indices=("NIFTY",)), db_root, progress=lambda _: None)
    assert result.trades.empty
    assert result.summary["signals_blocked"] == 1
    assert any("no option candles" in warning for warning in result.warnings)


def test_summary_metrics_on_known_trades():
    trades = pd.DataFrame({
        "day": ["2026-01-05", "2026-01-05", "2026-01-06", "2026-01-07"],
        "entry_time": ["2026-01-05T09:35", "2026-01-05T10:05", "2026-01-06T09:35", "2026-01-07T11:00"],
        "index_name": ["NIFTY", "SENSEX", "NIFTY", "NIFTY"],
        "direction": ["UP", "DOWN", "UP", "DOWN"],
        "exit_reason": ["TARGET", "STOP_LOSS", "STOP_LOSS", "TARGET"],
        "is_expiry_day": [False, False, True, False],
        "gross_pnl": [300.0, -200.0, -200.0, 300.0],
        "charges": [0.0, 0.0, 0.0, 0.0],
        "net_pnl": [300.0, -200.0, -200.0, 300.0],
        "minutes_held": [10, 20, 30, 40],
    })
    days = pd.DataFrame({"day": ["2026-01-05", "2026-01-06", "2026-01-07"], "missing_options": ["", "", ""]})
    summary = summarize(trades, days, pd.DataFrame({"status": ["ACCEPTED"] * 4}))
    assert summary["hit_rate_pct"] == 50.0
    assert summary["profit_factor"] == 1.5
    assert summary["expectancy_per_trade"] == 50.0
    assert summary["max_drawdown"] == -200.0  # equity +100, -100, +200: a 200 fall from the peak
    assert summary["longest_losing_streak"] == 2
    assert summary["by_index"]["SENSEX"]["hit_rate_pct"] == 0.0


def test_command_line_sweep_writes_reports(history, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TRADEWING_HISTORY_ROOT", str(history))
    out = tmp_path / "out"
    code = backtest_main(["--from", "2026-03-09", "--to", "2026-03-10", "--index", "NIFTY", "--target", "0.3,0.5", "--out", str(out)])
    assert code == 0
    runs = sorted(out.iterdir())
    assert len(runs) == 2
    assert all((run / name).exists() for run in runs for name in ("report.md", "summary.json", "trades.csv", "backtest.db"))
    assert "Parameter sweep" in capsys.readouterr().out


def test_entry_survives_a_strike_that_skipped_a_minute(history):
    """Illiquid strikes have no candle for minutes without trades; a 75-second-old quote must still allow entry."""
    path = HistoryStore(history).option_path("NIFTY", EXPIRY, "CE", 22050)
    frame = pd.read_parquet(path)
    frame = frame[~frame["ts"].isin([pd.Timestamp("2026-03-09 09:34", tz=IST), pd.Timestamp("2026-03-09 09:35", tz=IST)])]
    frame.to_parquet(path, index=False)

    result = run_backtest(BacktestConfig(start=UP_DAY, end=UP_DAY, indices=("NIFTY",)), history, costs=NO_COSTS, progress=lambda _: None)

    assert len(result.trades) == 1
    assert result.trades.iloc[0]["strike"] == 22050
