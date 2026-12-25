"""Market data types and parsing of Kalshi's fixed-point string fields."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime

_DATE = re.compile(r"-(\d{2})([A-Z]{3})(\d{2})(?:-|$)")
_MONTHS = {m: i for i, m in enumerate(
    "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}


def num(v) -> float | None:
    return None if v in (None, "") else float(v)


def ticker_date(ticker: str) -> date | None:
    m = _DATE.search(ticker)
    if not m or m[2] not in _MONTHS:
        return None
    return date(2000 + int(m[1]), _MONTHS[m[2]], int(m[3]))


@dataclass(frozen=True)
class Market:
    ticker: str
    event_ticker: str
    status: str
    strike_type: str
    floor: float | None
    cap: float | None
    yes_bid: float
    yes_ask: float
    yes_bid_size: float
    yes_ask_size: float
    result: str
    expiration_value: str
    close_time: datetime | None
    rules: str = ""
    open_time: datetime | None = None
    volume: float = 0.0

    @classmethod
    def from_api(cls, d: dict) -> Market:
        def when(k):
            return datetime.fromisoformat(d[k].replace("Z", "+00:00")) if d.get(k) else None
        return cls(
            ticker=d["ticker"], event_ticker=d.get("event_ticker", ""), status=d.get("status", ""),
            strike_type=d.get("strike_type") or "", floor=num(d.get("floor_strike")),
            cap=num(d.get("cap_strike")),
            yes_bid=num(d.get("yes_bid_dollars")) or 0.0,
            yes_ask=num(d.get("yes_ask_dollars")) or 1.0,
            yes_bid_size=num(d.get("yes_bid_size_fp")) or 0.0,
            yes_ask_size=num(d.get("yes_ask_size_fp")) or 0.0,
            result=d.get("result") or "", expiration_value=str(d.get("expiration_value") or ""),
            close_time=when("close_time"), rules=d.get("rules_primary") or "",
            open_time=when("open_time"), volume=num(d.get("volume_fp")) or 0.0,
        )

    @property
    def degree_range(self) -> tuple[float, float] | None:
        """Continuous interval of true temperature that settles YES.

        Reported temperatures are whole degrees, so "39 or 40" is 38.5 to 40.5
        and "greater than 40" starts at 40.5.
        """
        inf = float("inf")
        if self.strike_type == "between" and self.floor is not None and self.cap is not None:
            return self.floor - 0.5, self.cap + 0.5
        if self.strike_type == "greater" and self.floor is not None:
            return self.floor + 0.5, inf
        if self.strike_type == "greater_or_equal" and self.floor is not None:
            return self.floor - 0.5, inf
        if self.strike_type == "less" and self.cap is not None:
            return -inf, self.cap - 0.5
        if self.strike_type == "less_or_equal" and self.cap is not None:
            return -inf, self.cap + 0.5
        return None


@dataclass(frozen=True)
class Level:
    price: float
    size: float


@dataclass(frozen=True)
class Book:
    """Bids only, best first. An ask on one side is a bid on the other."""
    yes_bids: tuple[Level, ...]
    no_bids: tuple[Level, ...]

    @classmethod
    def from_api(cls, d: dict) -> Book:
        ob = d.get("orderbook_fp") or {}

        def side(k):
            return tuple(sorted((Level(float(p), float(q)) for p, q in ob.get(k) or []),
                                key=lambda lv: -lv.price))
        return cls(side("yes_dollars"), side("no_dollars"))

    def asks(self, side: str) -> tuple[Level, ...]:
        opp = self.no_bids if side == "yes" else self.yes_bids
        return tuple(Level(round(1 - lv.price, 6), lv.size) for lv in opp)
