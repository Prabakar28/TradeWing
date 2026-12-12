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

The fixture file `data/fixtures/replay.json` is a short smoke-test session (09:15–09:50) with one stop-loss exit and one target exit. It is not a backtest.

### Replay data and speed

By default every new replay plays a **randomly generated full trading day** (09:15–15:30, an index price and option quotes every minute, option prices from Black-Scholes). Each index gets one setup:

| Setup | What happens |
|---|---|
| breakout target | breaks out of the opening range and runs on to the target |
| false breakout stop | breaks out, then reverses and hits the stop loss |
| breakout square off | breaks out, then drifts sideways until the 15:15 square-off |
| no breakout | stays inside the opening range all day, so no trade |
| late breakout | breaks out after 14:30, too late for a new entry |

The run name lists both setups and the seed; `app.scenarios.generate_day(seed)` rebuilds the same day. Switch to the short fixed file with **Data → Smoke-test file** on the dashboard or `"replay_source": "fixture"` in the config.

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
