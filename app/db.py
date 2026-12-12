from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker


class Base(DeclarativeBase):
    pass


def build_database(database_url: str):
    connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
    engine = create_engine(database_url, connect_args=connect_args)
    return engine, sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


RUN_SCOPED_TABLES = ("signals", "orders", "positions", "trades", "events")


def initialize_database(engine) -> None:
    from . import models  # noqa: F401  (registers every table on Base.metadata)

    Base.metadata.create_all(engine)
    _add_run_columns(engine)


def _add_run_columns(engine) -> None:
    """Bring databases created before runs existed up to date.

    Adds the run_id column where it is missing, then files every record that has no
    run under one "legacy" run, so nothing is deleted and old records stay visible.
    """
    inspector = inspect(engine)
    with engine.begin() as connection:
        for table in RUN_SCOPED_TABLES:
            columns = {column["name"] for column in inspector.get_columns(table)}
            if "run_id" not in columns:
                connection.execute(text(f"ALTER TABLE {table} ADD COLUMN run_id INTEGER"))
                connection.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{table}_run_id ON {table} (run_id)"))
        orphaned = any(
            connection.execute(text(f"SELECT 1 FROM {table} WHERE run_id IS NULL LIMIT 1")).first()
            for table in RUN_SCOPED_TABLES
        )
        if not orphaned:
            return
        legacy_id = connection.execute(
            text(
                "INSERT INTO runs (kind, label, market_date, started_at, ended_at, status) "
                "VALUES ('legacy', 'Records from before runs were tracked', NULL, :now, :now, 'completed')"
            ),
            {"now": datetime.now(timezone.utc).isoformat()},
        ).lastrowid
        for table in RUN_SCOPED_TABLES:
            connection.execute(text(f"UPDATE {table} SET run_id = :run_id WHERE run_id IS NULL"), {"run_id": legacy_id})
