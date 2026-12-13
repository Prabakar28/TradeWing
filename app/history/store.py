from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

CANDLE_COLUMNS = ["ts", "open", "high", "low", "close", "volume", "oi"]


def candles_frame(rows: list[list]) -> pd.DataFrame:
    """Upstox candle rows ``[ts, open, high, low, close, volume, oi]`` (newest first) to a sorted frame."""
    frame = pd.DataFrame([row[:7] for row in rows], columns=CANDLE_COLUMNS)
    if frame.empty:
        return frame.astype({"open": "float64", "high": "float64", "low": "float64", "close": "float64"})
    frame["ts"] = pd.to_datetime(frame["ts"], utc=False)
    frame["ts"] = frame["ts"].dt.tz_convert("Asia/Kolkata")
    for column in ("open", "high", "low", "close"):
        frame[column] = frame[column].astype("float64")
    frame["volume"] = frame["volume"].fillna(0).astype("int64")
    frame["oi"] = frame["oi"].fillna(0).astype("int64")
    return frame.drop_duplicates("ts").sort_values("ts").reset_index(drop=True)


class HistoryStore:
    """Parquet layout, one file per natural download unit so a rerun can skip finished work.

    index/<INDEX>/<YYYY-MM>.parquet                      1-minute index candles for one month
    options/<INDEX>/<expiry>/<CE|PE>_<strike>.parquet    1-minute candles for one expired contract
    contracts/<INDEX>/<expiry>.parquet                   contract list for one expiry (lot size, symbol, key)
    manifest.jsonl                                       one line per finished unit, including empty ones
    """

    def __init__(self, root: Path):
        self.root = Path(root)

    # ---- paths -------------------------------------------------------------------------
    def index_path(self, index_name: str, month: date) -> Path:
        return self.root / "index" / index_name / f"{month:%Y-%m}.parquet"

    def option_path(self, index_name: str, expiry: date, option_type: str, strike: float) -> Path:
        return self.root / "options" / index_name / expiry.isoformat() / f"{option_type}_{strike:g}.parquet"

    def contracts_path(self, index_name: str, expiry: date) -> Path:
        return self.root / "contracts" / index_name / f"{expiry.isoformat()}.parquet"

    @property
    def manifest_path(self) -> Path:
        return self.root / "manifest.jsonl"

    # ---- writes ------------------------------------------------------------------------
    def write_index_month(self, index_name: str, month: date, frame: pd.DataFrame) -> Path:
        frame = frame.copy()
        frame.insert(0, "index_name", index_name)
        return self._write(self.index_path(index_name, month), frame)

    def write_option(self, index_name: str, expiry: date, contract: dict, frame: pd.DataFrame) -> Path:
        frame = frame.copy()
        frame.insert(0, "index_name", index_name)
        frame.insert(1, "expiry", pd.Timestamp(expiry))
        frame.insert(2, "strike", float(contract["strike_price"]))
        frame.insert(3, "option_type", contract["instrument_type"])
        frame["instrument_key"] = contract["instrument_key"]
        path = self.option_path(index_name, expiry, contract["instrument_type"], float(contract["strike_price"]))
        return self._write(path, frame)

    def write_contracts(self, index_name: str, expiry: date, contracts: list[dict]) -> Path:
        frame = pd.DataFrame(
            [
                {
                    "index_name": index_name,
                    "expiry": pd.Timestamp(expiry),
                    "strike": float(item["strike_price"]),
                    "option_type": item["instrument_type"],
                    "lot_size": int(item.get("lot_size") or 0),
                    "trading_symbol": item.get("trading_symbol", ""),
                    "instrument_key": item["instrument_key"],
                    "weekly": bool(item.get("weekly", False)),
                }
                for item in contracts
                if item.get("instrument_type") in {"CE", "PE"}
            ]
        )
        return self._write(self.contracts_path(index_name, expiry), frame)

    def _write(self, path: Path, frame: pd.DataFrame) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".parquet.tmp")
        frame.to_parquet(temporary, index=False)
        temporary.replace(path)  # atomic: an interrupted run never leaves a half-written file
        return path

    # ---- reads -------------------------------------------------------------------------
    def read_index(self, index_name: str, months: list[date]) -> pd.DataFrame:
        frames = [pd.read_parquet(path) for month in months if (path := self.index_path(index_name, month)).exists()]
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=["index_name", *CANDLE_COLUMNS])

    def read_contracts(self, index_name: str, expiry: date) -> list[dict] | None:
        path = self.contracts_path(index_name, expiry)
        if not path.exists():
            return None
        frame = pd.read_parquet(path)
        return [
            {
                "strike_price": row.strike,
                "instrument_type": row.option_type,
                "lot_size": row.lot_size,
                "trading_symbol": row.trading_symbol,
                "instrument_key": row.instrument_key,
            }
            for row in frame.itertuples()
        ]

    # ---- manifest ----------------------------------------------------------------------
    def mark_done(self, unit: str, rows: int, **details) -> None:
        self.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"unit": unit, "rows": rows, "at": datetime.now(timezone.utc).isoformat(), **details}
        with self.manifest_path.open("a") as handle:
            handle.write(json.dumps(entry, default=str) + "\n")

    def done_units(self) -> set[str]:
        if not self.manifest_path.exists():
            return set()
        return {json.loads(line)["unit"] for line in self.manifest_path.read_text().splitlines() if line.strip()}
