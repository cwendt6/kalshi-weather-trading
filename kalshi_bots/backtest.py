"""Walk-forward backtest of the weather bot on real Kalshi quotes.

What keeps it honest:
* forecasts are used only after NOAA had published them;
* calibration sees only days that had already settled;
* buys pay the quoted ask plus slippage and the full taker fee, never the mid;
* size is capped at a share of what actually traded in the following hour;
* parameters are picked on the early dates and judged on the later ones.

Known gap: hourly candles show the best price but not its depth.
"""
from __future__ import annotations

import math
import random
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone

from .cities import CITIES
from .fees import order_fee
from .history import Candle
from .markets import Market, ticker_date
from .nbm import TempForecast
from .risk import Limits, size
from .weather import Calibrator, Dist, bucket_probability, find_signals, raw_dist


@dataclass(frozen=True)
class Slot:
    """One daily decision: which forecast run is used and how many days ahead."""
    name: str
    kind: str
    cycle: int
    days_ahead: int


SLOTS = {
    "high-day-ahead": Slot("high-day-ahead", "high", 19, 1),
    "high-same-day": Slot("high-same-day", "high", 7, 0),
    "low-day-ahead": Slot("low-day-ahead", "low", 19, 1),
}


@dataclass(frozen=True)
class Params:
    min_edge: float = 0.05
    max_edge: float = 1.0
    market_weight: float = 0.0
    slippage: float = 0.01
    calibrate: bool = True
    fixed_sd: float | None = None  # the old bots used a hard-coded spread
    volume_share: float = 0.10
    bankroll: float = 1000.0
    limits: Limits = Limits()
    max_per_event: int = 1


@dataclass(frozen=True)
class Trade:
    day: date
    slot: str
    ticker: str
    side: str
    price: float
    count: int
    fee: float
    prob: float
    won: bool

    @property
    def cost(self) -> float:
        return self.price * self.count + self.fee

    @property
    def pnl(self) -> float:
        return (self.count if self.won else 0) - self.cost


@dataclass
class Result:
    trades: list[Trade] = field(default_factory=list)
    # (day, model probability, market mid, outcome) for every quoted bucket
    forecasts: list[tuple[date, float, float, int]] = field(default_factory=list)


class Data:
    """Joins settled events, their quotes and the forecasts for them."""

    def __init__(self, markets: list[tuple[str, Market]], candles: dict[str, list[Candle]],
                 forecasts: list[TempForecast]):
        self.candles = candles
        self.fc = {(f.station, f.kind, f.target, f.issued): f for f in forecasts}
        series = {s: (c, k) for c in CITIES.values()
                  for s, k in ((c.high_series, "high"), (c.low_series, "low"))}
        self.events: dict[tuple[str, str, date], list[Market]] = defaultdict(list)
        self.actual: dict[tuple[str, str, date], float] = {}
        for s, m in markets:
            if s not in series or m.result not in ("yes", "no"):
                continue
            city, kind = series[s]
            key = (city.station, kind, ticker_date(m.ticker))
            self.events[key].append(m)
            try:
                self.actual[key] = float(m.expiration_value)
            except ValueError:
                pass

    def forecast(self, key, slot: Slot) -> TempForecast | None:
        st, kind, day = key
        issued = datetime.combine(day - timedelta(days=slot.days_ahead), time(slot.cycle),
                                  timezone.utc)
        return self.fc.get((st, kind, day, issued))

    def quote(self, ticker: str, at: datetime) -> tuple[Candle, Candle | None] | None:
        """Last quote known at `at`, and the hour after it."""
        cs = self.candles.get(ticker) or []
        i = bisect_left(cs, int(at.timestamp()) + 1, key=lambda c: c.ts)
        if i == 0 or at.timestamp() - cs[i - 1].ts > 6 * 3600:
            return None
        return cs[i - 1], cs[i] if i < len(cs) else None


