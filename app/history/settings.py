from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
DEFAULT_CONFIG_FILE = ROOT_DIR / "tradewing.local.json"
DEFAULT_HISTORY_ROOT = ROOT_DIR / "data" / "history"

# Upstox instrument keys for the underlyings TradeWing trades. Checked against
# Upstox's public instrument files (NSE.json.gz / BSE.json.gz).
UNDERLYINGS: dict[str, str] = {
    "NIFTY": "NSE_INDEX|Nifty 50",
    "SENSEX": "BSE_INDEX|SENSEX",
}


@dataclass(frozen=True)
class HistorySettings:
    api_key: str = ""
    api_secret: str = ""
    pin: str = ""
    totp_secret: str = ""
    redirect_uri: str = "http://127.0.0.1:8000/upstox/callback"
    access_token: str = ""
    history_root: Path = DEFAULT_HISTORY_ROOT

    @property
    def token_file(self) -> Path:
        return self.history_root / ".upstox_token.json"


def load_history_settings(config_file: Path | None = None) -> HistorySettings:
    """Read the ``upstox`` section of tradewing.local.json; UPSTOX_* environment variables override it."""
    path = Path(os.getenv("TRADEWING_CONFIG_FILE", str(config_file or DEFAULT_CONFIG_FILE)))
    section: dict = {}
    history_root = DEFAULT_HISTORY_ROOT
    if path.exists():
        payload = json.loads(path.read_text())
        section = payload.get("upstox", {}) or {}
        if payload.get("history_root"):
            history_root = Path(payload["history_root"])

    def value(key: str, default: str = "") -> str:
        return os.getenv(f"UPSTOX_{key.upper()}", str(section.get(key, default) or default))

    return HistorySettings(
        api_key=value("api_key"),
        api_secret=value("api_secret"),
        pin=value("pin"),
        totp_secret=value("totp_secret"),
        redirect_uri=value("redirect_uri", HistorySettings.redirect_uri),
        access_token=value("access_token"),
        history_root=Path(os.getenv("TRADEWING_HISTORY_ROOT", str(history_root))),
    )
