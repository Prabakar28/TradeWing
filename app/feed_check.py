"""Live feed checker: read NIFTY / SENSEX prices from Upstox or Angel One.

    python -m app.feed_check                          # today's NIFTY from the configured source
    python -m app.feed_check --watch 60               # plus live prices every 2 s for 60 s
    python -m app.feed_check --source angel_one       # override the switch for one run
    python -m app.feed_check --index SENSEX --date 2026-12-19 --interval 5

The switch is ``"live_data_source"`` in tradewing.local.json: ``"upstox"`` (default) or
``"angel_one"``. Upstox uses the login saved by ``python -m app.history login``; Angel One
uses the ``"angel_one"`` section. Both are free and only read market data: nothing here
can place an order.

What it shows: the last price, the day's candles so far (saved as CSV in data/feed/), the
opening range and first breakout the ORB strategy would see, and (Upstox) the at-the-money
CE and PE with bid and ask.
"""
from __future__ import annotations

import argparse
import csv
import sys
import time as clock
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Callable, Protocol
from urllib.parse import quote
from zoneinfo import ZoneInfo

from .config import LIVE_DATA_SOURCES, ROOT_DIR, Settings, get_settings, live_data_source_name

IST = ZoneInfo("Asia/Kolkata")
OUT_DIR = ROOT_DIR / "data" / "feed"
INDICES = ("NIFTY", "SENSEX")
MARKET_OPEN, MARKET_CLOSE = time(9, 15), time(15, 30)


class FeedError(RuntimeError):
    """A step failed; the message says which and why."""


@dataclass(frozen=True)
class Bar:
    timestamp: str
    open: float
    high: float
    low: float
    close: float
    volume: int = 0


@dataclass(frozen=True)
class Quote:
    price: float
    previous_close: float | None = None


@dataclass(frozen=True)
class OptionRow:
    strike: float
    option_type: str
    last: float
    bid: float
    ask: float
    open_interest: float = 0


@dataclass(frozen=True)
class OptionSnapshot:
    expiry: str
    lot_size: int | None
    rows: list[OptionRow]


class FeedSource(Protocol):
    name: str

    def quote(self, index_name: str) -> Quote | None: ...

    def candles(self, index_name: str, day: date, minutes: int) -> list[Bar]: ...

    def options(self, index_name: str, spot: float, today: date) -> OptionSnapshot | None: ...


# Upstox --------------------------------------------------------------------------------

UPSTOX_KEYS = {"NIFTY": "NSE_INDEX|Nifty 50", "SENSEX": "BSE_INDEX|SENSEX"}


class UpstoxSource:
    """Upstox REST market data: free, and no static IP needed for prices."""

    name = "Upstox"

    def __init__(self, client, expiry_day_rule: str = "next_expiry"):
        self.client = client  # app.history.upstox.UpstoxClient
        self.expiry_day_rule = expiry_day_rule

    def quote(self, index_name: str) -> Quote | None:
        data = self.client._get("/v3/market-quote/ltp", {"instrument_key": UPSTOX_KEYS[index_name]}) or {}
        for item in data.values():
            if isinstance(item, dict) and item.get("last_price") is not None:
                return Quote(float(item["last_price"]), _float(item.get("cp")))
        return None

    def candles(self, index_name: str, day: date, minutes: int) -> list[Bar]:
        key = quote(UPSTOX_KEYS[index_name], safe="")
        if day == date.today():
            data = self.client._get(f"/v3/historical-candle/intraday/{key}/minutes/{minutes}") or {}
            rows = data.get("candles") or []
        else:
            rows = self.client.index_candles(UPSTOX_KEYS[index_name], day, day, minutes)
        bars = [Bar(str(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), int(r[5] or 0)) for r in rows]
        return sorted(bars, key=lambda bar: bar.timestamp)  # Upstox sends newest first

    def options(self, index_name: str, spot: float, today: date) -> OptionSnapshot | None:
        contracts = self.client._get("/v2/option/contract", {"instrument_key": UPSTOX_KEYS[index_name]}) or []
        expiries = sorted({c["expiry"] for c in contracts if c.get("expiry") and c["expiry"] >= today.isoformat()})
        if not expiries:
            return None
        expiry = expiries[0]
        if expiry == today.isoformat() and self.expiry_day_rule == "next_expiry" and len(expiries) > 1:
            expiry = expiries[1]
        lot_size = next((int(c["lot_size"]) for c in contracts if c.get("expiry") == expiry and c.get("lot_size")), None)
        chain = self.client._get("/v2/option/chain", {"instrument_key": UPSTOX_KEYS[index_name], "expiry_date": expiry}) or []
        if not chain:
            return None
        atm = min(chain, key=lambda row: abs(float(row["strike_price"]) - spot))
        strikes = sorted(float(row["strike_price"]) for row in chain)
        i = strikes.index(float(atm["strike_price"]))
        wanted = set(strikes[max(0, i - 1): i + 2])
        rows: list[OptionRow] = []
        for row in sorted(chain, key=lambda r: float(r["strike_price"])):
            strike = float(row["strike_price"])
            if strike not in wanted:
                continue
            for side, option_type in (("call_options", "CE"), ("put_options", "PE")):
                market = (row.get(side) or {}).get("market_data") or {}
                rows.append(OptionRow(
                    strike, option_type, float(market.get("ltp") or 0), float(market.get("bid_price") or 0),
                    float(market.get("ask_price") or 0), float(market.get("oi") or 0),
                ))
        return OptionSnapshot(expiry, lot_size, rows)


