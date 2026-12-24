# TradeWing: how the app works today

TradeWing trades an **opening range breakout (ORB)** on **NIFTY and SENSEX index options**. It can:

- run the strategy on simulated or live prices;
- **paper trade**, meaning every order is simulated and no real money moves;
- download past market data and backtest the strategy on it.

**No real orders can be placed yet.** The live order layer is Phase 2 of [LIVE_TRADING_ROADMAP.md](LIVE_TRADING_ROADMAP.md).

*Last updated 13 Dec 2026, at commit `92278d9` (main and `feature/event-flow-runs-random-days`). 91 tests pass.*

---

## 1. The three ways to use it

| Mode | What feeds it | Orders | How to start |
|---|---|---|---|
| **Simulation** (default) | One stored market day from the last 6 months; option prices are estimated unless that day's option candles are stored | Simulated (paper) | `uvicorn app.api:app`, open the dashboard, pick a day and press **Start** |
| **Real** | Live prices from Upstox (daily login), or from Angel One with `"market_data_provider": "angel_one"` | Simulated (paper) | Choose **Real** on the dashboard and press **Start** in market hours |
| **Backtest** | Past 1-minute candles downloaded from Upstox | Simulated, with charges | `python -m app.history ...`, then `python -m app.backtest ...` |

All three run the same engine, strategy and risk code, so a result in one means the same thing in the others.

---

## 2. Overall flow

```
 Price source                      Engine (app/engine.py)                         Storage / UI
 ─────────────                     ─────────────────────                         ────────────
 Replay day  ─┐                    ┌─ IndexQuote ──► CandleBuilder (5-min, from 09:15)
 Angel One   ─┼─► MarketEvent ───► │                    │ candle closed
 Backtest    ─┘   (one stream)     │                    ▼
                                   │               ORBStrategy ──► signal ──► entry checks ──► risk ──► broker
                                   │                                                                       │
                                   ├─ OptionQuote ──► quote book ──► exit checks (stop / target / 15:15)    │
                                   │                                                                       ▼
                                   └─ FeedStatus ──► feed health, timed square-off               SQLite (journal)
                                                                                                         │
                                                                                         FastAPI ──► dashboard
```

### Step by step through one day
1. **Start.**
   - Simulation: pressing Start plays the chosen day from 09:15 as a new **run**.
   - Live: the market scheduler connects at 09:00 IST on trading days and continues the day's live run.
2. **Prices arrive as events.** Each event is one of:
   - `IndexQuote`: an index price;
   - `OptionQuoteData`: an option's bid, ask, last price and lot size;
   - `CandleClosed`: a 5-minute candle has finished;
   - `FeedStatus`: a live-feed heartbeat every few seconds.
3. **Candles.**
   - The `CandleBuilder` turns index prices into 5-minute candles starting at 09:15. A candle only counts once it has closed.
   - Nothing acts on a candle until its close time, so the strategy never sees prices from later in the candle (no look-ahead).
4. **Opening range.** The 09:15–09:30 candles set each index's range high and low. The range is saved to the database, so a restart mid-day carries on.
5. **Signal.** A candle that starts between 09:30 and 14:30 and closes above the range gives an UP signal, which buys a CE (call). One that closes below the range gives a DOWN signal, which buys a PE (put).
6. **Entry checks.** Before buying, the engine skips the entry if any of these is true:
   - the feed is down;
   - the breakout candle arrived late;
   - the option quote is older than 15 s;
   - the nearest strike is more than one strike from spot;
   - there is no two-sided market (no bid or no ask);
   - the daily loss limit is reached;
   - this index already has an open position.

   A skipped signal does **not** use up the day: the next candle that is still beyond the range tries again.
7. **Entry.**
   - Buys the at-the-money option at the ask. Quantity = lots × lot size.
   - Records the order, fill and position.
   - Marks the index as "traded today". That flag is saved to the database, so there's one trade per index per day.
8. **Exits.** Every new option price is checked against the open position:
   - **stop loss**, default −20% of the entry premium, exits at the bid;
   - **target**, default +30%;
   - **square-off at 15:15**, which a timer also runs (the heartbeat clock in live mode), even if no price arrives.
