from datetime import date

from app.angel_one import AngelOneLiveMarketDataProvider, Instrument, normalize_instrument, parse_expiry, parse_strike
from app.config import Settings
from app.interfaces import IndexQuote, OptionQuoteData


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


def test_live_feed_emits_index_and_option_prices_without_network():
    settings = Settings(market_data_provider="angel_one")
    provider = AngelOneLiveMarketDataProvider(settings)
    provider._token_to_instrument = {
        "26000": Instrument("26000", "NIFTY", "NIFTY", "NSE", ""),
        "40000": Instrument("40000", "NIFTY08JAN2623000CE", "NIFTY", "NFO", "OPTIDX", date(2026, 1, 8), 23000, "CE"),
    }
    provider._index_tokens = {"NIFTY": "26000"}
    emitted = []
    provider.subscribe(emitted.append)

    provider._on_data({"token": "26000", "last_traded_price": 2300000, "exchange_timestamp": 1790000000000})
    provider._on_data({"token": "40000", "last_traded_price": 12550, "exchange_timestamp": 1790000001000})

    assert isinstance(emitted[0], IndexQuote)
    assert (emitted[0].index_name, emitted[0].price) == ("NIFTY", 23000)
    assert emitted[0].timestamp.endswith("19:43:20+05:30")
    assert isinstance(emitted[1], OptionQuoteData)
    assert (emitted[1].strike, emitted[1].option_type, emitted[1].last_price) == (23000, "CE", 125.5)
