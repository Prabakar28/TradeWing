from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_FILE = ROOT_DIR / "tradewing.local.json"


def _read_config_file() -> tuple[dict, Path]:
    path = Path(os.getenv("TRADEWING_CONFIG_FILE", str(DEFAULT_CONFIG_FILE)))
    if not path.exists():
        return {}, path
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not read TradeWing config file {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"TradeWing config file {path} must contain a JSON object")
    return payload, path


def _value(config: dict, key: str, env_name: str, default):
    if key in config:
        return config[key]
    return os.getenv(env_name, default)


@dataclass(frozen=True)
class Settings:
    database_url: str = os.getenv("TRADEWING_DATABASE_URL", "sqlite:///./tradewing.db")
    fixture_path: Path = Path(
        os.getenv("TRADEWING_FIXTURE_PATH", str(ROOT_DIR / "data" / "fixtures" / "replay.json"))
    )
    opening_range_minutes: int = int(os.getenv("TRADEWING_OPENING_RANGE_MINUTES", "15"))
    candle_interval_minutes: int = int(os.getenv("TRADEWING_CANDLE_INTERVAL_MINUTES", "5"))
    stop_loss_pct: float = float(os.getenv("TRADEWING_STOP_LOSS_PCT", "0.20"))
    target_pct: float = float(os.getenv("TRADEWING_TARGET_PCT", "0.30"))
    max_daily_loss: float = float(os.getenv("TRADEWING_MAX_DAILY_LOSS", "1000"))
    max_position_quantity: int = int(os.getenv("TRADEWING_MAX_POSITION_QUANTITY", "1"))
    # Replay speed as a multiple of market time: 60 plays 5 market minutes in 5 seconds; 0 = no waiting.
    replay_speed: float = 150
    # "history": a stored market day from data/history (what the dashboard's Simulation plays).
    # "medium" or "hard": every new replay plays a freshly generated day at that difficulty.
    # "fixture" (the smoke-test file) is kept for tests and is not offered on the dashboard.
    replay_source: str = "history"
    trading_mode: str = os.getenv("TRADEWING_TRADING_MODE", "paper")
    market_data_provider: str = os.getenv("TRADEWING_MARKET_DATA_PROVIDER", "replay")
    # Where the live feed checker (python -m app.feed_check) reads prices: "upstox" or "angel_one".
    live_data_source: str = os.getenv("TRADEWING_LIVE_DATA_SOURCE", "upstox")
    angel_api_key: str = os.getenv("ANGEL_API_KEY", "")
    angel_client_code: str = os.getenv("ANGEL_CLIENT_CODE", "")
    angel_pin: str = os.getenv("ANGEL_PIN", "")
    angel_totp_secret: str = os.getenv("ANGEL_TOTP_SECRET", "")
    angel_instrument_master_url: str = os.getenv(
        "ANGEL_INSTRUMENT_MASTER_URL",
        "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json",
    )
    # Strikes subscribed on EACH side of the at-the-money strike; the window follows the index.
    angel_option_strike_window: int = int(os.getenv("ANGEL_OPTION_STRIKE_WINDOW", "10"))
    # On expiry day: "next_expiry" trades the following expiry, "same_expiry" keeps the expiring one.
    expiry_day_rule: str = "next_expiry"
    # Live safety: skip an entry when its option quote (or the breakout candle) is older than this.
    max_quote_age_seconds: float = 15
    # Live safety: the feed counts as down after this long without any price during market hours.
    feed_stale_seconds: float = 20
    config_file: Path = Path(os.getenv("TRADEWING_CONFIG_FILE", str(DEFAULT_CONFIG_FILE)))
    # Live feed only: connect and disconnect on their own around market hours (IST).
    auto_start: bool = True
    connect_time: str = "09:00"
    disconnect_time: str = "15:35"
    market_holidays: tuple[str, ...] = ()