class UpstoxPublicSource(UpstoxSource):
    """Upstox without a login: index candles only.

    The price is the close of the latest 1-minute candle, so it can be about a minute old.
    """

    name = "Upstox (no login)"
    login_missing = True
    _previous: dict[tuple[str, date], float | None] = {}  # yesterday's close does not change during the day

    def quote(self, index_name: str) -> Quote | None:
        today = date.today()
        bars = self.candles(index_name, today, 1)
        bars = [bar for bar in bars if MARKET_OPEN <= _clock(bar) < MARKET_CLOSE]
        return Quote(bars[-1].close, self._previous_close(index_name, today)) if bars else None

    def _previous_close(self, index_name: str, today: date) -> float | None:
        if (index_name, today) not in self._previous:
            key = quote(UPSTOX_KEYS[index_name], safe="")
            start, end = today - timedelta(days=15), today - timedelta(days=1)
            data = self.client._get(f"/v3/historical-candle/{key}/days/1/{end}/{start}") or {}
            rows = sorted(data.get("candles") or [], key=lambda row: row[0])
            self._previous[(index_name, today)] = float(rows[-1][4]) if rows else None
        return self._previous[(index_name, today)]

    def options(self, index_name: str, spot: float, today: date) -> OptionSnapshot | None:
        raise FeedError("option prices need today's Upstox login: run `python -m app.history login`")


def upstox_source(settings: Settings) -> UpstoxSource:
    from .history.settings import load_history_settings
    from .history.upstox import UpstoxClient, UpstoxError, resolve_token

    try:
        token = resolve_token(load_history_settings())
    except UpstoxError:
        return UpstoxPublicSource(UpstoxClient(None), settings.expiry_day_rule)
    return UpstoxSource(UpstoxClient(token), settings.expiry_day_rule)


# Angel One -----------------------------------------------------------------------------

ANGEL_INDICES = {
    "NIFTY": {"exchange": "NSE", "symbol": "Nifty 50", "token": "99926000"},
    "SENSEX": {"exchange": "BSE", "symbol": "SENSEX", "token": "99919000"},
}
ANGEL_INTERVALS = {1: "ONE_MINUTE", 3: "THREE_MINUTE", 5: "FIVE_MINUTE", 10: "TEN_MINUTE", 15: "FIFTEEN_MINUTE", 30: "THIRTY_MINUTE", 60: "ONE_HOUR"}


class AngelOneSource:
    """Angel One SmartAPI market data (needs the "angel_one" login details)."""

    name = "Angel One"

    def __init__(self, client):
        self.client = client  # SmartApi.SmartConnect after generateSession

    def quote(self, index_name: str) -> Quote | None:
        spec = ANGEL_INDICES[index_name]
        response = self.client.ltpData(spec["exchange"], spec["symbol"], spec["token"]) or {}
        data = response.get("data") or {}
        if data.get("ltp") is None:
            return None
        return Quote(float(data["ltp"]), _float(data.get("close")))

    def candles(self, index_name: str, day: date, minutes: int) -> list[Bar]:
        if minutes not in ANGEL_INTERVALS:
            raise FeedError(f"Angel One has no {minutes}-minute candles; use one of {sorted(ANGEL_INTERVALS)}")
        spec = ANGEL_INDICES[index_name]
        response = self.client.getCandleData({
            "exchange": spec["exchange"], "symboltoken": spec["token"], "interval": ANGEL_INTERVALS[minutes],
            "fromdate": f"{day:%Y-%m-%d} 09:15", "todate": f"{day:%Y-%m-%d} 15:30",
        }) or {}
        if response.get("status") is False:
            message = response.get("message") or "candle request refused"
            raise FeedError(f"Angel One candle request failed: {message} {response.get('errorcode') or ''}".strip() + _ip_hint(message))
        return [Bar(str(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), int(r[5] or 0)) for r in response.get("data") or []]

    def options(self, index_name: str, spot: float, today: date) -> OptionSnapshot | None:
        return None  # option quotes come from the live WebSocket feed in the app


