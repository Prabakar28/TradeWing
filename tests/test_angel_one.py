from datetime import date

from app.angel_one import AngelOneLiveMarketDataProvider, Instrument, normalize_instrument, parse_expiry, parse_strike
from app.config import Settings


def test_instrument_master_values_are_normalized():
    item = normalize_instrument(
        {
            "token": "123",
            "symbol": "NIFTY30DEC26CE",
            "name": "NIFTY",
            "exch_seg": "NFO",
            "instrumenttype": "OPTIDX",
            "expiry": "30DEC2026",
            "strike": "2300000",
        }
    )
    assert item.token == "123"
    assert item.expiry == date(2026, 12, 30)
    assert item.strike == 23000
    assert item.option_type == "CE"
    assert parse_expiry("2026-12-30") == date(2026, 12, 30)
    assert parse_strike("23000") == 23000


def test_live_feed_turns_ticks_into_completed_candles_without_network():
    settings = Settings(market_data_provider="angel_one")
    provider = AngelOneLiveMarketDataProvider(settings)
    provider._token_to_instrument = {
        "26000": Instrument("26000", "NIFTY", "NIFTY", "NSE", ""),
    }
    emitted = []
    provider.subscribe(emitted.append)

    provider._on_data({"token": "26000", "last_traded_price": 2300000, "exchange_timestamp": 1790000000000})
    provider._on_data({"token": "26000", "last_traded_price": 2301000, "exchange_timestamp": 1790000060000})
    provider._on_data({"token": "26000", "last_traded_price": 2302000, "exchange_timestamp": 1790000120000})

    assert len(emitted) == 1
    assert emitted[0].candles[0].index_name == "NIFTY"
    assert emitted[0].candles[0].open == 23000
    assert emitted[0].candles[0].high == 23010
    assert emitted[0].candles[0].close == 23010
    assert emitted[0].timestamp.endswith("19:45:20+05:30")