9. **End of run.**
   - Replay: the run is marked completed.
   - Live: the scheduler disconnects at 15:35.

   Runs are never deleted automatically. The dashboard shows the current one; the API can read the others.

---

## 3. Features available now

### Dashboard (`/`, `app/templates/dashboard.html`)
- **Controls:**
  - Start, Pause, Resume and Stop;
  - **Simulation / Real** switch, with a day picker for Simulation;
  - **Square off all**: closes every open paper position now.
- **Charts:** NIFTY and SENSEX candles as they form, with the opening range, signals and exits.
- **Schedule line:** in live mode, shows when the feed next connects or disconnects.
- **Tables:**
  - open positions;
  - closed trades with P&L;
  - orders and fills;
  - signals, including skipped ones with the reason.

### Made-up replay days (`app/scenarios.py`)
- Each day is generated from a random seed, using one of five setups:
  - breakout to target;
  - false breakout to stop;
  - breakout then drift to the 15:15 square-off;
  - no breakout;
  - breakout after 14:30, too late for an entry.
- Option prices are calculated from the index with Black-Scholes, with a realistic bid-ask spread.
- The seed is shown in the run label, so any day can be reproduced.

### Live market data (`app/angel_one.py`)
- **Login:** Angel One login with PIN and TOTP. Contracts are looked up in Angel One's instrument list.
- **Contracts:** exact NIFTY and SENSEX name match. On expiry day it trades the next expiry by default (`expiry_day_rule`).
- **Prices:** SnapQuote mode, so bid and ask are real. 10 strikes are subscribed on each side of at-the-money and follow the index as it moves.
- **Connection:** reconnects with back-off and logs in again periodically. A heartbeat marks the feed down after 20 s of silence during market hours, and new entries pause until prices flow again.
- **Market scheduler** (`app/scheduler.py`): runs on IST, Monday to Friday, and skips configured holidays. Connects at 09:00 and disconnects at 15:35. Retries every 5 minutes on failure. A manual Stop keeps it off for the rest of that day.

### Paper broker and risk (`app/broker.py`, `app/risk.py`)
- **Simulated fills:** buys fill at the ask, sells at the bid.
- **Daily loss limit:** default ₹1,000.
- **One open position per index.**
- **Live orders are switched off:** the live broker class refuses every order.

### Historical data (`app/history/`, needs an Upstox account)
- `python -m app.history login`: gets the day's Upstox access token, in the browser or with `--totp`.
- `python -m app.history index --from 2024-01-01`: 1-minute NIFTY and SENSEX candles, available back to Jan 2022.
- `python -m app.history options`: 1-minute candles of expired option contracts near the money. This needs the Upstox Plus plan and goes back about 6 months.
- `python -m app.history status` and `python -m app.history sql "SELECT ..."`: see what's stored, or query it.
- Data is stored as Parquet files and queried with DuckDB.

### Backtester (`app/backtest/`)
- `python -m app.backtest --from 2026-06-01 --to 2026-11-30` replays the stored history through the real engine.
- **Indian charges** are applied: brokerage, STT, exchange charges, SEBI fee, stamp duty and GST. Turn them off with `--no-costs`.
- **Parameter sweeps**, for example `--stop 0.2,0.3 --target 0.3,0.5 --orb 15,30`, end with a comparison table.
- **Report:** hit rate, average win and loss, expectancy per trade, profit factor, gross and net P&L, charges, best and worst trade, maximum drawdown, and skipped signals.
- **Output files**, in `data/backtests/<time>-<name>/`: `report.md`, `summary.json`, `trades.csv`, `days.csv`, `signals.csv` and `backtest.db`.

### Records and runs (`app/models.py`, `app/journal.py`, SQLite `tradewing.db`)
- **Runs:** every replay or live day is a **run**. Signals, orders, fills, positions, trades and events all belong to a run.
- **Saved day state:** opening ranges and "traded today" flags are saved per run, index and day, which is how restarts resume correctly.
- **Events:** the event log records feed up and down, skipped signals, risk blocks, rejections and square-offs.

