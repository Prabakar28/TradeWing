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
    replay_delay_seconds: float = float(os.getenv("TRADEWING_REPLAY_DELAY_SECONDS", "0.05"))
    trading_mode: str = os.getenv("TRADEWING_TRADING_MODE", "paper")
    market_data_provider: str = os.getenv("TRADEWING_MARKET_DATA_PROVIDER", "replay")
    angel_api_key: str = os.getenv("ANGEL_API_KEY", "")
    angel_client_code: str = os.getenv("ANGEL_CLIENT_CODE", "")
    angel_pin: str = os.getenv("ANGEL_PIN", "")
    angel_totp_secret: str = os.getenv("ANGEL_TOTP_SECRET", "")
    angel_instrument_master_url: str = os.getenv(
        "ANGEL_INSTRUMENT_MASTER_URL",
        "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json",
    )
    angel_option_strike_window: int = int(os.getenv("ANGEL_OPTION_STRIKE_WINDOW", "5"))
    config_file: Path = Path(os.getenv("TRADEWING_CONFIG_FILE", str(DEFAULT_CONFIG_FILE)))


def get_settings() -> Settings:
    config, config_file = _read_config_file()
    angel = config.get("angel_one", {})
    strategy = config.get("strategy", {})
    risk = config.get("risk", {})
    if not isinstance(angel, dict) or not isinstance(strategy, dict) or not isinstance(risk, dict):
        raise ValueError("angel_one, strategy, and risk config sections must be JSON objects")
    return Settings(
        database_url=str(_value(config, "database_url", "TRADEWING_DATABASE_URL", "sqlite:///./tradewing.db")),
        fixture_path=Path(_value(config, "fixture_path", "TRADEWING_FIXTURE_PATH", str(ROOT_DIR / "data" / "fixtures" / "replay.json"))),
        opening_range_minutes=int(_value(strategy, "opening_range_minutes", "TRADEWING_OPENING_RANGE_MINUTES", 15)),
        candle_interval_minutes=int(_value(strategy, "candle_interval_minutes", "TRADEWING_CANDLE_INTERVAL_MINUTES", 5)),
        stop_loss_pct=float(_value(risk, "stop_loss_pct", "TRADEWING_STOP_LOSS_PCT", 0.20)),
        target_pct=float(_value(risk, "target_pct", "TRADEWING_TARGET_PCT", 0.30)),
        max_daily_loss=float(_value(risk, "max_daily_loss", "TRADEWING_MAX_DAILY_LOSS", 1000)),
        max_position_quantity=int(_value(risk, "max_position_quantity", "TRADEWING_MAX_POSITION_QUANTITY", 1)),
        replay_delay_seconds=float(_value(config, "replay_delay_seconds", "TRADEWING_REPLAY_DELAY_SECONDS", 0.05)),
        trading_mode=str(_value(config, "trading_mode", "TRADEWING_TRADING_MODE", "paper")),
        market_data_provider=str(_value(config, "market_data_provider", "TRADEWING_MARKET_DATA_PROVIDER", "replay")),
        angel_api_key=str(_value(angel, "api_key", "ANGEL_API_KEY", "")),
        angel_client_code=str(_value(angel, "client_code", "ANGEL_CLIENT_CODE", "")),
        angel_pin=str(_value(angel, "pin", "ANGEL_PIN", "")),
        angel_totp_secret=str(_value(angel, "totp_secret", "ANGEL_TOTP_SECRET", "")),
        angel_instrument_master_url=str(_value(angel, "instrument_master_url", "ANGEL_INSTRUMENT_MASTER_URL", "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json")),
        angel_option_strike_window=int(_value(angel, "option_strike_window", "ANGEL_OPTION_STRIKE_WINDOW", 5)),
        config_file=config_file,
    )
