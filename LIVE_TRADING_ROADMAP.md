# TradeWing: to-do list for live automated trading

Goal: run the ORB strategy on NIFTY and SENSEX options with real orders through Angel One SmartAPI. That means placing the entry, protecting it with a stop loss (SL) and target, squaring off by 15:15, and tracking real P&L. Everything runs unattended on the VPS.

**Where the app is today:**
- Live prices arrive from Angel One, but every order is simulated by `MockBrokerAdapter`.
- `trading_mode: "live"` deliberately plugs in `DisabledLiveBrokerAdapter`, which refuses all orders.
- The dashboard always reports `live_order_execution_enabled: false`.
- Runs, auto-start, random practice days and the VPS setup are done.

Work through the phases in order. Each item has a **Done when** line, so you can tell when it's finished. ☐ = to do.

---

## Phase 0: Accounts, compliance and money (you, not code)

- ☐ **VPS live with its static IP registered** on a SmartAPI *Trading APIs* app ([deploy/HOSTINGER_DEPLOY.md](deploy/HOSTINGER_DEPLOY.md)).
  *Done when:* the TradeWing log on the VPS shows a successful Angel One login during market hours.
- ☐ **F&O segment active** on your Angel One account, with funds or margin set aside only for this. Decide the maximum capital the bot may ever use.
- ☐ **Confirm the algo rules with Angel One support, in writing:**
  - Does a self-built retail algo that stays under the exchange's orders-per-second threshold need exchange registration or an algo ID?
  - Must each order carry a tag?
  - Are market orders allowed for API option orders, or limit only?
  - How often can the registered static IP be changed?

  *Done when:* you have their answers saved; Phase 2 implements whatever they require.
- ☐ **Decide your risk limits in rupees:** lots per trade, maximum loss per trade, maximum loss per day, maximum trades per day. Phase 3 enforces them.

## Phase 1: Make the live data trustworthy (no real orders yet) — done in code, branch `feature/phase1-live-data`; still to verify against the real Angel One feed

Real money depends on these. They're from [TRADEWING_FLOW_REVIEW.md](TRADEWING_FLOW_REVIEW.md).

- ☑ **Real bid and ask.** Subscribe in SnapQuote mode (mode 3) instead of mode 2 in `angel_one.py _on_open`. Today the bid and ask fall back to the last traded price, so the spread is always zero.
  *Done when:* live option quotes show a bid below the ask.
- ☑ **WebSocket reconnect.** Today `_on_close` only sets the status to "stopped". Add automatic reconnect with backoff, re-subscribe, and a heartbeat check (no price for N seconds means the feed is down).
  *Done when:* pulling the network cable for 30 seconds recovers on its own, and the log shows the gap.
- ☑ **Block entries on stale data.** Reject option quotes older than a few seconds for entries. Pause new entries while the feed is down, while still allowing exits.
- ☑ **Keep strikes near the money.** Subscribe to about ±10 strikes, and re-subscribe when spot moves more than 2 strikes. Block an entry if the chosen strike is more than one step from at-the-money.
- ☑ **Lot size.** Read `lotsize` from the instrument master. Quantity becomes lots × lot size, and P&L is in rupees, not per unit.
- ☑ **Survive a restart.** Save the opening range and the "already traded today" flag in the database, and restore them on start, so a mid-day restart doesn't lose the day.
- ☑ **A blocked signal shouldn't use up the day's trade.** Mark the day as traded only after an entry is actually filled.
- ☑ **Exact index matching.** Match `name == "NIFTY"` exactly, so `NIFTYNXT50` and similar are excluded.
- ☑ **Expiry day.** Decide the rule (skip the expiry-day afternoon, or switch to the next expiry) and implement it.
- ☑ **Square-off on a timer.** Run the 15:15 square-off from a clock, not only when a price arrives.

## Phase 2: The live order layer (Angel One broker adapter)

New file `app/broker_angel.py` with `AngelOneBrokerAdapter`, implementing the existing `BrokerAdapter` protocol in `app/interfaces.py`.

- ☐ **Place orders.** `placeOrder` with `variety` NORMAL, `producttype` INTRADAY, `ordertype` LIMIT, exchange NFO/BFO, `symboltoken` and `tradingsymbol` from the instrument master. Use the client order ID as the order tag, so every order can be traced back to TradeWing.
- ☐ **Order status.** Use the SmartAPI order-update WebSocket if your account has it, falling back to polling `orderBook` and `tradeBook`. Map Angel statuses to open, complete, rejected and cancelled, including **partial fills**.
- ☐ **Entry logic.** Limit order at ask + a small buffer. If it isn't filled within N seconds, re-price once, then cancel. Never chase beyond the maximum slippage.
- ☐ **Stop loss held at the exchange.** Right after the entry fills, place an SL-limit sell (`variety` STOPLOSS, `ordertype` STOPLOSS_LIMIT, with a trigger and limit price). It stays at the exchange, so it protects you even if the VPS or app goes down.
- ☐ **Target managed by the app.** When the bid reaches the target: cancel the stop-loss order, confirm it's cancelled, then sell with a limit order. Only one exit order is ever live, so the position is never sold twice. This is the "OCO", where filling one exit cancels the other.
- ☐ **Stop loss that skips past its limit.** If the trigger hits but the order doesn't fill because the price gapped below the limit, modify it to a more aggressive price after N seconds.
- ☐ **15:15 square-off.** Cancel the stop-loss, then exit with a limit order at the bid. Escalate if it isn't filled, well before the broker's own auto square-off.
- ☐ **Rate limits and retries.** Respect SmartAPI's per-second limits. Retry network errors only for actions that are safe to repeat. Never resend an order without first checking the order book, so a timeout can't create a duplicate.
- ☐ **Reconcile with the broker.** At start-up and every minute, compare TradeWing's open positions and orders with Angel's `position` and `orderBook`. On any mismatch, stop new entries and raise an alert.
  *Done when:* a position opened by hand in the Angel app is detected and flagged.
