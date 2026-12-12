import asyncio
import time
from pathlib import Path

from app.data import ReplayMarketDataProvider

FIXTURE = Path("data/fixtures/replay.json")  # 09:15 to 09:50: 35 market minutes = 2100 s


async def _play(provider, change_speed_to=None):
    started = time.perf_counter()
    await provider.start_replay()
    if change_speed_to is not None:
        await asyncio.sleep(0.05)
        provider.set_speed(change_speed_to)
    while provider.status != "completed":
        await asyncio.sleep(0.01)
    return time.perf_counter() - started


def test_replay_keeps_market_time_gaps_at_the_chosen_speed():
    elapsed = asyncio.run(_play(ReplayMarketDataProvider(FIXTURE, speed=7000)))  # 2100 s / 7000 = 0.3 s
    assert 0.25 < elapsed < 1.5


def test_instant_speed_does_not_wait():
    assert asyncio.run(_play(ReplayMarketDataProvider(FIXTURE, speed=0))) < 0.25


def test_speed_change_applies_to_a_running_replay():
    # At speed 1 this would take 35 minutes; switching to instant finishes it at once.
    elapsed = asyncio.run(_play(ReplayMarketDataProvider(FIXTURE, speed=1), change_speed_to=0))
    assert elapsed < 1.0
