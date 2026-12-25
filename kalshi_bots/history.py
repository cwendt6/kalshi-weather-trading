"""Download settled weather markets and their hourly quotes. Needs no API key.

Kalshi keeps roughly the last six weeks on the live endpoints and moves older
markets to /historical, which has no event-level candles and drops the
`_dollars`/`_fp` suffixes. Both shapes are handled here.
"""
from __future__ import annotations

import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx

from .cities import CITIES
from .client import KalshiClient
from .markets import Market, ticker_date


@dataclass(frozen=True)
class Candle:
    ts: int  # end of the hour, unix seconds
    bid: float
    ask: float
    trade_low: float | None
    trade_high: float | None
    volume: float


def _f(d: dict | None, k: str) -> float | None:
    v = (d or {}).get(f"{k}_dollars", (d or {}).get(k))
    return None if v is None else float(v)


def parse_candle(c: dict) -> Candle:
    bid, ask = _f(c.get("yes_bid"), "close"), _f(c.get("yes_ask"), "close")
    return Candle(c["end_period_ts"], 0.0 if bid is None else bid, 1.0 if ask is None else ask,
                  _f(c.get("price"), "low"), _f(c.get("price"), "high"),
                  float(c.get("volume_fp", c.get("volume")) or 0))


def all_series() -> list[str]:
    return [s for c in CITIES.values() for s in (c.high_series, c.low_series)]


def download_markets(client: KalshiClient, start: date, path: Path) -> list[dict]:
    """Every settled market of the weather series since `start`, live and archived."""
    seen: dict[str, dict] = {}
    for s in all_series():
        for endpoint, extra in (("/markets", {"status": "settled"}), ("/historical/markets", {})):
            for m in client.pages(endpoint, "markets", series_ticker=s, **extra):
                d = ticker_date(m["ticker"])
                if d is None:
                    continue
                if d < start:
                    break
                seen[m["ticker"]] = {**m, "series": s}
        print(f"  {s}: {len(seen)} markets so far", flush=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(m) for m in seen.values()) + "\n")
    return list(seen.values())


def download_candles(client: KalshiClient, markets: list[dict], path: Path,
                     workers: int = 8) -> None:
    """Hourly quotes, appended as they arrive so an interrupted run can resume."""
    done = set()
    if path.exists():
        done = {json.loads(ln)["ticker"] for ln in path.open()}
    cutoff = client.request("GET", "/historical/cutoff")["market_settled_ts"]
    cutoff = datetime.fromisoformat(cutoff.replace("Z", "+00:00"))

    events: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for m in markets:
        if m["ticker"] not in done:
            events[(m["series"], m["event_ticker"])].append(m)

    def ts(s: str) -> datetime:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))

    def one(item) -> list[dict]:
        (series, event), ms = item
        t0 = int(min(ts(m["open_time"]) for m in ms).timestamp())
        t1 = int(max(ts(m["close_time"]) for m in ms).timestamp())
        q = {"start_ts": t0, "end_ts": t1, "period_interval": 60}
        got: dict[str, list] = {}
        if ts(ms[0]["close_time"]) > cutoff - timedelta(days=2):
            d = client.request("GET", f"/series/{series}/events/{event}/candlesticks", params=q)
            got = dict(zip(d.get("market_tickers") or [], d.get("market_candlesticks") or []))
        for m in ms:
            if not got.get(m["ticker"]):
                try:
                    d = client.request("GET", f"/historical/markets/{m['ticker']}/candlesticks",
                                       params=q)
                except httpx.HTTPStatusError as e:
                    if e.response.status_code != 404:
                        raise
                    d = {}  # never traded, or still on the live side of the cutoff
                got[m["ticker"]] = d.get("candlesticks") or []
        return [{"ticker": t, "candles": [list(vars(parse_candle(c)).values()) for c in cs]}
                for t, cs in got.items()]

    order = sorted(events.items(), key=lambda kv: ticker_date(kv[0][1]) or date.min, reverse=True)
    with path.open("a") as f, ThreadPoolExecutor(workers) as ex:
        for rows in ex.map(one, order):
            for r in rows:
                f.write(json.dumps(r) + "\n")
            f.flush()


def load(markets_path: Path, candles_path: Path) -> tuple[list[tuple[str, Market]],
                                                          dict[str, list[Candle]]]:
    markets = [(d["series"], Market.from_api(d)) for d in map(json.loads, markets_path.open())]
    candles = {d["ticker"]: [Candle(*c) for c in d["candles"]]
               for d in map(json.loads, candles_path.open())}
    return markets, candles
