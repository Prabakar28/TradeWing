from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd

from .store import HistoryStore


_CANDLE = "NULL::TIMESTAMPTZ AS ts, NULL::DOUBLE AS open, NULL::DOUBLE AS high, NULL::DOUBLE AS low, NULL::DOUBLE AS close, NULL::BIGINT AS volume, NULL::BIGINT AS oi"
EMPTY_COLUMNS = {
    "index_candles": f"NULL::VARCHAR AS index_name, {_CANDLE}",
    "option_candles": f"NULL::VARCHAR AS index_name, NULL::TIMESTAMP AS expiry, NULL::DOUBLE AS strike, "
    f"NULL::VARCHAR AS option_type, {_CANDLE}, NULL::VARCHAR AS instrument_key",
    "contracts": "NULL::VARCHAR AS index_name, NULL::TIMESTAMP AS expiry, NULL::DOUBLE AS strike, NULL::VARCHAR AS option_type, "
    "NULL::BIGINT AS lot_size, NULL::VARCHAR AS trading_symbol, NULL::VARCHAR AS instrument_key, NULL::BOOLEAN AS weekly",
}


class HistoryDB:
    """SQL over the Parquet store with DuckDB. Nothing is loaded until a query runs.

    Views: ``index_candles``, ``option_candles``, ``contracts``. Example::

        db = HistoryDB(Path("data/history"))
        db.sql("SELECT index_name, count(*) FROM index_candles GROUP BY 1")
    """

    def __init__(self, root: Path):
        import duckdb

        self.store = HistoryStore(root)
        self.connection = duckdb.connect()
        self.connection.execute("SET TimeZone = 'Asia/Kolkata'")
        globs = {
            "index_candles": self.store.root / "index" / "*" / "*.parquet",
            "option_candles": self.store.root / "options" / "*" / "*" / "*.parquet",
            "contracts": self.store.root / "contracts" / "*" / "*.parquet",
        }
        for view, pattern in globs.items():
            if any(self.store.root.glob(str(pattern.relative_to(self.store.root)))):
                source = f"read_parquet('{pattern.as_posix()}', union_by_name = true)"
            else:
                # No files yet: an empty view with the same columns, so queries still run.
                source = f"(SELECT {EMPTY_COLUMNS[view]} WHERE false)"
            self.connection.execute(f"CREATE OR REPLACE VIEW {view} AS SELECT * FROM {source}")

    def sql(self, query: str, params: list | None = None) -> pd.DataFrame:
        return self.connection.execute(query, params or []).df()

    def index_day(self, index_name: str, day: date) -> pd.DataFrame:
        return self.sql(
            "SELECT * FROM index_candles WHERE index_name = ? AND CAST(ts AS DATE) = ? ORDER BY ts",
            [index_name, day],
        )

    def nearest_expiry(self, index_name: str, day: date) -> date | None:
        frame = self.sql(
            "SELECT min(expiry) AS expiry FROM contracts WHERE index_name = ? AND CAST(expiry AS DATE) >= ?",
            [index_name, day],
        )
        value = frame["expiry"].iloc[0] if not frame.empty else None
        return None if value is None or pd.isna(value) else pd.Timestamp(value).date()

    def options_day(self, index_name: str, day: date, expiry: date | None = None) -> pd.DataFrame:
        """All downloaded option candles for one trading day, for the nearest expiry unless given."""
        expiry = expiry or self.nearest_expiry(index_name, day)
        if expiry is None:
            return pd.DataFrame()
        return self.sql(
            "SELECT * FROM option_candles WHERE index_name = ? AND CAST(expiry AS DATE) = ? "
            "AND CAST(ts AS DATE) = ? ORDER BY ts, strike, option_type",
            [index_name, expiry, day],
        )

    def coverage(self) -> pd.DataFrame:
        """Per index: first and last day, trading days and candles stored, plus option expiries and contracts."""
        index = self.sql(
            "SELECT index_name, min(CAST(ts AS DATE)) AS first_day, max(CAST(ts AS DATE)) AS last_day, "
            "count(DISTINCT CAST(ts AS DATE)) AS index_days, count(*) AS index_candles "
            "FROM index_candles GROUP BY 1"
        )
        options = self.sql(
            "SELECT index_name, count(DISTINCT expiry) AS expiries, count(DISTINCT instrument_key) AS contracts, "
            "count(*) AS option_candles FROM option_candles GROUP BY 1"
        )
        if index.empty:
            return options
        if options.empty:
            return index
        return index.merge(options, on="index_name", how="outer").sort_values("index_name").reset_index(drop=True)