def get_settings() -> Settings:
    config, config_file = _read_config_file()
    angel = config.get("angel_one", {})
    strategy = config.get("strategy", {})
    risk = config.get("risk", {})
    schedule = config.get("schedule", {})
    if not all(isinstance(section, dict) for section in (angel, strategy, risk, schedule)):
        raise ValueError("angel_one, strategy, risk, and schedule config sections must be JSON objects")
    holidays = schedule.get("market_holidays", [])
    if not isinstance(holidays, list):
        raise ValueError("schedule.market_holidays must be a list of YYYY-MM-DD dates")
    return Settings(
        database_url=str(_value(config, "database_url", "TRADEWING_DATABASE_URL", "sqlite:///./tradewing.db")),
        fixture_path=Path(_value(config, "fixture_path", "TRADEWING_FIXTURE_PATH", str(ROOT_DIR / "data" / "fixtures" / "replay.json"))),
        opening_range_minutes=int(_value(strategy, "opening_range_minutes", "TRADEWING_OPENING_RANGE_MINUTES", 15)),
        candle_interval_minutes=int(_value(strategy, "candle_interval_minutes", "TRADEWING_CANDLE_INTERVAL_MINUTES", 5)),
        stop_loss_pct=float(_value(risk, "stop_loss_pct", "TRADEWING_STOP_LOSS_PCT", 0.20)),
        target_pct=float(_value(risk, "target_pct", "TRADEWING_TARGET_PCT", 0.30)),
        max_daily_loss=float(_value(risk, "max_daily_loss", "TRADEWING_MAX_DAILY_LOSS", 1000)),
        max_position_quantity=int(_value(risk, "max_position_quantity", "TRADEWING_MAX_POSITION_QUANTITY", 1)),
        replay_speed=float(_value(config, "replay_speed", "TRADEWING_REPLAY_SPEED", 150)),
        replay_source=replay_source_name(_value(config, "replay_source", "TRADEWING_REPLAY_SOURCE", "history")),
        trading_mode=str(_value(config, "trading_mode", "TRADEWING_TRADING_MODE", "paper")),
        market_data_provider=str(_value(config, "market_data_provider", "TRADEWING_MARKET_DATA_PROVIDER", "replay")),
        live_data_source=live_data_source_name(_value(config, "live_data_source", "TRADEWING_LIVE_DATA_SOURCE", "upstox")),
        angel_api_key=str(_value(angel, "api_key", "ANGEL_API_KEY", "")),
        angel_client_code=str(_value(angel, "client_code", "ANGEL_CLIENT_CODE", "")),
        angel_pin=str(_value(angel, "pin", "ANGEL_PIN", "")),
        angel_totp_secret=str(_value(angel, "totp_secret", "ANGEL_TOTP_SECRET", "")),
        angel_instrument_master_url=str(_value(angel, "instrument_master_url", "ANGEL_INSTRUMENT_MASTER_URL", "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json")),
        angel_option_strike_window=int(_value(angel, "option_strike_window", "ANGEL_OPTION_STRIKE_WINDOW", 10)),
        expiry_day_rule=_expiry_day_rule(_value(angel, "expiry_day_rule", "ANGEL_EXPIRY_DAY_RULE", "next_expiry")),
        max_quote_age_seconds=float(_value(risk, "max_quote_age_seconds", "TRADEWING_MAX_QUOTE_AGE_SECONDS", 15)),
        feed_stale_seconds=float(_value(angel, "feed_stale_seconds", "ANGEL_FEED_STALE_SECONDS", 20)),
        config_file=config_file,
        auto_start=_as_bool(_value(schedule, "auto_start", "TRADEWING_AUTO_START", True)),
        connect_time=_hhmm(_value(schedule, "connect_time", "TRADEWING_CONNECT_TIME", "09:00")),
        disconnect_time=_hhmm(_value(schedule, "disconnect_time", "TRADEWING_DISCONNECT_TIME", "15:35")),
        market_holidays=tuple(str(day) for day in holidays),
    )


def _expiry_day_rule(value) -> str:
    rule = str(value).strip().lower()
    if rule not in {"next_expiry", "same_expiry"}:
        raise ValueError(f"expiry_day_rule must be 'next_expiry' or 'same_expiry', got {value!r}")
    return rule


REPLAY_SOURCES = ("history", "medium", "hard", "fixture")


LIVE_DATA_SOURCES = ("upstox", "angel_one")


def live_data_source_name(value) -> str:
    source = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    if source in {"angel", "angelone", "smartapi"}:
        source = "angel_one"
    if source not in LIVE_DATA_SOURCES:
        raise ValueError(f"live_data_source must be upstox or angel_one, got {value!r}")
    return source


def replay_source_name(value) -> str:
    source = str(value).strip().lower()
    if source == "random":  # older config files
        source = "medium"
    if source not in REPLAY_SOURCES:
        raise ValueError(f"replay_source must be one of {', '.join(REPLAY_SOURCES)}, got {value!r}")
    return source


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _hhmm(value) -> str:
    text = str(value).strip()
    try:
        hours, minutes = (int(part) for part in text.split(":"))
    except ValueError as exc:
        raise ValueError(f"schedule times must look like HH:MM, got {text!r}") from exc
    if not (0 <= hours < 24 and 0 <= minutes < 60):
        raise ValueError(f"schedule time out of range: {text!r}")
    return f"{hours:02d}:{minutes:02d}"
