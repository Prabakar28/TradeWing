# TradeWing: flow review and replay-data proposal

Scope: `app/` (strategy, engine, data, angel_one, api, risk, config) and `data/fixtures/replay.json`, as of commit `214c70f`.

## 1. Current flow at a glance

```text
Provider (Replay fixture | Angel One WS)
   └─ MarketTick {timestamp, candles[], option_quotes[]}
        └─ TradingEngine.process_tick
             ├─ journal.record_tick
             ├─ _handle_open_positions   (stop / target / 15:15 square-off)
             └─ for candle: ORBStrategy.on_candle → _handle_signal
                    → risk.validate_entry → ATM pick → MockBroker fill → Position + OCO orders
```

A single `MarketTick` carries both jobs: closing a candle for the strategy and refreshing option prices for exits. That coupling causes most of the problems below.

## 2. The 5-tick setup: what's wrong with it

`data/fixtures/replay.json` holds exactly 5 hand-written ticks (09:15–09:35, one 5-minute candle each for NIFTY and SENSEX).

| # | Problem | Effect |
|---|---------|--------|
| 1 | Only 5 ticks: 3 build the opening range, 1 breaks out, 1 hits the target. | It's a smoke test, not a simulation. It never exercises stop loss, the 15:15 square-off, the 14:30 cut-off, no-breakout days, the daily-loss limit or multiple days. |
| 2 | The outcome is scripted: both indices break out at 09:30 and both hit their targets at 09:35. | The P&L (+10) tells you nothing about the strategy. The dashboard always shows the same result. |
| 3 | **Look-ahead bias.** The candle stamped 09:30 actually covers 09:30–09:35, but the entry fills at option quotes stamped 09:30, i.e. before the candle has closed. | Entries are filled at prices the strategy couldn't have seen. The live adapter does it correctly (it emits at the bucket boundary); the fixture doesn't. |
| 4 | Option quotes are made up (a 10-rupee ATM premium, NIFTY CE jumping from 9 to 13.5 in 5 minutes), with only the ATM strike and a fixed spread of 1. | ATM selection, spread and slippage handling, and stops are never tested against realistic premiums. |
| 5 | Exits are only checked at 5-minute granularity, because each tick is a candle close. | Stops and targets that would trigger inside a candle are missed or filled late. |
| 6 | Replay can't be rerun: once `_completed` is set, `start_replay` returns immediately, and nothing calls `reset()` on the provider or engine. | You have to restart the server to replay again. |

### What to replace it with (recommended, in order)

**A. Separate the event stream into quotes and candles (needed for everything else)**

```python
@dataclass(frozen=True)
class QuoteEvent:   # every index or option price update
    timestamp: str; instrument: str; bid: float; ask: float; ltp: float

@dataclass(frozen=True)
class CandleClosed: # emitted at the bucket boundary, never earlier
    candle: Candle; closed_at: str
```

- The engine checks exits on every `QuoteEvent` and runs the strategy only on `CandleClosed`.
- A shared `CandleBuilder` (moved out of `angel_one.py`) aggregates quotes into candles. Replay and live then behave the same, and look-ahead isn't possible by construction.

**B. Historical replay from Angel One (realistic and repeatable)**

- Add a `scripts/fetch_history.py` that uses SmartAPI `getCandleData` to download, per trading day:
  - 1-minute candles for NIFTY and SENSEX
  - 1-minute candles for the CE and PE strikes within ±N of the 09:15 ATM, nearest expiry
- Store them as `data/history/YYYY-MM-DD/{NIFTY,SENSEX,options}.csv`, or one parquet file per day.
- Add a `HistoricalReplayProvider` that streams each 1-minute bar as 4 quote events (open → high/low → close, ordered by bar direction) and lets `CandleBuilder` produce the 5-minute candles.
- Replay a date range (e.g. 60 days) to get a proper backtest. Report win rate, average win and loss, maximum drawdown, and P&L by exit reason.
- Limit: the 1-minute history has no bid/ask data, so model the spread as a configurable percentage of the premium (e.g. 0.5%, with a minimum of 0.05).

**C. Record and replay the live feed (exact reproduction of a live day)**

- In `AngelOneLiveMarketDataProvider._on_data`, append each raw payload to `data/recordings/YYYY-MM-DD.jsonl`.
- A `RecordingReplayProvider` plays the file back at 1×, 10× or maximum speed.
- This is the only way to debug "why did it enter or exit there?" with real bid/ask prices.

**D. Synthetic scenario generator (for tests, not for P&L)**

- Use a seeded random walk for the index, plus Black-Scholes premiums for the strikes, over a full session (09:15–15:30).
- Name the scenarios: `upside_breakout_target`, `downside_breakout_stop`, `false_breakout_whipsaw`, `no_breakout`, `gap_open`, `square_off_1515`, `daily_loss_limit`, `late_breakout_after_1430`.
- Each scenario becomes a parametrised pytest case, replacing the 5-tick fixture in `tests/test_engine.py`. Keep the 5-tick file only as a smoke test.

**E. Replay controls in the API and dashboard**

- `POST /api/simulation/reset`: reset the provider index, strategy state, and optionally the database.
- `POST /api/simulation/start {date | range, speed}`: choose a date or range and a playback speed.
- Show the current candle, the opening-range high and low, and a live P&L line, so the replay is something you can actually watch.

## 3. Flow issues found in the code

