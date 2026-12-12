from __future__ import annotations

import asyncio
import inspect
import json
from datetime import datetime
from pathlib import Path

from .interfaces import Candle, CandleClosed, EventCallback, IndexQuote, MarketEvent, OptionQuoteData


def _event_from_json(item: dict) -> MarketEvent:
    kind = item.get("type")
    fields = {key: value for key, value in item.items() if key != "type"}
    if kind == "index":
        return IndexQuote(**fields)
    if kind == "option":
        return OptionQuoteData(**fields)
    if kind == "candle":
        closed_at = fields.pop("closed_at")
        return CandleClosed(candle=Candle(**fields), closed_at=closed_at)
    raise ValueError(f"unknown fixture event type: {kind!r}")


def event_time(event: MarketEvent) -> str:
    return event.closed_at if isinstance(event, CandleClosed) else event.timestamp


def load_fixture(path: Path) -> list[MarketEvent]:
    """Load a replay file: ``{"version": 2, "events": [...]}``, in time order.

    Event types: ``index`` (one index price), ``option`` (one option quote) and
    ``candle`` (a finished candle with its ``closed_at`` time). Events that share a
    time are replayed in file order, so put option quotes before the candles that
    close at that moment.
    """
    payload = json.loads(path.read_text())
    if payload.get("version") != 2 or "events" not in payload:
        raise ValueError(f"{path} is not a version 2 replay file (expected an 'events' list)")
    events = [_event_from_json(item) for item in payload["events"]]
    times = [datetime.fromisoformat(event_time(event)) for event in events]
    if any(later < earlier for earlier, later in zip(times, times[1:])):
        raise ValueError(f"{path} events are not in time order")
    return events


MAX_SPEED = 100_000


def validate_speed(speed: float) -> float:
    """Replay speed as a multiple of market time; 0 means as fast as possible."""
    speed = float(speed)
    if speed < 0 or speed > MAX_SPEED:
        raise ValueError(f"replay speed must be between 0 (as fast as possible) and {MAX_SPEED}")
    return speed


class ReplayMarketDataProvider:
    """Plays a recorded session back, keeping the market-time gaps between events.

    ``speed`` is how many times faster than the real market it plays: at 60, five
    market minutes take five seconds; at 1 it runs in real time; 0 plays every event
    with no waiting. The speed can be changed while a replay is running.
    """

    def __init__(self, fixture_path: Path, speed: float = 600):
        self.fixture_path = fixture_path
        self.speed = validate_speed(speed)
        self.events = load_fixture(fixture_path)
        self._subscribers: list[EventCallback] = []
        self._task: asyncio.Task | None = None
        self._index = 0
        self._running = False
        self._paused = False
        self._latest: MarketEvent | None = None
        self._completed = False
        self._on_complete: list = []

    def subscribe(self, callback: EventCallback) -> None:
        self._subscribers.append(callback)

    def on_complete(self, callback) -> None:
        """Call ``callback()`` once the last event has been replayed."""
        self._on_complete.append(callback)

    def _finish(self) -> None:
        self._completed = True
        for callback in self._on_complete:
            callback()

    @property
    def market_date(self) -> str | None:
        return event_time(self.events[0])[:10] if self.events else None

    @property
    def at_start(self) -> bool:
        return self._index == 0

    async def start_replay(self) -> None:
        if self._task and not self._task.done():
            return
        if self._completed:
            return
        self._running = True
        self._paused = False
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        try:
            while self._running and self._index < len(self.events):
                if self._paused:
                    await asyncio.sleep(0.05)
                    continue
                event = self.events[self._index]
                await self._publish(event)
                next_event = self.events[self._index] if self._index < len(self.events) else None
                if next_event is not None:
                    gap = datetime.fromisoformat(event_time(next_event)) - datetime.fromisoformat(event_time(event))
                    await self._wait_market_seconds(gap.total_seconds())
            if self._index >= len(self.events):
                self._finish()
        finally:
            self._running = False

    async def _wait_market_seconds(self, market_seconds: float) -> None:
        """Wait out a gap in market time at the current speed.

        Waits in short slices so a speed change or a pause takes effect at once
        instead of after the current gap.
        """
        remaining = market_seconds
        while remaining > 0 and self._running:
            if self._paused:
                await asyncio.sleep(0.05)
                continue
            if self.speed == 0:
                return
            wall = min(0.1, remaining / self.speed)
            await asyncio.sleep(wall)
            remaining -= wall * self.speed

    def load(self, events: list[MarketEvent]) -> None:
        """Replace the session to play (for example a freshly generated random day) and rewind."""
        if self._running:
            raise RuntimeError("stop the replay before loading another session")
        self.events = events
        self.reset()

    def set_speed(self, speed: float) -> None:
        self.speed = validate_speed(speed)

    async def run_to_completion(self) -> None:
        self._running = True
        self._paused = False
        while self._index < len(self.events):
            await self._publish(self.events[self._index])
        self._running = False
        self._finish()

    async def _publish(self, event: MarketEvent) -> None:
        self._index += 1
        self._latest = event
        for callback in self._subscribers:
            result = callback(event)
            if inspect.isawaitable(result):
                await result

    async def stop_replay(self) -> None:
        self._running = False
        self._paused = False
        if self._task and not self._task.done():
            await self._task

    async def pause_replay(self) -> None:
        self._paused = True

    async def resume_replay(self) -> None:
        self._paused = False

    def reset(self) -> None:
        self._index = 0
        self._latest = None
        self._completed = False
        self._running = False
        self._paused = False

    def get_latest_quote(self) -> MarketEvent | None:
        return self._latest

    @property
    def status(self) -> str:
        if self._paused:
            return "paused"
        if self._running:
            return "running"
        if self._completed:
            return "completed"
        return "stopped"

    @property
    def progress(self) -> dict:
        return {"current": self._index, "total": len(self.events), "speed": self.speed}