def angel_source(settings: Settings) -> AngelOneSource:
    missing = [
        name for name, value in (
            ("api_key", settings.angel_api_key), ("client_code", settings.angel_client_code),
            ("pin", settings.angel_pin), ("totp_secret", settings.angel_totp_secret),
        ) if not value
    ]
    if missing:
        raise FeedError("Angel One login details are missing in tradewing.local.json, section \"angel_one\": " + ", ".join(missing))
    try:
        import pyotp
        from SmartApi import SmartConnect
    except ImportError as exc:
        raise FeedError("SmartAPI is not installed; run `pip install -r requirements.txt`") from exc
    client = SmartConnect(settings.angel_api_key)
    response = client.generateSession(settings.angel_client_code, settings.angel_pin, pyotp.TOTP(settings.angel_totp_secret).now())
    if not ((response or {}).get("data") or {}).get("jwtToken"):
        message = (response or {}).get("message") or "no session token returned"
        raise FeedError(f"Angel One login failed: {message}" + _ip_hint(message))
    return AngelOneSource(client)


def _ip_hint(message: str) -> str:
    text = str(message).lower()
    return " (Angel One may be refusing this machine's IP address)" if "ip" in text or "static" in text else ""


SOURCES: dict[str, Callable[[Settings], FeedSource]] = {"upstox": upstox_source, "angel_one": angel_source}


# Analysis and output --------------------------------------------------------------------


def _float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clock(bar: Bar) -> time:
    return datetime.fromisoformat(bar.timestamp).time()


