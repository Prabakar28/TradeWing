"""Command line for historical data.

    python -m app.history login                      # get an Upstox access token (valid until 03:30 IST)
    python -m app.history index --from 2024-01-01    # 1-minute NIFTY and SENSEX candles
    python -m app.history options                    # expired option candles (Upstox Plus), ~6 months back
    python -m app.history status                     # what is stored
    python -m app.history sql "SELECT ..."           # ad-hoc DuckDB query over the store
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, datetime
from urllib.parse import parse_qs, urlparse

from .downloader import download_index, download_options
from .settings import UNDERLYINGS, load_history_settings
from .store import HistoryStore
from .upstox import IST, PlanRequiredError, UpstoxClient, UpstoxError, authorize_url, exchange_code, resolve_token, save_token, totp_login


def _date(value: str) -> date:
    return date.fromisoformat(value)


def _indices(value: str) -> list[str]:
    names = [name.strip().upper() for name in value.split(",") if name.strip()]
    unknown = [name for name in names if name not in UNDERLYINGS]
    if unknown:
        raise argparse.ArgumentTypeError(f"unknown index {unknown}; choose from {sorted(UNDERLYINGS)}")
    return names


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.history", description="Download and inspect historical data.")
    commands = parser.add_subparsers(dest="command", required=True)

    login = commands.add_parser("login", help="get an Upstox access token and save it until it expires")
    login.add_argument("--totp", action="store_true", help="log in with PIN + TOTP from tradewing.local.json instead of the browser")

    index = commands.add_parser("index", help="download 1-minute index candles (Upstox data starts Jan 2022)")
    index.add_argument("--index", type=_indices, default=list(UNDERLYINGS), help="NIFTY,SENSEX (default both)")
    index.add_argument("--from", dest="start", type=_date, default=date(2022, 1, 1))
    index.add_argument("--to", dest="end", type=_date, default=date.today())

    options = commands.add_parser("options", help="download expired option candles around the money (Upstox Plus)")
    options.add_argument("--index", type=_indices, default=list(UNDERLYINGS), help="NIFTY,SENSEX (default both)")
    options.add_argument("--from", dest="start", type=_date, default=None, help="first expiry to include")
    options.add_argument("--to", dest="end", type=_date, default=None, help="last expiry to include")
    options.add_argument("--strikes", type=int, default=10, help="strikes beyond the index range to keep (default 10)")

    commands.add_parser("status", help="show what is stored")

    sql = commands.add_parser("sql", help="run a DuckDB query over index_candles, option_candles and contracts")
    sql.add_argument("query")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = load_history_settings()
    store = HistoryStore(settings.history_root)

    try:
        if args.command == "login":
            return _login(settings, args.totp)
        if args.command in {"status", "sql"}:
            from .query import HistoryDB

            db = HistoryDB(settings.history_root)
            frame = db.coverage() if args.command == "status" else db.sql(args.query)
            print("No data stored yet." if frame.empty else frame.to_string(index=False))
            return 0

        client = UpstoxClient(resolve_token(settings))
        for index_name in args.index:
            if args.command == "index":
                summary = download_index(client, store, index_name, args.start, args.end)
            else:
                summary = download_options(client, store, index_name, args.start, args.end, args.strikes)
            for warning in summary.warnings:
                print(f"warning: {warning}")
            print(f"{index_name}: {summary.line()}")
        return 0
    except PlanRequiredError as exc:
        print(f"error: {exc}. Index candles work without it; expired option candles do not.", file=sys.stderr)
        return 2
    except UpstoxError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _login(settings, use_totp: bool) -> int:
    if not settings.api_key:
        print("error: set upstox.api_key (and api_secret) in tradewing.local.json first", file=sys.stderr)
        return 1
    if use_totp:
        token = totp_login(settings)
    else:
        print("1. Open this URL, log in to Upstox and approve the app:\n")
        print(f"   {authorize_url(settings)}\n")
        print("2. Your browser is sent to the redirect URL (the page may not load; that's fine).")
        redirected = input("   Paste the full URL from the address bar (or just the code): ").strip()
        code = parse_qs(urlparse(redirected).query).get("code", [redirected])[0]
        token = exchange_code(settings, code)
    save_token(settings, token, datetime.now(tz=IST))
    print(f"Saved token to {settings.token_file} (valid until 03:30 IST).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
