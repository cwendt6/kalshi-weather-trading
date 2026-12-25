"""Weather bot: NOAA's own probabilistic forecast, corrected per city, versus the market."""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from .fees import fee_per_contract
from .markets import Market
from .nbm import TempForecast


def cdf(x: float, mu: float, sd: float) -> float:
    if math.isinf(x):
        return 1.0 if x > 0 else 0.0
    return 0.5 * (1 + math.erf((x - mu) / (sd * math.sqrt(2))))


@dataclass(frozen=True)
class Dist:
    """Distribution of a day's extreme: the more extreme of up to two parts of the day."""
    kind: str
    mean: float
    sd: float
    alt_mean: float | None = None
    alt_sd: float | None = None

    def cdf(self, x: float) -> float:
        p = cdf(x, self.mean, self.sd)
        if self.alt_mean is None:
            return p
        q = cdf(x, self.alt_mean, self.alt_sd)
        return p * q if self.kind == "high" else 1 - (1 - p) * (1 - q)

    def __str__(self) -> str:
        alt = "" if self.alt_mean is None else f", rest of day {self.alt_mean:.1f}"
        return f"{self.mean:.1f} +/- {self.sd:.1f}F{alt}"


class Calibrator:
    """Per-station bias and spread correction learned only from days already settled.

    Shrinks towards "no correction" so a handful of odd days can't swing it. Days whose
    extreme probably fell outside NOAA's window say nothing about its bias, so they're skipped.
    """

    def __init__(self, window: int = 60, prior: float = 15.0):
        self.window, self.prior = window, prior
        self._obs: dict[tuple, list[tuple[date, float, float]]] = defaultdict(list)

    def add(self, fc: TempForecast, actual: float) -> None:
        if fc.alt_mean is not None:
            lead = fc.mean - fc.alt_mean if fc.kind == "high" else fc.alt_mean - fc.mean
            if lead < 3:
                return
        self._obs[(fc.station, fc.kind, fc.issued.hour)].append((fc.target, actual - fc.mean, fc.sd))

    def correct(self, fc: TempForecast, known_before: date) -> Dist:
        """Uses only outcomes for days strictly before `known_before`."""
        rows = sorted(o for o in self._obs[(fc.station, fc.kind, fc.issued.hour)]
                      if o[0] < known_before)[-self.window :]
        n = len(rows)
        bias = sum(e for _, e, _ in rows) / (n + self.prior)
        # Rounding the outcome to whole degrees adds 1/12 of variance; the bucket
        # edges already account for it, so take it back out.
        z2 = sum(max(0.0, (e - bias) ** 2 - 1 / 12) / s**2 for _, e, s in rows)
        scale = math.sqrt((z2 + self.prior * 1.0) / (n + self.prior))
        return raw_dist(fc, bias, scale)


def raw_dist(fc: TempForecast, bias: float = 0.0, scale: float = 1.0) -> Dist:
    alt_sd = None if fc.alt_sd is None else max(1.5, fc.alt_sd)
    return Dist(fc.kind, fc.mean + bias, max(0.7, fc.sd * scale), fc.alt_mean, alt_sd)


def bucket_probability(m: Market, dist: Dist) -> float | None:
    rng = m.degree_range
    return None if rng is None else dist.cdf(rng[1]) - dist.cdf(rng[0])


@dataclass(frozen=True)
class Signal:
    ticker: str
    event_ticker: str
    side: str
    price: float  # what we'd pay per contract, slippage included
    prob: float  # our probability that this side wins
    edge: float  # expected profit per contract after fees


def find_signals(quotes: list[tuple[Market, float, float]], dist: Dist, *,
                 min_edge: float, slippage: float = 0.01, market_weight: float = 0.0,
                 min_price: float = 0.05, max_price: float = 0.95,
                 max_edge: float = 1.0) -> list[Signal]:
    """`quotes` is (market, yes_bid, yes_ask) for one event. Best edge first.

    market_weight blends in the market's own mid price: 0 trusts only the model.
    max_edge drops trades that look too good: those are usually our mistake.
    """
    out = []
    for m, bid, ask in quotes:
        p = bucket_probability(m, dist)
        if p is None or not 0 <= bid < ask <= 1:
            continue
        p = (1 - market_weight) * p + market_weight * (bid + ask) / 2
        for side, px, win in (("yes", ask, p), ("no", 1 - bid, 1 - p)):
            px = round(px + slippage, 4)
            if not min_price <= px <= max_price:
                continue
            edge = win - px - fee_per_contract(px)
            if min_edge <= edge <= max_edge:
                out.append(Signal(m.ticker, m.event_ticker, side, px, win, edge))
    return sorted(out, key=lambda s: -s.edge)
