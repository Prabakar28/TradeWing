from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path

from .interfaces import Candle, MarketTick, OptionQuoteData, TickCallback


def load_fixture(path: Path) -> list[MarketTick]:
    payload = json.loads(path.read_text())
    ticks: list[MarketTick] = []
    for item in payload["ticks"]:
        timestamp = item["timestamp"]
        candles = tuple(Candle(timestamp=timestamp, **candle) for candle in item["candles"])
        quotes = tuple(OptionQuoteData(timestamp=timestamp, **quote) for quote in item["option_quotes"])
        ticks.append(MarketTick(timestamp=timestamp, candles=candles, option_quotes=quotes))
    return ticks


class ReplayMarketDataProvider:
    def __init__(self, fixture_path: Path, delay_seconds: float = 0.05):
        self.fixture_path = fixture_path
        self.delay_seconds = delay_seconds
        self.ticks = load_fixture(fixture_path)
        self._subscribers: list[TickCallback] = []
        self._task: asyncio.Task | None = None
        self._index = 0
        self._running = False
        self._paused = False
        self._latest: MarketTick | None = None
        self._completed = False

    def subscribe(self, callback: TickCallback) -> None:
        self._subscribers.append(callback)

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
            while self._running and self._index < len(self.ticks):
                if self._paused:
                    await asyncio.sleep(0.05)
                    continue
                tick = self.ticks[self._index]
                self._index += 1
                self._latest = tick
                for callback in self._subscribers:
                    result = callback(tick)
                    if inspect.isawaitable(result):
                        await result
                if self.delay_seconds:
                    await asyncio.sleep(self.delay_seconds)
            if self._index >= len(self.ticks):
                self._completed = True
        finally:
            self._running = False

    async def run_to_completion(self) -> None:
        self._running = True
        self._paused = False
        while self._index < len(self.ticks):
            tick = self.ticks[self._index]
            self._index += 1
            self._latest = tick
            for callback in self._subscribers:
                result = callback(tick)
                if inspect.isawaitable(result):
                    await result
        self._completed = True
        self._running = False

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

    def get_latest_quote(self) -> MarketTick | None:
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
        return {"current": self._index, "total": len(self.ticks)}
