"""Random full trading days for paper-trading practice.

Each generated day runs 09:15–15:30 IST with an index price and option quotes every
minute for NIFTY and SENSEX. Every index gets one *setup* (a breakout that reaches its
target, a false breakout that hits the stop, no breakout at all, and so on), and option
prices come from Black-Scholes, so premiums, theta and the bid/ask spread behave the way
the engine's stop and target expect.

Two difficulty levels use the same five setups:

* ``medium``: steady trends and a tight bid/ask spread.
* ``hard``: noisy price action. Volatility is doubled, fake breakouts poke through the
  opening range and close back inside, winners dip towards the stop before reaching the
  target, losers first move the right way before reversing, and spreads are wider.

The same seed and difficulty always produce the same day, so any run can be reproduced.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .interfaces import IndexQuote, MarketEvent, OptionQuoteData
from .scheduler import IST

SESSION_START = time(9, 15)
SESSION_MINUTES = 375  # 09:15 to 15:30
OPENING_RANGE_MINUTES = 15
CANDLE_MINUTES = 5
LAST_ENTRY_CANDLE = 14 * 60 + 30  # strategy ignores breakout candles that start after 14:30
RISK_FREE_RATE = 0.065


@dataclass(frozen=True)
class IndexSpec:
    name: str
    spot_range: tuple[float, float]
    strike_step: int
    iv_range: tuple[float, float]


INDICES = (
    IndexSpec("NIFTY", (21500, 24500), 50, (0.11, 0.16)),
    IndexSpec("SENSEX", (71000, 80000), 100, (0.12, 0.17)),
)

SETUPS = {
    "breakout_target": "Breaks out of the opening range and runs on to the target",
    "false_breakout_stop": "Breaks out, then reverses and hits the stop loss",
    "breakout_square_off": "Breaks out, then drifts sideways until the 15:15 square-off",
    "no_breakout": "Stays inside the opening range all day, so no trade",
    "late_breakout": "Breaks out after 14:30, too late for a new entry",
}


@dataclass(frozen=True)
class Difficulty:
    label: str
    description: str
    step_mult: float      # index volatility relative to medium
    ramp_noise: float     # noise on trending moves, as a multiple of the step
    spread_pct: float     # option bid/ask spread as a share of the premium
    min_spread: float
    fakeouts: int         # wicks beyond the opening range that close back inside
    shakeouts: bool       # winners dip before the target, losers rally before the stop


DIFFICULTIES = {
    "medium": Difficulty("Medium", "Steady trends, tight spreads", 1.0, 0.6, 0.004, 0.10, 0, False),
    "hard": Difficulty("Hard", "Noisy: fake breakouts, shakeouts, wider spreads", 2.0, 0.9, 0.009, 0.20, 3, True),
}


@dataclass(frozen=True)
class GeneratedDay:
    seed: int
    market_date: date
    setups: dict[str, tuple[str, str]]  # index -> (setup name, "UP"/"DOWN"/"-")
    events: list[MarketEvent]
    difficulty: str = "medium"

    @property
    def summary(self) -> str:
        parts = []
        for index, (setup, direction) in self.setups.items():
            arrow = {"UP": " ▲", "DOWN": " ▼"}.get(direction, "")
            parts.append(f"{index} {setup.replace('_', ' ')}{arrow}")
        return " · ".join(parts)


# Option pricing -------------------------------------------------------------


def _norm_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs_price(spot: float, strike: float, years: float, iv: float, option_type: str) -> float:
    years = max(years, 1e-6)
    d1 = (math.log(spot / strike) + (RISK_FREE_RATE + iv * iv / 2) * years) / (iv * math.sqrt(years))
    d2 = d1 - iv * math.sqrt(years)
    discount = math.exp(-RISK_FREE_RATE * years)
    if option_type == "CE":
        return spot * _norm_cdf(d1) - strike * discount * _norm_cdf(d2)
    return strike * discount * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def _tick(value: float, up: bool) -> float:
    ticks = value / 0.05
    ticks = math.ceil(ticks - 1e-9) if up else math.floor(ticks + 1e-9)
    return round(max(ticks, 1) * 0.05, 2)


def quote_prices(mid: float, spread_pct: float = 0.004, min_spread: float = 0.10) -> tuple[float, float]:
    spread = max(min_spread, mid * spread_pct)
    return _tick(mid - spread / 2, up=False), _tick(mid + spread / 2, up=True)


@dataclass(frozen=True)
class _Pricer:
    expiry: date
    iv: float
    market_date: date
    spread_pct: float = 0.004
    min_spread: float = 0.10

    def years_left(self, minute: int) -> float:
        # Calendar days to expiry plus the part of today still to trade.
        days = (self.expiry - self.market_date).days + (SESSION_MINUTES - minute) / SESSION_MINUTES
        return max(days, 0.02) / 365

    def mid(self, spot: float, strike: float, option_type: str, minute: int) -> float:
        return bs_price(spot, strike, self.years_left(minute), self.iv, option_type)

    def bid_ask(self, spot: float, strike: float, option_type: str, minute: int) -> tuple[float, float]:
        return quote_prices(self.mid(spot, strike, option_type, minute), self.spread_pct, self.min_spread)

    def spot_for_bid(self, target_bid: float, strike: float, option_type: str, minute: int, guess: float) -> float:
        """Index level at which the option's bid reaches ``target_bid`` (bisection)."""
        lo, hi = guess * 0.9, guess * 1.1
        rising = option_type == "CE"  # call premium rises with spot, put premium falls
        for _ in range(60):
            mid_spot = (lo + hi) / 2
            bid, _ask = self.bid_ask(mid_spot, strike, option_type, minute)
            if (bid < target_bid) == rising:
                lo = mid_spot
            else:
                hi = mid_spot
        return (lo + hi) / 2