### HTTP API (`app/api.py`)
| Area | Endpoints |
|---|---|
| Status | `GET /api/status` (optional `run_id`), `GET /api/schedule`, `GET /api/config` |
| Mode and feed control | `POST /api/mode`, `GET /api/simulation/days`, `GET /api/chart`, `POST /api/simulation/start`, `/pause`, `/resume`, `/stop`, `/restart`, `/speed`, `/source` |
| Risk | `POST /api/risk/square-off` |
| Runs | `GET /api/runs`, `DELETE /api/runs/{run_id}` |
| Records (per run) | `GET /api/signals`, `/positions`, `/orders`, `/trades`, `/pnl` |

### Deployment (`deploy/`)
- **Guide:** [HOSTINGER_DEPLOY.md](deploy/HOSTINGER_DEPLOY.md) covers a Hostinger KVM VPS in Mumbai with a static IP.
- **Scripts:** `setup_server.sh` for first-time setup and `update_server.sh` to deploy updates.
- **Service:** `tradewing.service` runs the app under systemd.
- **Access:** the app listens only on `127.0.0.1`; you open the dashboard through an SSH tunnel.

---

## 4. Configuration (`tradewing.local.json`, never committed)

| Section | Settings (defaults) |
|---|---|
| `strategy` | `opening_range_minutes` 15, `candle_interval_minutes` 5, `expiry_day_rule` next_expiry |
| `risk` | `stop_loss_pct` 0.20, `target_pct` 0.30, `max_daily_loss` 1000, `max_position_quantity` 1 (lots), `max_quote_age_seconds` 15 |
| `schedule` | `auto_start` true, `connect_time` 09:00, `disconnect_time` 15:35, `market_holidays` [] |
| `angel_one` | API key, client code, PIN, TOTP secret, `option_strike_window` 10, `feed_stale_seconds` 20 |
| `upstox` | API keys for history downloads (see `app/history/settings.py`) |
| top level | `market_data_provider` replay / angel_one, `live_data_source` upstox, `replay_source` history, `replay_speed` 150 |

See `tradewing.local.example.json` for the layout.

---

## 5. Code map

| File | Role |
|---|---|
| `app/main.py`, `app/api.py` | FastAPI app, endpoints, which price source to use, start and stop |
| `app/engine.py` | `TradingEngine`: events → candles → signals → entry checks → orders → exits |
| `app/candles.py` | 5-minute `CandleBuilder` starting at 09:15 |
| `app/strategy.py` | `ORBStrategy`: opening range, breakouts, traded flag, save and restore |
| `app/risk.py` | Daily loss limit, one position per index |
| `app/broker.py` | `MockBrokerAdapter` (paper), `DisabledLiveBrokerAdapter` |
| `app/data.py` | Replay provider: speed, pause, the test day |
| `app/simulation.py` | A stored day as engine events, with estimated option prices |
| `app/upstox_live.py` | Real mode's live prices from Upstox |
| `app/scenarios.py` | Made-up days: setups, difficulty levels, Black-Scholes prices |
| `app/angel_one.py` | Angel One login, contract selection, WebSocket feed, health checks |
| `app/scheduler.py` | IST market-hours auto connect and disconnect |
| `app/journal.py`, `app/models.py`, `app/db.py` | Database records, runs, saved day state, schema updates |
| `app/history/` | Upstox client, downloader, Parquet store, DuckDB queries |
| `app/backtest/` | Backtest runner, charges, metrics, reports |
| `tests/` | 91 tests: engine, strategy, candles, feed, live safety, scheduler, scenarios, API, history, backtest |

---

## 6. What's not built yet

See [LIVE_TRADING_ROADMAP.md](LIVE_TRADING_ROADMAP.md) for the full list. The main gaps:

- **Phase 2: real orders through Angel One.**
  - placing and tracking orders;
  - a stop-loss order held at Angel One;
  - the target exit cancelling the stop-loss order before it sells;
  - checking TradeWing's positions against Angel One's;
  - a real kill switch.
- **Phase 3: risk controls for real money.** Limits on money at risk, cutting position size after losses, alerts.
- **Live paper testing.** Live paper mode hasn't been run against the real Angel One feed yet; that needs the VPS during market hours.
- **Backtest data.** No Upstox history has been downloaded yet, so there are no backtest results. The Upstox keys and login aren't set up on this machine.