def run(data: Data, slot: Slot, p: Params, start: date, end: date) -> Result:
    res = Result()
    cal = Calibrator()
    by_day: dict[date, list] = defaultdict(list)
    for key in data.events:
        if key[1] == slot.kind:
            by_day[key[2]].append(key)
    for key, actual in data.actual.items():
        if key[1] == slot.kind and (fc := data.forecast(key, slot)):
            cal.add(fc, actual)
    bankroll = p.bankroll
    settled: list[tuple[date, float]] = []
    for day in sorted(d for d in by_day if start <= d <= end):
        day_used = 0.0
        # Results for day D arrive on D+1, so only older days have reached the bankroll.
        decision_day = day - timedelta(days=slot.days_ahead)
        cash = bankroll + sum(x for d, x in settled if d < decision_day)
        for key in sorted(by_day[day]):
            fc = data.forecast(key, slot)
            if fc is None:
                continue
            dist = cal.correct(fc, decision_day) if p.calibrate else raw_dist(fc)
            if p.fixed_sd:
                dist = Dist(fc.kind, fc.mean, p.fixed_sd)
            at = (fc.available + timedelta(minutes=59)).replace(minute=0, second=0, microsecond=0)
            quotes, after = [], {}
            for m in data.events[key]:
                q = data.quote(m.ticker, at)
                if q is None:
                    continue
                quotes.append((m, q[0].bid, q[0].ask))
                after[m.ticker] = (m, q[1])
                prob = bucket_probability(m, dist)
                if prob is not None and 0 <= q[0].bid < q[0].ask <= 1 and q[0].ask - q[0].bid <= .1:
                    res.forecasts.append((day, prob, (q[0].bid + q[0].ask) / 2,
                                          int(m.result == "yes")))
            event_used = 0.0
            sigs = find_signals(quotes, dist, min_edge=p.min_edge, max_edge=p.max_edge, slippage=p.slippage,
                                market_weight=p.market_weight)
            for s in sigs[: p.max_per_event]:
                m, nxt = after[s.ticker]
                cost = s.price + order_fee(s.price, 100) / 100
                n = size(s.prob, cost, cash, event_used=event_used, day_used=day_used,
                         liquidity=(nxt.volume if nxt else 0) * p.volume_share, limits=p.limits)
                if n < 1:
                    continue
                t = Trade(day, slot.name, s.ticker, s.side, s.price, n, order_fee(s.price, n),
                          s.prob, m.result == s.side)
                res.trades.append(t)
                event_used += t.cost
                day_used += t.cost
                settled.append((day, t.pnl))
    return res


def brier(rows, i: int) -> float:
    return sum((r[i] - r[3]) ** 2 for r in rows) / len(rows)


def summary(trades: list[Trade], seed: int = 0) -> dict:
    """ROI with a 90% interval from resampling whole days, since a day's trades move together."""
    if not trades:
        return {"trades": 0}
    cost, pnl = sum(t.cost for t in trades), sum(t.pnl for t in trades)
    days: dict[date, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for t in trades:
        days[t.day][0] += t.pnl
        days[t.day][1] += t.cost
    rng, vals = random.Random(seed), list(days.values())
    boots = []
    for _ in range(2000):
        pick = rng.choices(vals, k=len(vals))
        boots.append(sum(x for x, _ in pick) / sum(c for _, c in pick))
    boots.sort()
    run_, peak, dd = 0.0, 0.0, 0.0
    for d in sorted(days):
        run_ += days[d][0]
        peak = max(peak, run_)
        dd = max(dd, peak - run_)
    # Equal-weight return per contract, so a few large trades can't carry the result.
    per = [(int(t.won) - t.cost / t.count) for t in trades]
    mean = sum(per) / len(per)
    sd = math.sqrt(sum((x - mean) ** 2 for x in per) / max(1, len(per) - 1))
    return {"trades": len(trades), "days": len(days), "win_rate": sum(t.won for t in trades) / len(trades),
            "expected_win_rate": sum(t.prob for t in trades) / len(trades),
            "staked": cost, "fees": sum(t.fee for t in trades), "pnl": pnl, "roi": pnl / cost,
            "roi_lo": boots[100], "roi_hi": boots[1899], "max_drawdown": dd,
            "per_contract": mean, "t_stat": mean / (sd / math.sqrt(len(per))) if sd else 0.0}
