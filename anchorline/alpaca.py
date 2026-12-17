"""Thin Alpaca REST client (paper trading only).

Refuses to start unless the trading URL is the paper endpoint. GETs retry on transient errors;
order submission never auto-retries here: callers look the order up by client_order_id first,
which makes every order idempotent.
"""
from __future__ import annotations

import random
import time
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from .settings import settings
from .timeutil import UTC, iso

PAPER_HOST = "paper-api.alpaca.markets"


class AlpacaError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"Alpaca {status}: {body[:300]}")
        self.status = status
        self.body = body


class Alpaca:
    def __init__(self) -> None:
        s = settings()
        if PAPER_HOST not in s.alpaca_trading_url:
            raise RuntimeError("Refusing to run: ALPACA_TRADING_URL is not the paper-trading endpoint.")
        if not s.alpaca_key or not s.alpaca_secret:
            raise RuntimeError("Alpaca keys are missing (ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY).")
        self.t = s.alpaca_trading_url.rstrip("/")
        self.d = s.alpaca_data_url.rstrip("/")
        self.live_feed = s.live_feed
        self.history_feed = s.history_feed
        self.c = httpx.Client(timeout=15, headers={
            "APCA-API-KEY-ID": s.alpaca_key, "APCA-API-SECRET-KEY": s.alpaca_secret})

    # ---- transport ----
    def _req(self, method: str, url: str, retry: bool = True, **kw) -> Any:
        attempts = 3 if (retry and method in ("GET", "DELETE")) else 1
        last: Exception | None = None
        for i in range(attempts):
            try:
                r = self.c.request(method, url, **kw)
            except httpx.TransportError as e:
                last = AlpacaError(0, str(e))
            else:
                if r.status_code in (429, 500, 502, 503, 504):
                    last = AlpacaError(r.status_code, r.text)
                elif r.status_code >= 400:
                    raise AlpacaError(r.status_code, r.text)
                else:
                    return r.json() if r.content else None
            if i < attempts - 1:
                time.sleep(2 ** i + random.random() * 0.5)
        raise last  # type: ignore[misc]

    # ---- account ----
    def account(self) -> dict:
        return self._req("GET", f"{self.t}/v2/account")

    def account_config(self) -> dict:
        return self._req("GET", f"{self.t}/v2/account/configurations")

    def set_account_config(self, values: dict) -> dict:
        return self._req("PATCH", f"{self.t}/v2/account/configurations", json=values)

    def clock(self) -> dict:
        return self._req("GET", f"{self.t}/v2/clock")

    def calendar(self, start: date, end: date) -> list[date]:
        data = self._req("GET", f"{self.t}/v2/calendar", params={"start": start.isoformat(), "end": end.isoformat()})
        return [date.fromisoformat(x["date"]) for x in data]

    def close_time(self, d: date) -> str | None:
        """Market close for a day as HH:MM US Eastern (e.g. '13:00' on an early-close day); None if closed."""
        data = self._req("GET", f"{self.t}/v2/calendar", params={"start": d.isoformat(), "end": d.isoformat()})
        return data[0]["close"][:5] if data else None

    def asset(self, symbol: str) -> dict | None:
        try:
            return self._req("GET", f"{self.t}/v2/assets/{symbol}")
        except AlpacaError as e:
            if e.status in (404, 422):
                return None
            raise

    # ---- positions & orders ----
    def positions(self) -> list[dict]:
        return self._req("GET", f"{self.t}/v2/positions")

    def orders(self, status: str = "open", symbols: list[str] | None = None, after: str | None = None,
               nested: bool = False, limit: int = 200) -> list[dict]:
        params: dict[str, Any] = {"status": status, "limit": limit, "nested": str(nested).lower(), "direction": "desc"}
        if symbols:
            params["symbols"] = ",".join(symbols)
        if after:
            params["after"] = after
        return self._req("GET", f"{self.t}/v2/orders", params=params)

    def order(self, order_id: str, nested: bool = True) -> dict:
        return self._req("GET", f"{self.t}/v2/orders/{order_id}", params={"nested": str(nested).lower()})

    def order_by_client_id(self, client_order_id: str) -> dict | None:
        try:
            return self._req("GET", f"{self.t}/v2/orders:by_client_order_id",
                             params={"client_order_id": client_order_id})
        except AlpacaError as e:
            if e.status == 404:
                return None
            raise

    def submit_bracket_buy(self, symbol: str, qty: int, limit_px: float, stop_px: float, target_px: float,
                           client_order_id: str) -> dict:
        body = {
            "symbol": symbol, "qty": str(qty), "side": "buy", "type": "limit",
            # GTC so the protective stop/target legs survive overnight; stale entries are cancelled by us.
            "time_in_force": "gtc", "limit_price": f"{limit_px:.2f}",
            "order_class": "bracket",
            "take_profit": {"limit_price": f"{target_px:.2f}"},
            "stop_loss": {"stop_price": f"{stop_px:.2f}"},
            "client_order_id": client_order_id,
        }
        return self._req("POST", f"{self.t}/v2/orders", retry=False, json=body)

    def cancel_order(self, order_id: str) -> None:
        try:
            self._req("DELETE", f"{self.t}/v2/orders/{order_id}")
        except AlpacaError as e:
            if e.status not in (404, 422):  # already filled/cancelled
                raise

    def close_position(self, symbol: str) -> dict | None:
        return self._req("DELETE", f"{self.t}/v2/positions/{symbol}", retry=False)

    # ---- market data ----
    def snapshots(self, symbols: list[str]) -> dict[str, dict]:
        if not symbols:
            return {}
        return self._req("GET", f"{self.d}/v2/stocks/snapshots",
                         params={"symbols": ",".join(symbols), "feed": self.live_feed}) or {}

    def daily_bars(self, symbol: str, days: int = 35) -> list[dict]:
        """Completed daily bars before today (SIP history is allowed on the free plan if >15 min old)."""
        end = datetime.now(UTC) - timedelta(minutes=20)
        start = end - timedelta(days=days)
        params = {"symbols": symbol, "timeframe": "1Day", "start": iso(start), "end": iso(end),
                  "adjustment": "raw", "feed": self.history_feed, "limit": 1000}
        try:
            data = self._req("GET", f"{self.d}/v2/stocks/bars", params=params)
        except AlpacaError as e:
            if e.status in (403, 422) and self.history_feed != "iex":
                params["feed"] = "iex"
                data = self._req("GET", f"{self.d}/v2/stocks/bars", params=params)
            else:
                raise
        return (data.get("bars") or {}).get(symbol, [])

    def daily_bars_many(self, symbols: list[str], days: int = 35) -> dict[str, list[dict]]:
        """Completed daily bars for several symbols in one request; same window and feed rules as daily_bars()."""
        if not symbols:
            return {}
        end = datetime.now(UTC) - timedelta(minutes=20)
        start = end - timedelta(days=days)
        params = {"symbols": ",".join(symbols), "timeframe": "1Day", "start": iso(start), "end": iso(end),
                  "adjustment": "raw", "feed": self.history_feed, "limit": 10000}
        try:
            data = self._req("GET", f"{self.d}/v2/stocks/bars", params=params)
        except AlpacaError as e:
            if e.status in (403, 422) and self.history_feed != "iex":
                params["feed"] = "iex"
                data = self._req("GET", f"{self.d}/v2/stocks/bars", params=params)
            else:
                raise
        return data.get("bars") or {}

    def intraday_bars(self, symbol: str, start: datetime, end: datetime, timeframe: str = "5Min") -> list[dict]:
        params = {"symbols": symbol, "timeframe": timeframe, "start": iso(start), "end": iso(end),
                  "adjustment": "raw", "feed": self.live_feed, "limit": 10000}
        data = self._req("GET", f"{self.d}/v2/stocks/bars", params=params)
        return (data.get("bars") or {}).get(symbol, [])

    def news(self, start: datetime, page_token: str | None = None, limit: int = 50) -> dict:
        params: dict[str, Any] = {"start": iso(start), "sort": "asc", "limit": limit, "include_content": "true"}
        if page_token:
            params["page_token"] = page_token
        return self._req("GET", f"{self.d}/v1beta1/news", params=params)

    def news_for_symbol(self, symbol: str, start: datetime, limit: int = 20) -> list[dict]:
        params = {"symbols": symbol, "start": iso(start), "sort": "desc", "limit": limit}
        return (self._req("GET", f"{self.d}/v1beta1/news", params=params) or {}).get("news", [])
