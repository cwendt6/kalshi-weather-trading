"""Kalshi REST client for the 2026 API (V2 orders, fixed-point dollar strings).

Market data needs no key. Orders are refused unless the client was built with
allow_orders=True, and against production also needs KALSHI_LIVE=yes-real-money.
"""
from __future__ import annotations

import base64
import os
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx

from .markets import Book, Market

HOSTS = {
    "prod": "https://external-api.kalshi.com",
    "demo": "https://external-api.demo.kalshi.co",
}
PREFIX = "/trade-api/v2"


class OrdersDisabledError(RuntimeError):
    pass


class Throttle:
    def __init__(self, per_second: float):
        self.gap, self.next, self.lock = 1 / per_second, 0.0, threading.Lock()

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next)
            self.next = at + self.gap
        time.sleep(max(0.0, at - now))

    def pause(self, seconds: float) -> None:
        """Hold every thread back after a rate-limit reply, not just the one that got it."""
        with self.lock:
            self.next = max(self.next, time.monotonic() + seconds)


class KalshiClient:
    def __init__(self, env: str = "demo", *, allow_orders: bool = False,
                 per_second: float = 15, transport: httpx.BaseTransport | None = None):
        if env not in HOSTS:
            raise ValueError(f"env must be one of {sorted(HOSTS)}")
        if allow_orders and env == "prod" and os.environ.get("KALSHI_LIVE") != "yes-real-money":
            raise OrdersDisabledError("production orders need KALSHI_LIVE=yes-real-money")
        self.env, self.allow_orders = env, allow_orders
        self.http = httpx.Client(base_url=HOSTS[env], timeout=30, transport=transport)
        self.throttle = Throttle(per_second)
        self._key = None

    # -- auth -----------------------------------------------------------------
    def _headers(self, method: str, path: str) -> dict[str, str]:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        if self._key is None:
            key_id = os.environ.get("KALSHI_API_KEY_ID")
            key_path = os.environ.get("KALSHI_PRIVATE_KEY_PATH")
            if not key_id or not key_path:
                raise RuntimeError("set KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY_PATH")
            pem = Path(key_path).expanduser().read_bytes()
            self._key = (key_id, serialization.load_pem_private_key(pem, password=None))
        key_id, key = self._key
        ts = str(int(time.time() * 1000))
        sig = key.sign(f"{ts}{method}{path}".encode(),
                       padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                   salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()}

    def request(self, method: str, path: str, *, auth: bool = False, params: dict | None = None,
                body: dict | None = None) -> dict:
        full = PREFIX + path
        # A POST that timed out may have reached the exchange, so only GETs are retried.
        deadline = time.monotonic() + (90 if method == "GET" else 0)
        wait = 1.0
        while True:
            self.throttle.wait()
            last = time.monotonic() >= deadline
            try:
                r = self.http.request(method, full, params=params, json=body,
                                      headers=self._headers(method, full) if auth else None)
            except httpx.TransportError:
                if last:
                    raise
                time.sleep(wait)
                wait = min(10, wait * 2)
                continue
            if r.status_code == 429 and not last:
                self.throttle.pause(self._refill_time(r))
                continue
            if r.status_code >= 500 and not last:
                time.sleep(wait)
                wait = min(10, wait * 2)
                continue
            if r.status_code >= 400:
                raise httpx.HTTPStatusError(f"{r.status_code} {method} {path}: {r.text[:300]}",
                                            request=r.request, response=r)
            return r.json()

    @staticmethod
    def _refill_time(r: httpx.Response) -> float:
        """Seconds until the token bucket covers this request, from Kalshi's own headers.

        Without a key the bucket is shared by everyone on the same IP address.
        """
        try:
            h = {k: float(r.headers[f"x-ratelimit-{k}"])
                 for k in ("cost", "limit", "remaining", "reset")}
            rate = (h["limit"] - h["remaining"]) / h["reset"]
            return max(0.1, (h["cost"] - h["remaining"]) / rate) + 0.1
        except (KeyError, ValueError, ZeroDivisionError):
            return 1.0

    # -- market data ----------------------------------------------------------
    def pages(self, path: str, key: str, **params) -> Iterator[dict]:
        cursor = None
        while True:
            d = self.request("GET", path, params={"limit": 1000, **params,
                                                  **({"cursor": cursor} if cursor else {})})
            yield from d.get(key) or []
            cursor = d.get("cursor")
            if not cursor:
                return

    def markets(self, **params) -> list[Market]:
        return [Market.from_api(m) for m in self.pages("/markets", "markets", **params)]

    def events(self, **params) -> Iterator[dict]:
        return self.pages("/events", "events", **{"limit": 200, "with_nested_markets": "true",
                                                  **params})

    def series(self, ticker: str) -> dict:
        return self.request("GET", f"/series/{ticker}")["series"]

    def book(self, ticker: str) -> Book:
        return Book.from_api(self.request("GET", f"/markets/{ticker}/orderbook"))

    # -- account --------------------------------------------------------------
    def balance(self) -> float:
        d = self.request("GET", "/portfolio/balance", auth=True)
        return float(d["balance_dollars"]) if "balance_dollars" in d else d["balance"] / 100

    def positions(self) -> dict[str, float]:
        """Contracts held per ticker; negative means NO."""
        out, cursor = {}, None
        while True:
            d = self.request("GET", "/portfolio/positions", auth=True,
                             params={"limit": 1000, **({"cursor": cursor} if cursor else {})})
            for p in d.get("market_positions") or []:
                if float(p["position_fp"]):
                    out[p["ticker"]] = float(p["position_fp"])
            cursor = d.get("cursor")
            if not cursor:
                return out

    def place(self, ticker: str, side: str, price: float, count: int, *,
              tif: str = "immediate_or_cancel", post_only: bool = False,
              client_order_id: str | None = None) -> dict:
        """Buy `count` YES or NO contracts at `price` dollars per contract of that side."""
        if not self.allow_orders:
            raise OrdersDisabledError("this client is read-only")
        if side not in ("yes", "no") or not 0 < price < 1 or count < 1:
            raise ValueError(f"bad order: {side} {count} @ {price}")
        # V2 quotes the YES leg only: buying NO at p is selling YES at 1 - p.
        body = {
            "ticker": ticker,
            "side": "bid" if side == "yes" else "ask",
            "price": f"{price if side == 'yes' else 1 - price:.4f}",
            "count": f"{count}.00",
            "time_in_force": tif,
            "self_trade_prevention_type": "taker_at_cross",
            "client_order_id": client_order_id or str(uuid.uuid4()),
        }
        if post_only:
            body["post_only"] = True
        return self.request("POST", "/portfolio/events/orders", auth=True, body=body)

    def cancel(self, order_id: str, ticker: str) -> dict:
        if not self.allow_orders:
            raise OrdersDisabledError("this client is read-only")
        return self.request("DELETE", f"/portfolio/events/orders/{order_id}", auth=True,
                            params={"market_ticker": ticker})
