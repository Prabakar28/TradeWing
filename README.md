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

The default fixture is `data/fixtures/replay.json`. The preferred configuration method is the local JSON file. Environment variables remain supported as a backward-compatible fallback.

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