# Index paths ------------------------------------------------------------------


def _walk_inside(rng: random.Random, start: float, low: float, high: float, minutes: int, step: float) -> list[float]:
    """Mean-reverting walk that never leaves (low, high)."""
    centre = (low + high) / 2
    prices, price = [], start
    for _ in range(minutes):
        price += rng.gauss(0, step) + (centre - price) * 0.08
        price = min(max(price, low), high)
        prices.append(price)
    return prices


def _ramp(rng: random.Random, start: float, end: float, minutes: int, step: float, noise_mult: float = 0.6) -> list[float]:
    """Move from start to end over ``minutes`` with noise; finish exactly at ``end``."""
    prices = []
    for i in range(1, minutes + 1):
        base = start + (end - start) * i / minutes
        noise = rng.gauss(0, step * noise_mult) if i < minutes else 0
        prices.append(base + noise)
    return prices


def _add_fakeouts(
    rng: random.Random, path: list[float], first_minute: int, end_minute: int,
    low: float, high: float, spot: float, count: int,
) -> None:
    """Spike beyond the opening range inside a candle, closing back inside.

    The strategy only acts on a candle's close, so these wicks never trigger an entry,
    but they look like breakouts while the candle is forming.
    """
    candles = [m for m in range(first_minute, end_minute - CANDLE_MINUTES + 1, CANDLE_MINUTES)]
    for candle_start in rng.sample(candles, min(count, len(candles))):
        wick = candle_start + rng.randint(1, CANDLE_MINUTES - 2)  # never the candle's closing minute
        edge = high if rng.random() < 0.5 else low
        side = 1 if edge == high else -1
        path[wick] = edge + side * spot * rng.uniform(0.0003, 0.0009)


