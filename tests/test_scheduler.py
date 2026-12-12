import asyncio
from datetime import datetime

from app.config import Settings
from app.scheduler import IST, MarketScheduler


class FakeFeed:
    def __init__(self, fail=False):
        self.active = False
        self.fail = fail
        self.starts = 0
        self.stops = 0

    async def start(self):
        self.starts += 1
        if self.fail:
            raise RuntimeError("login refused")
        self.active = True

    async def stop(self):
        self.stops += 1
        self.active = False


def at(text):
    return datetime.fromisoformat(f"{text}+05:30").astimezone(IST)


def make(feed, **overrides):
    settings = Settings(market_data_provider="angel_one", **overrides)
    return MarketScheduler(settings, feed.start, feed.stop, lambda: feed.active)


def run(coro):
    return asyncio.run(coro)


def test_connects_in_the_morning_and_disconnects_after_the_close():
    feed = FakeFeed()
    scheduler = make(feed)

    assert run(scheduler.tick(at("2026-12-14T08:59:30"))) is None  # Monday, before 09:00
    assert run(scheduler.tick(at("2026-12-14T09:00:10"))) == "start"
    assert run(scheduler.tick(at("2026-12-14T12:00:00"))) is None  # already connected
    assert run(scheduler.tick(at("2026-12-14T15:35:00"))) == "stop"
    assert (feed.starts, feed.stops, feed.active) == (1, 1, False)


def test_skips_weekends_and_listed_holidays():
    feed = FakeFeed()
    scheduler = make(feed, market_holidays=("2026-12-25",))

    assert run(scheduler.tick(at("2026-12-12T10:00:00"))) is None  # Saturday
    assert run(scheduler.tick(at("2026-12-25T10:00:00"))) is None  # holiday (Friday)
    assert feed.starts == 0
    assert scheduler.next_connect(at("2026-12-24T16:00:00")) == at("2026-12-28T09:00:00")


def test_failed_start_is_retried_after_five_minutes():
    feed = FakeFeed(fail=True)
    scheduler = make(feed)

    run(scheduler.tick(at("2026-12-14T09:00:00")))
    run(scheduler.tick(at("2026-12-14T09:02:00")))
    assert feed.starts == 1
    assert "login refused" in scheduler.last_error

    feed.fail = False
    assert run(scheduler.tick(at("2026-12-14T09:05:00"))) == "start"
    assert scheduler.last_error is None


def test_manual_stop_holds_until_the_next_day():
    feed = FakeFeed()
    scheduler = make(feed)
    run(scheduler.tick(at("2026-12-14T09:00:00")))

    run(feed.stop())
    scheduler.note_manual_stop(at("2026-12-14T11:00:00"))
    assert run(scheduler.tick(at("2026-12-14T11:01:00"))) is None
    assert "Stopped by you" in scheduler.describe(at("2026-12-14T11:01:00"))["summary"]

    assert run(scheduler.tick(at("2026-12-15T09:00:00"))) == "start"


def test_disabled_scheduler_does_nothing():
    feed = FakeFeed()
    scheduler = make(feed, auto_start=False)
    assert run(scheduler.tick(at("2026-12-14T10:00:00"))) is None
    assert scheduler.describe()["enabled"] is False
