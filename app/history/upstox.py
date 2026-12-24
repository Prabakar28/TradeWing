from __future__ import annotations

import json
import os
import time
from collections import deque
from datetime import date, datetime, timedelta
from typing import Callable
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import httpx

from .settings import HistorySettings

IST = ZoneInfo("Asia/Kolkata")
BASE_URL = "https://api.upstox.com"

# Upstox standard API limits are 50/s, 500/min and 2,000 per 30 min, per API and user.
# Stay under 90% of each so a long download never trips a temporary suspension.
DEFAULT_WINDOWS: tuple[tuple[int, float], ...] = ((45, 1.0), (450, 60.0), (1800, 1800.0))


class UpstoxError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class PlanRequiredError(UpstoxError):
    """The expired-instrument APIs need an Upstox Plus subscription (error UDAPI1149)."""


class RateLimiter:
    """Sliding-window limiter covering several windows at once (per second, minute, half hour)."""

    def __init__(
        self,
        windows: tuple[tuple[int, float], ...] = DEFAULT_WINDOWS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.windows = windows
        self.clock = clock
        self.sleep = sleep
        self._calls: deque[float] = deque()

    def acquire(self) -> None:
        while True:
            now = self.clock()
            longest = max(seconds for _, seconds in self.windows)
            while self._calls and now - self._calls[0] >= longest:
                self._calls.popleft()
            wait = 0.0
            for limit, seconds in self.windows:
                recent = [stamp for stamp in self._calls if now - stamp < seconds]
                if len(recent) >= limit:
                    wait = max(wait, seconds - (now - recent[-limit]))
            if wait <= 0:
                self._calls.append(now)
                return
            self.sleep(wait)


def token_expiry(issued_at: datetime) -> datetime:
    """Upstox access tokens expire at 03:30 IST on the day after issue (or the same day if issued before 03:30)."""
    issued = issued_at.astimezone(IST)
    cutoff = issued.replace(hour=3, minute=30, second=0, microsecond=0)
    return cutoff if issued < cutoff else cutoff + timedelta(days=1)


def authorize_url(settings: HistorySettings) -> str:
    query = urlencode({"response_type": "code", "client_id": settings.api_key, "redirect_uri": settings.redirect_uri})
    return f"{BASE_URL}/v2/login/authorization/dialog?{query}"


def save_token(settings: HistorySettings, access_token: str, issued_at: datetime | None = None) -> None:
    issued = issued_at or datetime.now(tz=IST)
    settings.token_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {"access_token": access_token, "expires_at": token_expiry(issued).isoformat()}
    settings.token_file.write_text(json.dumps(payload))
    os.chmod(settings.token_file, 0o600)


def load_saved_token(settings: HistorySettings, now: datetime | None = None) -> str | None:
    if not settings.token_file.exists():
        return None
    payload = json.loads(settings.token_file.read_text())
    if datetime.fromisoformat(payload["expires_at"]) <= (now or datetime.now(tz=IST)):
        return None
    return payload["access_token"]


def exchange_code(settings: HistorySettings, code: str, http: httpx.Client | None = None) -> str:
    """Swap the one-time ``code`` from the browser login redirect for an access token."""
    client = http or httpx.Client(timeout=30)
    response = client.post(
        f"{BASE_URL}/v2/login/authorization/token",
        headers={"accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
        data={
            "code": code,
            "client_id": settings.api_key,
            "client_secret": settings.api_secret,
            "redirect_uri": settings.redirect_uri,
            "grant_type": "authorization_code",
        },
    )
    return _token_from(response)


def totp_login(settings: HistorySettings, http: httpx.Client | None = None) -> str:
    """Headless login with PIN + TOTP. Note: this revokes any other active Upstox token for the app."""
    import pyotp

    client = http or httpx.Client(timeout=30)
    response = client.post(
        f"{BASE_URL}/v2/totp-login/authorization/token",
        headers={"accept": "application/json", "Content-Type": "application/json", "x-api-key": settings.api_key},
        json={"totp": pyotp.TOTP(settings.totp_secret).now(), "pin": settings.pin},
    )
    return _token_from(response)


def _token_from(response: httpx.Response) -> str:
    payload = _json(response)
    token = (payload.get("data") or payload).get("access_token") if isinstance(payload, dict) else None
    if response.status_code != 200 or not token:
        raise UpstoxError(f"Upstox login failed: {_error_text(payload)}", response.status_code, _error_code(payload))
    return token


def resolve_token(settings: HistorySettings) -> str:
    """Pick a usable token: configured token, then a saved unexpired one, then a TOTP login."""
    if settings.access_token:
        return settings.access_token
    saved = load_saved_token(settings)
    if saved:
        return saved
    if settings.api_key and settings.pin and settings.totp_secret:
        token = totp_login(settings)
        save_token(settings, token)
        return token
    raise UpstoxError(
        "no Upstox access token: run `python -m app.history login`, or set upstox.api_key, pin and "
        "totp_secret in tradewing.local.json for automatic login"
    )


class UpstoxClient:
    def __init__(
        self,
        access_token: str | None,
        http: httpx.Client | None = None,
        limiter: RateLimiter | None = None,
        max_retries: int = 5,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.http = http or httpx.Client(base_url=BASE_URL, timeout=60)
        self.headers = {"Accept": "application/json"}
        if access_token:  # index candles are served without a login
            self.headers["Authorization"] = f"Bearer {access_token}"
        self.limiter = limiter or RateLimiter()
        self.max_retries = max_retries
        self.sleep = sleep
        self.requests_made = 0

    def _get(self, path: str, params: dict | None = None) -> dict | list:
        for attempt in range(self.max_retries + 1):
            self.limiter.acquire()
            self.requests_made += 1
            try:
                response = self.http.get(path, params=params, headers=self.headers)
            except httpx.TransportError as exc:
                if attempt == self.max_retries:
                    raise UpstoxError(f"network error calling {path}: {exc}") from exc
                self.sleep(2 ** attempt)
                continue
            payload = _json(response)
            if response.status_code == 200 and isinstance(payload, dict) and payload.get("status") == "success":
                return payload.get("data")
            code = _error_code(payload)
            if code == "UDAPI1149":
                raise PlanRequiredError(
                    "expired-instrument data needs an Upstox Plus plan (UDAPI1149)", response.status_code, code
                )
            if response.status_code in {429, 500, 502, 503, 504} and attempt < self.max_retries:
                self.sleep(min(60, 2 ** (attempt + 1)))
                continue
            raise UpstoxError(f"GET {path} failed: {_error_text(payload)}", response.status_code, code)
        raise UpstoxError(f"GET {path} failed after {self.max_retries} retries")

    def index_candles(self, instrument_key: str, from_date: date, to_date: date, minutes: int = 1) -> list[list]:
        """V3 historical candles. For 1-15 minute candles Upstox serves at most one month per request."""
        path = f"/v3/historical-candle/{_key(instrument_key)}/minutes/{minutes}/{to_date.isoformat()}/{from_date.isoformat()}"
        data = self._get(path) or {}
        return list(data.get("candles") or [])

    def expiries(self, underlying_key: str) -> list[date]:
        data = self._get("/v2/expired-instruments/expiries", {"instrument_key": underlying_key}) or []
        return sorted(date.fromisoformat(value) for value in data)

    def expired_option_contracts(self, underlying_key: str, expiry: date) -> list[dict]:
        data = self._get(
            "/v2/expired-instruments/option/contract",
            {"instrument_key": underlying_key, "expiry_date": expiry.isoformat()},
        )
        return list(data or [])

    def expired_candles(self, expired_instrument_key: str, from_date: date, to_date: date, interval: str = "1minute") -> list[list]:
        path = (
            f"/v2/expired-instruments/historical-candle/{_key(expired_instrument_key)}/{interval}/"
            f"{to_date.isoformat()}/{from_date.isoformat()}"
        )
        data = self._get(path) or {}
        return list(data.get("candles") or [])


def _key(instrument_key: str) -> str:
    return quote(instrument_key, safe="")


def _json(response: httpx.Response):
    try:
        return response.json()
    except ValueError:
        return {"errors": [{"message": response.text[:300]}]}


def _error_code(payload) -> str | None:
    if isinstance(payload, dict):
        errors = payload.get("errors") or []
        if errors and isinstance(errors[0], dict):
            return errors[0].get("errorCode") or errors[0].get("error_code")
    return None


def _error_text(payload) -> str:
    if isinstance(payload, dict):
        errors = payload.get("errors") or []
        if errors and isinstance(errors[0], dict):
            first = errors[0]
            return f"{first.get('errorCode') or first.get('error_code') or ''} {first.get('message', '')}".strip()
    return str(payload)[:300]