def _index_path(
    rng: random.Random,
    setup: str,
    direction: int,
    spot: float,
    pricer: _Pricer,
    strikes: list[float],
    stop_pct: float,
    target_pct: float,
    style: Difficulty = DIFFICULTIES["medium"],
) -> list[float]:
    step = spot * 0.00018 * style.step_mult
    noise = style.ramp_noise
    half_width = spot * rng.uniform(0.0012, 0.0022)
    low, high = spot - half_width, spot + half_width

    # 09:15–09:30: the opening range. Touch both edges so they set the range exactly.
    path = _walk_inside(rng, spot, low, high, OPENING_RANGE_MINUTES, step * 1.6)
    path[rng.randrange(0, 5)] = high
    path[rng.randrange(5, 10)] = low
    inside_low, inside_high = low + half_width * 0.1, high - half_width * 0.1

    if setup == "no_breakout":
        path += _walk_inside(rng, path[-1], inside_low, inside_high, SESSION_MINUTES - len(path), step)
        if style.fakeouts:
            _add_fakeouts(rng, path, OPENING_RANGE_MINUTES, len(path), low, high, spot, style.fakeouts + 1)
        return path

    if setup == "late_breakout":
        breakout_start = rng.choice(range(14 * 60 + 35, 15 * 60 + 5, CANDLE_MINUTES))
    else:
        breakout_start = rng.choice(range(9 * 60 + 30, 12 * 60 + 31, CANDLE_MINUTES))
    breakout_minute = breakout_start - (9 * 60 + 15)  # minutes since 09:15

    path += _walk_inside(rng, path[-1], inside_low, inside_high, breakout_minute - len(path), step)
    if style.fakeouts:
        _add_fakeouts(rng, path, OPENING_RANGE_MINUTES, len(path), low, high, spot, style.fakeouts)

    # The breakout candle: close clearly beyond the range edge.
    edge = high if direction > 0 else low
    beyond = edge + direction * spot * rng.uniform(0.0006, 0.0012)
    path += _ramp(rng, path[-1], beyond, CANDLE_MINUTES, step, noise)
    entry_minute = len(path)  # the candle closes here; the engine enters at this minute's quotes

    if setup == "late_breakout":
        path += _ramp(rng, path[-1], beyond + direction * spot * 0.002, SESSION_MINUTES - len(path), step, noise)
        return path

    option_type = "CE" if direction > 0 else "PE"
    strike = min(strikes, key=lambda value: abs(value - beyond))
    _bid, entry_ask = pricer.bid_ask(beyond, strike, option_type, entry_minute - 1)

    if setup == "breakout_target":
        if style.shakeouts:
            # Dip about halfway to the stop first, then run to the target.
            dip = rng.randint(4, 10)
            level = pricer.spot_for_bid(entry_ask * (1 - stop_pct * 0.5), strike, option_type, entry_minute + dip, beyond)
            path += _ramp(rng, path[-1], level, dip, step, noise)
        minutes = rng.randint(15, 45)
        level = pricer.spot_for_bid(entry_ask * (1 + target_pct) * 1.06, strike, option_type, entry_minute + minutes, beyond)
        path += _ramp(rng, path[-1], level, minutes, step, noise)
        path += _walk_inside(rng, path[-1], level - spot * 0.004, level + spot * 0.004, SESSION_MINUTES - len(path), step)
    elif setup == "false_breakout_stop":
        if style.shakeouts:
            # Move the right way first (well short of the target), then reverse.
            rally = rng.randint(4, 10)
            level = pricer.spot_for_bid(entry_ask * (1 + target_pct * 0.4), strike, option_type, entry_minute + rally, beyond)
            path += _ramp(rng, path[-1], level, rally, step, noise)
        minutes = rng.randint(8, 30)
        level = pricer.spot_for_bid(entry_ask * (1 - stop_pct) * 0.94, strike, option_type, len(path) + minutes, path[-1])
        path += _ramp(rng, path[-1], level, minutes, step, noise)
        path += _walk_inside(rng, path[-1], level - spot * 0.004, level + spot * 0.004, SESSION_MINUTES - len(path), step)
    else:  # breakout_square_off: hold the premium near entry so neither stop nor target is reached
        entry_mid = (entry_ask + _bid) / 2
        for minute in range(len(path), SESSION_MINUTES):
            target_mid = entry_mid * rng.uniform(0.97, 1.08)
            level = pricer.spot_for_bid(target_mid, strike, option_type, minute, path[-1])
            path.append(level + rng.gauss(0, step * 0.3))
    return path


# Day generation -------------------------------------------------------------------