def _range_end(minutes: int) -> time:
    total = 9 * 60 + 15 + minutes
    return time(total // 60, total % 60)


def opening_range(bars: list[Bar], minutes: int = 15) -> tuple[float, float] | None:
    inside = [bar for bar in bars if MARKET_OPEN <= _clock(bar) < _range_end(minutes)]
    if not inside:
        return None
    return max(bar.high for bar in inside), min(bar.low for bar in inside)


def first_breakout(bars: list[Bar], high: float, low: float, minutes: int = 15) -> tuple[str, Bar] | None:
    """First bar closing beyond the range, from the end of the range to 14:30."""
    for bar in bars:
        if not _range_end(minutes) <= _clock(bar) <= time(14, 30):
            continue
        if bar.close > high:
            return "UP", bar
        if bar.close < low:
            return "DOWN", bar
    return None


def market_open(now: datetime) -> bool:
    local = now.astimezone(IST)
    return local.weekday() < 5 and MARKET_OPEN <= local.time() < MARKET_CLOSE


def save_csv(bars: list[Bar], source: str, index_name: str, day: date, minutes: int, out_dir: Path = OUT_DIR) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{source}_{index_name}_{day:%Y-%m-%d}_{minutes}min.csv"
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for bar in bars:
            writer.writerow([bar.timestamp, bar.open, bar.high, bar.low, bar.close, bar.volume])
    return path


def describe(index_name: str, day: date, minutes: int, bars: list[Bar], last: Quote | None, orb_minutes: int) -> str:
    lines = [f"{index_name}  {day:%a %d %b %Y}  ({minutes}-minute candles)"]
    if last is not None:
        change = f"  ({last.price - last.previous_close:+,.2f} from yesterday's close)" if last.previous_close else ""
        lines.append(f"  Last price:      {last.price:,.2f}{change}")
    if not bars:
        lines.append("  No candles returned (holiday, weekend, or before 09:15).")
        return "\n".join(lines)
    lines += [
        f"  Candles:         {len(bars)}  ({bars[0].timestamp[11:16]} to {bars[-1].timestamp[11:16]})",
        f"  Open / last:     {bars[0].open:,.2f} / {bars[-1].close:,.2f}  ({bars[-1].close - bars[0].open:+,.2f})",
        f"  High / low:      {max(b.high for b in bars):,.2f} / {min(b.low for b in bars):,.2f}",
    ]
    rng = opening_range(bars, orb_minutes)
    if rng:
        high, low = rng
        lines.append(f"  Opening range:   {low:,.2f} – {high:,.2f}  (first {orb_minutes} min, {high - low:,.2f} wide)")
        hit = first_breakout(bars, high, low, orb_minutes)
        if hit:
            direction, bar = hit
            lines.append(f"  First breakout:  {direction} at {bar.timestamp[11:16]}, close {bar.close:,.2f} → the strategy would buy a {'CE' if direction == 'UP' else 'PE'}")
        else:
            lines.append("  First breakout:  none so far (before 14:30)")
        if minutes != 5:
            lines.append("  (The app decides on 5-minute candles; add --interval 5 to match it exactly.)")
    return "\n".join(lines)


def describe_options(snapshot: OptionSnapshot) -> str:
    lot = f", lot size {snapshot.lot_size}" if snapshot.lot_size else ""
    lines = [f"\n  Options around the money (expiry {snapshot.expiry}{lot})", "    Strike   Type      Last       Bid       Ask    Spread"]
    for row in snapshot.rows:
        spread = f"{row.ask - row.bid:8.2f}" if row.bid and row.ask else "       –"
        lines.append(f"    {row.strike:>6g}   {row.option_type}   {row.last:9.2f} {row.bid:9.2f} {row.ask:9.2f}  {spread}")
    return "\n".join(lines)


def watch(source: FeedSource, index_name: str, seconds: float, every: float, sleep=clock.sleep, now=lambda: datetime.now(IST)) -> int:
    """Print the live price every ``every`` seconds for ``seconds``; returns how many prices were read."""
    if not market_open(now()):
        print(f"\n  Market is closed now ({now():%H:%M} IST), so the price below won't move. Run --watch between 09:15 and 15:30.")
    print(f"\n  Live {index_name} from {source.name}, every {every:g}s for {seconds:g}s (Ctrl-C to stop):")
    reads, previous, started = 0, None, clock.monotonic()
    try:
        while True:
            last = source.quote(index_name)
            reads += 1
            if last is not None:
                move = "" if previous is None else f"  {last.price - previous:+.2f}"
                print(f"    {now():%H:%M:%S}  {last.price:,.2f}{move}")
                previous = last.price
            if clock.monotonic() - started + every > seconds:
                break
            sleep(every)
    except KeyboardInterrupt:
        pass
    return reads


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.feed_check", description="Check the live market-data feed.")
    parser.add_argument("--source", choices=LIVE_DATA_SOURCES, help="override live_data_source from tradewing.local.json")
    parser.add_argument("--index", default="NIFTY", choices=INDICES)
    parser.add_argument("--date", dest="day", type=date.fromisoformat, default=None, help="YYYY-MM-DD (default today)")
    parser.add_argument("--interval", type=int, default=1, help="candle size in minutes (default 1)")
    parser.add_argument("--watch", type=float, default=0, metavar="SECONDS", help="then print the live price for this long")
    parser.add_argument("--every", type=float, default=2, metavar="SECONDS", help="seconds between live prices (default 2)")
    parser.add_argument("--no-options", action="store_true", help="skip the option prices")
    parser.add_argument("--out", type=Path, default=OUT_DIR)
    return parser


def main(argv: list[str] | None = None, settings: Settings | None = None, source: FeedSource | None = None, sleep=clock.sleep) -> int:
    args = build_parser().parse_args(argv)
    settings = settings or get_settings()
    source_key = live_data_source_name(args.source or settings.live_data_source)
    day = args.day or date.today()
    try:
        if source is None:
            print(f"Connecting to {'Upstox' if source_key == 'upstox' else 'Angel One'}…")
            source = SOURCES[source_key](settings)
        last = source.quote(args.index) if day == date.today() else None
        raw = source.candles(args.index, day, args.interval)
        bars = [bar for bar in raw if MARKET_OPEN <= _clock(bar) < MARKET_CLOSE]
        print(f"Source: {source.name}\n")
        print(describe(args.index, day, args.interval, bars, last, settings.opening_range_minutes))
        if len(raw) > len(bars):
            print(f"  ({len(raw) - len(bars)} candles outside 09:15–15:30 left out)")
        if not args.no_options and day == date.today():
            spot = last.price if last else (bars[-1].close if bars else None)
            snapshot = None
            if spot is not None:
                try:
                    snapshot = source.options(args.index, spot, day)
                except Exception as exc:  # option prices are a bonus; don't fail the check
                    print(f"\n  Options: could not read them ({exc})")
            if snapshot:
                print(describe_options(snapshot))
        if bars:
            print(f"\nSaved {save_csv(bars, source_key, args.index, day, args.interval, args.out)}")
        if args.watch > 0:
            watch(source, args.index, args.watch, args.every, sleep)
    except FeedError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # network errors, unexpected payloads
        print(f"✗ request failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