### High: affects correctness

1. **In live mode, exits are only checked every 5 minutes.** `_on_data` stores option quotes but only calls `_emit` when an index candle closes (`angel_one.py` `_update_candle`). `_handle_open_positions` therefore only runs at candle boundaries. Stops can be overshot by a lot. Fixed by section 2A: check exits on every option quote.
2. **Look-ahead in replay.** See problem 3 in section 2.
3. **A blocked signal still uses up the day's trade.** `ORBStrategy` adds the session to `_traded_sessions` as soon as it signals. If risk blocks the entry or no quote matches, the strategy never trades that index again that day. Fix: let the engine confirm the fill (`strategy.on_fill(...)`), or keep "signalled" separate from "traded".
4. **Strategy state lives only in memory.** If the app restarts mid-day, the opening range and the traded-session set are lost. The strategy could then build a wrong range from post-09:30 candles, or never trade. Fix: persist the opening range in the database, or rebuild it from history on start.
5. **The strike universe is fixed at startup** (`_select_instruments`). `option_strike_window=5` means the 5 nearest strikes in total, about ±2. If the index moves 150+ points, `_select_atm_quote` quietly picks a strike that is no longer at the money. Fix: subscribe to ±10 strikes, or re-subscribe when spot drifts by more than 2 strikes. Block the entry if the chosen strike is more than one step from ATM.
6. **No check for stale quotes.** `_option_quotes` keeps the last value forever. An illiquid strike can be entered or exited at a price that is minutes old. Fix: reject quotes older than X seconds, and log a `STALE_QUOTE` event.
7. **Lot size is ignored.** `quantity=max_position_quantity=1` means P&L is per unit. NIFTY and SENSEX trade in lots, so P&L and the daily-loss limit are off by the lot size. Fix: take `lotsize` from the instrument master and count quantity in lots.

### Medium: risk and realism

8. The daily-loss check uses realised P&L only. It ignores the open position's loss on current prices, and there is no maximum number of trades per day across indices.
9. `net_pnl == gross_pnl`: there are no brokerage, STT, exchange or GST charges and no slippage model. Add a `CostModel`.
10. The stop and target are fixed percentages of the premium (20% / 30%). This gives a risk:reward below 1:1.5 after costs, and ignores the index structure. Consider stops based on the index (re-entry into the opening range, or the opposite side of the range), a trailing stop once the trade is 1R in profit, and a time stop (exit if the target isn't reached within N candles).
11. The 15:15 square-off only fires if a tick arrives at or after 15:15 *and* that option has a quote. Add a scheduler-driven square-off that doesn't depend on ticks. Use the last quote, or a market exit that is flagged as such.
12. There are no ORB filters. Typical additions: skip the day if the opening range is too wide or too narrow (as a percentage of spot), require the breakout candle to close beyond the range by a buffer, require it to be on the right side of VWAP, add a volume filter, and skip expiry-day afternoons.

### Low: code and flow hygiene

13. `api.py` `start_simulation` stores `asyncio.current_task()`, which is the request handler and not the replay task, so the "already running" guard is meaningless. The provider has its own guard, so remove `replay_task`.
14. `process_tick` runs synchronously on the WebSocket thread and writes to SQLite while API requests read from it. This is fine at this volume. If you add per-quote exits, move processing to an `asyncio.Queue` consumer on one task, so there is a single writer and order is guaranteed.
15. Index detection by prefix: `item.symbol.upper().startswith("NIFTY")` also matches `NIFTYNXT50`, `NIFTYIT` and similar. Match on `name == "NIFTY"` exactly.
16. `Settings` field defaults call `os.getenv` at import time, which duplicates `get_settings()`. Use plain defaults and keep the environment variable logic in one place.
17. The strategy window checks use the candle's *start* time, so a candle starting at 14:30 can still enter at 14:35. Compare against the close time instead.
18. `README.md` describes the replay as a full flow. Say plainly that the bundled fixture is a 5-tick smoke test.

## 4. Suggested target flow

```text
Feed (Live WS | Recording | Historical | Synthetic)
   └─ QuoteEvent stream ──► asyncio.Queue ──► Engine (single consumer)
                                   │
                ┌──────────────────┼──────────────────────┐
                ▼                  ▼                      ▼
        CandleBuilder        ExitManager            StaleData / Health
        (5m buckets)     (stop, target, trail,     (quote age, WS state,
             │            time stop, 15:15 timer)   auto pause entries)
             ▼
     Strategy (ORB + filters) ──► Signal
             ▼
     RiskManager (daily MTM loss, trades/day, lot size, spread %)
             ▼
     OptionSelector (live ATM, ±1 step tolerance, liquidity check)
             ▼
     Broker (Mock w/ slippage+costs | Live later) ──► Journal (+ costs, MAE/MFE)
```

## 5. Suggested order of work

1. Section 2A, splitting events into quotes and candles plus a shared `CandleBuilder`. This fixes look-ahead and 5-minute exits.
2. Section 2D, the synthetic scenarios, to replace the 5-tick fixture as the test basis.
3. Section 2B, historical replay plus backtest metrics, to measure the strategy.
4. Items 3–7 above: strategy state, strike drift, stale quotes, lot size.
5. Section 2C, recording the live feed, before running paper trading on live data for real.
6. Items 8–12: cost model, MTM loss limit, better stops, ORB filters.