def _random_trading_day(rng: random.Random) -> date:
    day = date(2025, 1, 1) + timedelta(days=rng.randrange(0, 365))
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def generate_day(
    seed: int | None = None,
    setups: dict[str, str] | None = None,
    stop_pct: float = 0.20,
    target_pct: float = 0.30,
    strikes_each_side: int = 3,
    difficulty: str = "medium",
) -> GeneratedDay:
    """Build one random trading day.

    ``setups`` can force a setup per index ({"NIFTY": "false_breakout_stop"}); any index
    not named gets a random setup and direction. ``difficulty`` is "medium" or "hard".
    """
    if difficulty not in DIFFICULTIES:
        raise ValueError(f"unknown difficulty {difficulty!r}; choose from {', '.join(DIFFICULTIES)}")
    style = DIFFICULTIES[difficulty]
    seed = seed if seed is not None else random.SystemRandom().randrange(1, 10**9)
    rng = random.Random(seed)
    market_date = _random_trading_day(rng)
    expiry = market_date + timedelta(days=rng.randint(1, 6))

    chosen: dict[str, tuple[str, str]] = {}
    minute_prices: dict[str, list[float]] = {}
    chains: dict[str, tuple[_Pricer, list[float]]] = {}
    for spec in INDICES:
        setup = (setups or {}).get(spec.name) or rng.choice(list(SETUPS))
        if setup not in SETUPS:
            raise ValueError(f"unknown setup {setup!r}; choose from {', '.join(SETUPS)}")
        direction = rng.choice((1, -1))
        spot = round(rng.uniform(*spec.spot_range), 2)
        atm = round(spot / spec.strike_step) * spec.strike_step
        strikes = [atm + spec.strike_step * k for k in range(-strikes_each_side, strikes_each_side + 1)]
        pricer = _Pricer(
            expiry=expiry, iv=rng.uniform(*spec.iv_range), market_date=market_date,
            spread_pct=style.spread_pct, min_spread=style.min_spread,
        )
        minute_prices[spec.name] = _index_path(rng, setup, direction, spot, pricer, strikes, stop_pct, target_pct, style)
        chains[spec.name] = (pricer, strikes)
        chosen[spec.name] = (setup, "-" if setup == "no_breakout" else ("UP" if direction > 0 else "DOWN"))

    events: list[MarketEvent] = []
    session_open = datetime.combine(market_date, SESSION_START, tzinfo=IST)
    for minute in range(SESSION_MINUTES):
        if minute and minute % CANDLE_MINUTES == 0:
            # An unchanged index price exactly on the candle boundary closes the candle
            # on time; the option quotes the engine then enters at are two seconds old.
            boundary = (session_open + timedelta(minutes=minute)).isoformat()
            for spec in INDICES:
                previous = round(minute_prices[spec.name][minute - 1], 2)
                events.append(IndexQuote(timestamp=boundary, index_name=spec.name, price=previous))
        # Each minute's prices are stamped at hh:mm:58.
        moment = (session_open + timedelta(minutes=minute, seconds=58)).isoformat()
        for spec in INDICES:
            price = round(minute_prices[spec.name][minute], 2)
            events.append(IndexQuote(timestamp=moment, index_name=spec.name, price=price))
            pricer, strikes = chains[spec.name]
            for strike in strikes:
                for option_type in ("CE", "PE"):
                    mid = pricer.mid(price, strike, option_type, minute)
                    bid, ask = quote_prices(mid, style.spread_pct, style.min_spread)
                    events.append(
                        OptionQuoteData(
                            timestamp=moment,
                            index_name=spec.name,
                            expiry=expiry.isoformat(),
                            strike=float(strike),
                            option_type=option_type,
                            bid=bid,
                            ask=ask,
                            last_price=round(mid, 2),
                        )
                    )
    # One last index price at the bell closes the 15:25 candle.
    close = (session_open + timedelta(minutes=SESSION_MINUTES)).isoformat()
    for spec in INDICES:
        events.append(IndexQuote(timestamp=close, index_name=spec.name, price=round(minute_prices[spec.name][-1], 2)))
    return GeneratedDay(seed=seed, market_date=market_date, setups=chosen, events=events, difficulty=difficulty)
