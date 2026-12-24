"""The Live feed tab without an Upstox login: index candles still work, option prices do not."""
from datetime import date

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import Settings
from app.feed_api import feed_router
from app.feed_check import UpstoxPublicSource, UpstoxSource
from app.history.upstox import UpstoxClient

TODAY = date.today().isoformat()


def client_for(token, requests):
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if "/intraday/" in path:
            data = {"candles": [
                [f"{TODAY}T15:31:00+05:30", 99, 99, 99, 99, 0, 0],  # after the close: ignored
                [f"{TODAY}T09:16:00+05:30", 101, 103, 100, 102, 0, 0],
                [f"{TODAY}T09:15:00+05:30", 100, 102, 99, 101, 0, 0],
            ]}
        elif "/days/1/" in path:
            data = {"candles": [["2026-01-02T00:00:00+05:30", 1, 1, 1, 90, 0, 0], ["2026-01-01T00:00:00+05:30", 1, 1, 1, 80, 0, 0]]}
        elif path == "/v3/market-quote/ltp":
            data = {"NSE_INDEX:Nifty 50": {"last_price": 105.0, "cp": 90.0}}
        else:
            return httpx.Response(401, json={"status": "error", "errors": [{"message": "login"}]})
        return httpx.Response(200, json={"status": "success", "data": data})

    return UpstoxClient(token, http=httpx.Client(base_url="https://api.upstox.com", transport=httpx.MockTransport(handler)))


def test_prices_without_login_then_login_is_picked_up():
    UpstoxPublicSource._previous.clear()
    requests, logged_in = [], []

    def factory(settings):
        return UpstoxSource(client_for("token", requests)) if logged_in else UpstoxPublicSource(client_for(None, requests))

    app = FastAPI()
    app.include_router(feed_router(Settings(), {"upstox": factory}))
    web = TestClient(app)

    body = web.get("/api/feed/check", params={"source": "upstox", "interval": 1}).json()
    assert body["delayed"] is True and body["source_name"] == "Upstox (no login)"
    assert body["quote"] == {"price": 102, "previous_close": 90}
    assert len(body["candles"]) == 2 and body["options"] is None and "login" in body["options_error"]
    assert all("authorization" not in r.headers for r in requests)

    logged_in.append(True)
    quote = web.get("/api/feed/quote", params={"source": "upstox"}).json()
    assert quote["price"] == 105 and quote["delayed"] is False
    assert requests[-1].headers["authorization"] == "Bearer token"
    UpstoxPublicSource._previous.clear()
