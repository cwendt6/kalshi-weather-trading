"""Arbitrage bot: events whose outcomes are mutually exclusive should price to $1.

Buy NO on every outcome: at most one can lose, so n contracts pay at least n - 1.
Buy YES on every outcome: exactly one pays, but only if the listed outcomes cover
everything, which Kalshi doesn't guarantee, so that needs `exhaustive=True`.

Legs are separate orders. If one leg misses, the rest is an ordinary open position.
"""
from __future__ import annotations

from dataclasses import dataclass

from .fees import order_fee
from .markets import Book


@dataclass(frozen=True)
class Arb:
    event_ticker: str
    side: str
    legs: tuple[tuple[str, float], ...]  # (ticker, limit price)
    count: int
    cost: float  # dollars, fees included
    payout: float  # guaranteed minimum
    profit: float


def _walk(asks, count: int) -> tuple[float, float] | None:
    """(total cost, worst price) to buy `count`, or None if the book is too thin."""
    left, cost = count, 0.0
    for lv in asks:
        take = min(left, lv.size)
        cost += take * lv.price
        left -= take
        if left <= 1e-9:
            return cost, lv.price
    return None


def find_arb(event_ticker: str, books: dict[str, Book], *, exhaustive: bool = False,
             multiplier: float = 1.0, max_count: int = 500, min_profit: float = 0.01,
             ) -> Arb | None:
    """Most profitable size of either basket, walking real depth and paying taker fees."""
    best = None
    n = len(books)
    if n < 2:
        return None
    for side in ("no", "yes") if exhaustive else ("no",):
        asks = {t: b.asks(side) for t, b in books.items()}
        if not all(asks.values()):
            continue
        depth = min(int(sum(lv.size for lv in a)) for a in asks.values())
        # Profit per contract only changes where a level runs out, so test those sizes.
        sizes = set()
        for a in asks.values():
            run = 0.0
            for lv in a:
                run += lv.size
                sizes.add(int(run))
        for c in sorted(s for s in sizes | {min(depth, max_count)}
                        if 1 <= s <= min(depth, max_count)):
            cost, legs = 0.0, []
            for t, a in asks.items():
                filled = _walk(a, c)
                if filled is None:
                    break
                avg = filled[0] / c
                cost += filled[0] + order_fee(avg, c, multiplier=multiplier)
                legs.append((t, filled[1]))
            else:
                payout = c * (n - 1 if side == "no" else 1)
                profit = payout - cost
                if profit >= min_profit and (best is None or profit > best.profit):
                    best = Arb(event_ticker, side, tuple(legs), c, round(cost, 4), payout,
                               round(profit, 4))
    return best
