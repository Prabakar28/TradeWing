from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Callable

from .settings import UNDERLYINGS
from .store import HistoryStore, candles_frame
from .upstox import UpstoxClient

# Upstox serves 1-minute index candles from January 2022 onwards.
EARLIEST_MINUTE_DATA = date(2022, 1, 1)

Progress = Callable[[str], None]


@dataclass
class DownloadSummary:
    requests: int = 0
    files_written: int = 0
    skipped: int = 0
    empty: int = 0
    rows: int = 0
    warnings: list[str] = field(default_factory=list)

    def line(self) -> str:
        return (
            f"{self.files_written} files written, {self.rows} rows, {self.skipped} already done, "
            f"{self.empty} empty, {self.requests} API requests"
        )


def month_starts(start: date, end: date) -> list[date]:
    months, current = [], start.replace(day=1)
    while current <= end:
        months.append(current)
        current = (current + timedelta(days=32)).replace(day=1)
    return months


def month_end(month: date) -> date:
    return (month + timedelta(days=32)).replace(day=1) - timedelta(days=1)


def expiry_windows(expiries: list[date], wanted: list[date]) -> dict[date, tuple[date, date]]:
    """Days on which each expiry was the nearest one: from the day after the previous expiry to the expiry.

    That is the only stretch a nearest-expiry strategy trades the contract, so it is all we download.
    """
    ordered = sorted(set(expiries))
    windows = {}
    for expiry in wanted:
        position = ordered.index(expiry)
        start = ordered[position - 1] + timedelta(days=1) if position > 0 else expiry - timedelta(days=6)
        windows[expiry] = (start, expiry)
    return windows


def select_strikes(contracts: list[dict], low: float, high: float, strikes_around: int) -> list[dict]:
    """Contracts whose strike lies within ``strikes_around`` steps beyond the index's low-high range for the window."""
    strikes = sorted({float(item["strike_price"]) for item in contracts})
    if not strikes:
        return []
    gaps = [later - earlier for earlier, later in zip(strikes, strikes[1:]) if later > earlier]
    step = min(gaps) if gaps else 0
    lower, upper = low - strikes_around * step, high + strikes_around * step
    return sorted(
        (item for item in contracts if lower <= float(item["strike_price"]) <= upper),
        key=lambda item: (float(item["strike_price"]), item["instrument_type"]),
    )


def download_index(
    client: UpstoxClient,
    store: HistoryStore,
    index_name: str,
    start: date,
    end: date,
    today: date | None = None,
    progress: Progress = print,
    summary: DownloadSummary | None = None,
) -> DownloadSummary:
    """Download 1-minute candles month by month. Finished months are skipped; the current month is refreshed."""
    today = today or date.today()
    summary = summary or DownloadSummary()
    key = UNDERLYINGS[index_name]
    done = store.done_units()
    start = max(start, EARLIEST_MINUTE_DATA)
    for month in month_starts(start, min(end, today)):
        last_day = month_end(month)
        complete = last_day < today
        unit = f"index:{index_name}:{month:%Y-%m}"
        if complete and unit in done and store.index_path(index_name, month).exists():
            summary.skipped += 1
            continue
        before = client.requests_made
        rows = client.index_candles(key, month, min(last_day, today), minutes=1)
        summary.requests += client.requests_made - before
        frame = candles_frame(rows)
        if frame.empty:
            summary.empty += 1
            progress(f"{index_name} {month:%Y-%m}: no candles")
        else:
            store.write_index_month(index_name, month, frame)
            summary.files_written += 1
            summary.rows += len(frame)
            progress(f"{index_name} {month:%Y-%m}: {len(frame)} candles")
        if complete:
            store.mark_done(unit, len(frame))
    return summary


def download_options(
    client: UpstoxClient,
    store: HistoryStore,
    index_name: str,
    start: date | None = None,
    end: date | None = None,
    strikes_around: int = 10,
    today: date | None = None,
    progress: Progress = print,
) -> DownloadSummary:
    """Download 1-minute candles for expired option contracts around the money.

    For every expiry between ``start`` and ``end`` (Upstox lists about six months back), only
    the days it was the nearest expiry are fetched, and only strikes within ``strikes_around``
    steps of the index's range over those days. Needs an Upstox Plus plan.
    """
    today = today or date.today()
    summary = DownloadSummary()
    key = UNDERLYINGS[index_name]
    before = client.requests_made
    all_expiries = [expiry for expiry in client.expiries(key) if expiry < today]
    summary.requests += client.requests_made - before
    wanted = [e for e in all_expiries if (start is None or e >= start) and (end is None or e <= end)]
    if not wanted:
        summary.warnings.append(f"{index_name}: no expired expiries in the requested range")
        return summary
    progress(f"{index_name}: {len(wanted)} expiries from {wanted[0]} to {wanted[-1]}")

    windows = expiry_windows(all_expiries, wanted)
    done = store.done_units()
    for expiry in wanted:
        window_start, window_end = windows[expiry]

        contracts = store.read_contracts(index_name, expiry)
        if contracts is None:
            before = client.requests_made
            contracts = client.expired_option_contracts(key, expiry)
            summary.requests += client.requests_made - before
            store.write_contracts(index_name, expiry, contracts)

        months = month_starts(window_start, window_end)
        if any(not store.index_path(index_name, month).exists() for month in months):
            download_index(client, store, index_name, window_start, window_end, today, progress, summary)
        index = store.read_index(index_name, months)
        if not index.empty:
            days = index["ts"].dt.date
            index = index[(days >= window_start) & (days <= window_end)]
        if index.empty:
            summary.warnings.append(f"{index_name} {expiry}: no index candles for {window_start}..{window_end}; skipped")
            continue

        selected = select_strikes(contracts, float(index["low"].min()), float(index["high"].max()), strikes_around)
        pending = [c for c in selected if _option_unit(index_name, expiry, c) not in done]
        summary.skipped += len(selected) - len(pending)
        progress(f"{index_name} {expiry}: {len(selected)} contracts in range, {len(pending)} to download")

        for contract in pending:
            before = client.requests_made
            rows = client.expired_candles(contract["instrument_key"], window_start, window_end)
            summary.requests += client.requests_made - before
            frame = candles_frame(rows)
            if frame.empty:
                summary.empty += 1
            else:
                store.write_option(index_name, expiry, contract, frame)
                summary.files_written += 1
                summary.rows += len(frame)
            store.mark_done(_option_unit(index_name, expiry, contract), len(frame))
    return summary


def _option_unit(index_name: str, expiry: date, contract: dict) -> str:
    return f"option:{index_name}:{expiry.isoformat()}:{contract['instrument_type']}:{float(contract['strike_price']):g}"