- ☐ **Kill switch.** Make "Square off all" work for real: cancel all TradeWing orders, then exit all its positions. Add a "no new entries" switch on the dashboard.
- ☐ **Tests.** Mock `SmartConnect` and cover: fill, partial fill, rejection, timeout followed by a duplicate check, the stop-loss gap, the target and stop-loss race, and the square-off.

## Phase 3: Risk controls for real money

Extend `app/risk.py`. Every check runs before each entry, and the broker adapter refuses to send an order if any check fails.

- ☐ **Quantity in lots**, capped by the lots-per-trade limit. Add a freeze-quantity check.
- ☐ **Maximum loss per trade in rupees.** Size the position so that the distance from entry to stop × quantity stays within the limit.
- ☐ **Daily loss limit including open positions.** Realised P&L plus the unrealised loss on open positions. When it's hit, square off and stop for the day.
- ☐ **Maximum trades per day** across both indices.
- ☐ **Margin check.** Call `rmsLimit` before each entry, and block if available margin is below what the order needs plus a buffer.
- ☐ **Liquidity filter.** Skip entries if the spread is above X% of the premium, or the premium is below a minimum.
- ☐ **Separate live database.** Keep `tradewing.live.db` apart from replay and paper data. Each run records its mode.

## Phase 4: P&L tracking

- ☐ **Live P&L on open positions.** Unrealised P&L from current quotes, shown on the dashboard and stored every minute.
- ☐ **Charges model.** Brokerage per order, STT on option sales, exchange transaction charges, SEBI fee, stamp duty and GST. Show gross and net P&L; today `net_pnl == gross_pnl`.
- ☐ **Reconcile with Angel at end of day.** Compare TradeWing's trades with Angel's `tradeBook` (fills and prices), and later with the contract note. Flag any difference.
- ☐ **Daily report.** Trades, win rate, gross and net P&L, charges, slippage (expected vs actual fill), maximum drawdown. Send it after the close.
- ☐ **History.** Equity curve and P&L by day, week and month, plus P&L by exit reason, built from the runs table.

## Phase 5: Rollout, one step at a time

- ☐ **Three modes:** `paper` (today), `shadow` (live data, simulated orders, and a log of the exact order that *would* have been sent), and `live`.
- ☐ **Live needs two switches:** `trading_mode: "live"` in the config **and** a typed confirmation on the dashboard each day before the first entry. It starts disabled after every restart.
- ☐ **Shadow for at least 2–4 weeks.** Compare shadow fills with what the market actually offered, and check slippage and charges.
- ☐ **Validate the strategy on history.** Before risking money, backtest on real past data; that's the historical-data work waiting in the other session. Only go live if it shows an edge after charges.
- ☐ **Go live with 1 lot** on one index for 2 weeks, watching every trade. Increase size only after reconciliation is clean every day.

## Phase 6: Running it unattended

- ☐ **Alerts** to Telegram or email for: login failure, feed down, entry, exit, rejected order, reconciliation mismatch, daily loss limit hit, end-of-day report.
- ☐ **Health check.** A `/api/health` endpoint plus an external uptime monitor that alerts if the VPS or app stops responding.
- ☐ **Accurate clock.** Make sure NTP time sync is on (`timedatectl`), since entries and square-off depend on the clock.
- ☐ **Holiday calendar.** Load the NSE and BSE holiday list each year, instead of typing it in by hand.
- ☐ **Secrets.** File permissions 600 (the setup script does this). Rotate the API key if it ever leaks. Don't put credentials in logs.
- ☐ **Backups.** Copy the live database off the server every day.
- ☐ **Runbook.** A short document: what to do if the bot is down mid-trade, and how to flatten positions by hand from the Angel app.

---

## Suggested order

1. Phase 0: in parallel, starting now.
2. Phase 1: data correctness.
3. Phase 4, first two items: live P&L and charges. Useful in paper mode too.
4. Phase 5, `shadow` mode, plus Phase 2. Build the real adapter, but only log what it would send.
5. Phase 3 and Phase 6.
6. Phase 5: historical backtest, then shadow weeks, then live with 1 lot.

*This is an engineering checklist, not investment advice. Options trading can lose more than expected through gaps, slippage and outages, so size positions by what you can afford to lose.*
