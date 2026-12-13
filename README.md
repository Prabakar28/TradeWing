# TradeWing

Paper-trading dashboard for NIFTY and SENSEX index options.

## Phase 1

Phase 1 replays local market and option fixtures, detects Opening Range Breakouts, simulates ATM call/put entries, applies stop-loss and target exits, and records the full trade lifecycle in SQLite. Live broker execution is intentionally disabled.

The app can also consume live NIFTY/SENSEX quotes from Angel One SmartAPI while continuing to paper-trade through the mock broker. This is live market data only; no live order endpoint is called.

## Run locally

```bash
python3 -m pip install -r requirements.txt
uvicorn app.api:app --reload
```

Open <http://127.0.0.1:8000> and click **Start replay**. The default local configuration is `tradewing.local.json`; copy or edit it to change the provider, mode, credentials, strategy, or risk settings.

The fixture file `data/fixtures/replay.json` is a short smoke-test session (09:15–09:50) used by the automated tests. It isn't offered on the dashboard; set `"replay_source": "fixture"` in the config if you want to replay it.

### Replay data and speed

Every new replay plays a **generated full trading day** (09:15–15:30, an index price and option quotes every minute, option prices from Black-Scholes) at one of two levels:

| Level | What the day looks like |
|---|---|
| **Medium** (default) | steady trends, option spread about 0.4% |
| **Hard** | double the volatility; fake breakouts that poke through the opening range and close back inside; winners dip about halfway to the stop before reaching the target; losers first move the right way before reversing to the stop; option spread about 0.9% |

Each index gets one setup:

| Setup | What happens |
|---|---|
| breakout target | breaks out of the opening range and runs on to the target |
| false breakout stop | breaks out, then reverses and hits the stop loss |
| breakout square off | breaks out, then drifts sideways until the 15:15 square-off |
| no breakout | stays inside the opening range all day, so no trade |
| late breakout | breaks out after 14:30, too late for a new entry |

The run name lists the level, both setups and the seed; `app.scenarios.generate_day(seed, difficulty="hard")` rebuilds the same day. Pick the level with **Level** on the dashboard (it applies from the next run) or `"replay_source": "medium"` / `"hard"` in the config. The run picker lists the **last 5 replay runs** and every live day; older replay runs stay in the database but aren't listed.

**Speed** is a multiple of market time: `600` (default) plays a full day in about 40 seconds, `60` plays five market minutes in five seconds, `1` is real time and `0` doesn't wait at all. Change it on the dashboard while a replay runs, or set `"replay_speed"` in the config. The old `replay_delay_seconds` setting is no longer read.

### Runs

Every replay and every live market day is stored as its own **run**. Replaying the same day again creates a new run, so trades, P&L and the daily loss limit never mix between replays, and nothing has to be deleted. Pick a run from **Showing** on the dashboard; the read APIs (`/api/trades`, `/api/positions`, `/api/signals`, `/api/orders`, `/api/pnl`, `/api/status`) take `?run_id=`, and `/api/runs` lists them. `DELETE /api/runs/{id}` removes one run. Records created before runs existed are kept under a single "legacy" run.

### Live auto-start

With `"market_data_provider": "angel_one"`, TradeWing connects by itself on trading days and disconnects after the close. Weekends and the dates in `market_holidays` are skipped, a failed login is retried every 5 minutes, and pressing Stop keeps it stopped until the next day:

```json
"schedule": {
  "auto_start": true,
  "connect_time": "09:00",
  "disconnect_time": "15:35",
  "market_holidays": ["2026-12-25"]
}
```

The server process has to be running for this to happen, so keep `uvicorn` running (or run it as a service on a VPS).

### How market data flows

Every provider sends individual events to `TradingEngine.process_event`:

- `index`: one NIFTY/SENSEX price. The engine's `CandleBuilder` (`app/candles.py`) turns these into 5-minute candles anchored to 09:15.
- `option`: one option quote. It updates the quote book, and open positions are checked for stop, target and 15:15 square-off on every quote.
- `candle`: an already finished candle with its `closed_at` time, for replay files that hold candles instead of prices.

The strategy only sees a candle once it has closed, and entries fill at the quotes available at `closed_at`, so replay and live follow the same rules. Replay files use `{"version": 2, "events": [...]}` in time order; see the bundled fixture for the format. The preferred configuration method is the local JSON file. Environment variables remain supported as a backward-compatible fallback.

```bash
TRADEWING_DATABASE_URL=sqlite:///./tradewing.db
TRADEWING_STOP_LOSS_PCT=0.20
TRADEWING_TARGET_PCT=0.30
```

## Test

```bash
pytest -q
```

No broker credentials or real orders are required for replay mode.

## Angel One live market data, paper execution

