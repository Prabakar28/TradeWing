from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

from .config import Settings

IST = ZoneInfo("Asia/Kolkata")
RETRY_AFTER = timedelta(minutes=5)

logger = logging.getLogger(__name__)


def _parse_hhmm(value: str) -> time:
    hours, minutes = (int(part) for part in value.split(":"))
    return time(hours, minutes)


class MarketScheduler:
    """Connects the live feed for each trading day and disconnects it after the close.

    Every ``tick`` compares the IST clock with the connect/disconnect window:

    * inside the window on a trading day, with the feed not running: start it
    * outside the window, with the feed running: stop it

    A failed start (wrong credentials, network) is retried after five minutes. If you
    stop the feed yourself, it stays stopped for the rest of that day.
    """

    def __init__(
        self,
        settings: Settings,
        start: Callable[[], Awaitable[None]],
        stop: Callable[[], Awaitable[None]],
        is_active: Callable[[], bool],
    ):
        self.enabled = settings.auto_start
        self.connect_at = _parse_hhmm(settings.connect_time)
        self.disconnect_at = _parse_hhmm(settings.disconnect_time)
        self.holidays = {date.fromisoformat(day) for day in settings.market_holidays}
        self._start = start
        self._stop = stop
        self._is_active = is_active
        self._retry_at: datetime | None = None
        self._manual_stop_day: date | None = None
        self.last_action: str | None = None
        self.last_error: str | None = None
        self._task: asyncio.Task | None = None

    # Calendar ---------------------------------------------------------------

    def is_trading_day(self, day: date) -> bool:
        return day.weekday() < 5 and day not in self.holidays

    def in_window(self, now: datetime) -> bool:
        return self.is_trading_day(now.date()) and self.connect_at <= now.time() < self.disconnect_at

    def next_connect(self, now: datetime) -> datetime:
        day = now.date()
        if now.time() >= self.connect_at or self._manual_stop_day == day:
            day += timedelta(days=1)
        while not self.is_trading_day(day):
            day += timedelta(days=1)
        return datetime.combine(day, self.connect_at, tzinfo=IST)

    # Manual overrides -------------------------------------------------------

    def note_manual_stop(self, now: datetime | None = None) -> None:
        self._manual_stop_day = (now or datetime.now(IST)).date()

    def note_manual_start(self) -> None:
        self._manual_stop_day = None
        self._retry_at = None

    # Decisions --------------------------------------------------------------

    async def tick(self, now: datetime | None = None) -> str | None:
        """Run one scheduling decision. Returns "start", "stop" or None."""
        if not self.enabled:
            return None
        now = now or datetime.now(IST)
        active = self._is_active()
        if self.in_window(now):
            if active or self._manual_stop_day == now.date():
                return None
            if self._retry_at is not None and now < self._retry_at:
                return None
            try:
                await self._start()
            except Exception as exc:  # keep the scheduler alive whatever the feed raises
                self.last_error = f"{now:%H:%M} start failed: {exc}"
                self._retry_at = now + RETRY_AFTER
                logger.warning("auto-start failed, retrying at %s: %s", self._retry_at, exc)
                return None
            self.last_error = None
            self._retry_at = None
            self.last_action = f"{now:%a %d %b %H:%M} connected"
            return "start"
        if active:
            await self._stop()
            self.last_action = f"{now:%a %d %b %H:%M} disconnected after market hours"
            return "stop"
        return None

    def describe(self, now: datetime | None = None) -> dict:
        now = now or datetime.now(IST)
        if not self.enabled:
            summary = "Auto-start is off. Use Start to connect."
        elif self._is_active():
            summary = f"Connected. Disconnects at {self.disconnect_at:%H:%M}."
        elif self._manual_stop_day == now.date() and self.in_window(now):
            summary = f"Stopped by you today. Next auto-connect {self.next_connect(now):%a %d %b %H:%M}."
        elif self._retry_at is not None and self.in_window(now):
            summary = f"Start failed. Retrying at {self._retry_at:%H:%M}."
        else:
            summary = f"Next auto-connect {self.next_connect(now):%a %d %b %H:%M}."
        return {
            "enabled": self.enabled,
            "connect_time": f"{self.connect_at:%H:%M}",
            "disconnect_time": f"{self.disconnect_at:%H:%M}",
            "summary": summary,
            "last_action": self.last_action,
            "last_error": self.last_error,
        }

    # Background loop --------------------------------------------------------

    def start_background(self, interval_seconds: float = 30) -> None:
        if self.enabled and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._loop(interval_seconds))

    async def stop_background(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self, interval_seconds: float) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # never let one bad tick end the loop
                logger.exception("market scheduler tick failed")
            await asyncio.sleep(interval_seconds)