Create an Angel One SmartAPI app and edit `tradewing.local.json`. Do not commit this file or share it:

```bash
uvicorn app.api:app --reload
```

Set these fields inside the file:

```json
{
  "market_data_provider": "angel_one",
  "trading_mode": "paper",
  "angel_one": {
    "api_key": "your SmartAPI app key",
    "client_code": "your client code",
    "pin": "your trading PIN",
    "totp_secret": "your TOTP secret"
  }
}
```

Use `tradewing.local.example.json` as a complete template. The file is ignored by Git, and the API never returns the credential values.

The dashboard will authenticate once at start, load Angel One's instrument master, select the nearest-expiry NIFTY and SENSEX index options around the live spot price, and subscribe to quotes. The existing ORB/risk engine then receives completed 5-minute candles and keeps simulated entries, exits, and journal records in SQLite. A session must be started again after it expires or after the app restarts.

To return to the deterministic fixture replay, edit `tradewing.local.json` and set:

```json
"market_data_provider": "replay"
```

## Historical data for backtesting (Upstox)

`python -m app.history` downloads 1-minute NIFTY/SENSEX candles and expired option candles from Upstox into Parquet files under `data/history/` (ignored by Git), and queries them with DuckDB.

1. Create an app at <https://account.upstox.com/developer/apps>. Set its redirect URL to `http://127.0.0.1:8000/upstox/callback`; the page doesn't need to load.
2. Add an `upstox` section to `tradewing.local.json` (see the example file): `api_key` and `api_secret`. Add `pin` and `totp_secret` too if you want headless TOTP login, which revokes other tokens for the app.
3. Run:

```bash
python3 -m pip install -r requirements.txt
python3 -m app.history login                  # browser login; token valid until 03:30 IST
python3 -m app.history index --from 2022-01-01
python3 -m app.history options --strikes 10
python3 -m app.history status
python3 -m app.history sql "SELECT index_name, count(*) FROM option_candles GROUP BY 1"
```

- **Index candles** are free on any Upstox plan. 1-minute data starts in January 2022, with one month per request.
- **Expired option candles** need an **Upstox Plus** plan. Upstox only lists about the last six months of expiries, so rerun `options` regularly (e.g. weekly) to keep building history.
- For each expiry, only the days it was the nearest expiry are downloaded, and only strikes within `--strikes` steps of the index's range over those days.
- Downloads resume: finished units are recorded in `data/history/manifest.jsonl` and skipped. The current month's index file is refreshed on every run.
- Requests stay under 90% of Upstox's limits (50/s, 500/min, 2,000 per 30 min). A full six months of options for both indices takes roughly an hour, mostly because of the 30-minute cap.

Layout: `index/<INDEX>/<YYYY-MM>.parquet`, `options/<INDEX>/<expiry>/<CE|PE>_<strike>.parquet`, `contracts/<INDEX>/<expiry>.parquet` (lot size, symbol, key). In Python, `HistoryDB("data/history")` gives the DuckDB views `index_candles`, `option_candles` and `contracts`, plus `index_day`, `options_day`, `nearest_expiry` and `coverage`.

## Backtesting

`python -m app.backtest` replays the downloaded history day by day through the same `TradingEngine` the dashboard uses, then prices each trade per lot, after charges.

```bash
python3 -m app.backtest --from 2026-06-01 --to 2026-11-30
python3 -m app.backtest --from 2026-06-01 --to 2026-11-30 --orb 15,30 --stop 0.2,0.3 --target 0.3,0.5   # sweep
```

- **How bars are replayed:** each 1-minute bar becomes four prices. Index bars go open → low → high → close for an up bar and open → high → low → close for a down bar. Option bars always visit the low before the high, so a bar that touches both the stop and the target counts as a stop.
- **Fills and costs:** candles have no bid/ask, so `--spread` (default 0.5% of price) is modelled around each price. Entries fill at the ask and exits at the bid. Brokerage, STT, exchange fees, SEBI fees, stamp duty and GST come from `app/backtest/costs.py`; check them against your broker. `--no-costs` turns them off.
- **Lot sizes:** P&L uses the lot size from each expiry's contract list, times `--lots`.
- **Output:** each run writes `report.md`, `summary.json`, `trades.csv`, `days.csv`, `signals.csv` and the engine's `backtest.db` to `data/backtests/<time>-<name>/`.
- **Metrics:** hit rate (net P&L above zero), average win and loss, expectancy, profit factor, max drawdown, losing streak. Breakdowns cover exit reason, index, direction, weekday, expiry day vs other days and entry hour, plus monthly P&L.
- **Missing data:** days without option data for an index are listed as warnings. Signals on those days are blocked, not traded.
- **Avoiding overfitting:** keep the last few months out of any sweep and confirm the chosen settings on them.
