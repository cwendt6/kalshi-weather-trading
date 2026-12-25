"""Position sizing and hard limits, shared by backtest, paper and live."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Limits:
    kelly: float = 0.25
    per_trade: float = 0.02  # share of bankroll
    per_event: float = 0.03
    per_day: float = 0.15  # total cost opened for one settlement day
    daily_loss_stop: float = 0.05


def kelly_fraction(prob: float, cost: float) -> float:
    """Full-Kelly share of bankroll for a $1 binary bought at `cost`, fees included."""
    return max(0.0, (prob - cost) / (1 - cost)) if 0 < cost < 1 else 0.0


def size(prob: float, cost: float, bankroll: float, *, event_used: float = 0.0,
         day_used: float = 0.0, day_pnl: float = 0.0, liquidity: float | None = None,
         limits: Limits = Limits()) -> int:
    """Whole contracts to buy, or 0."""
    if bankroll <= 0 or day_pnl <= -limits.daily_loss_stop * bankroll:
        return 0
    dollars = min(limits.kelly * kelly_fraction(prob, cost) * bankroll,
                  limits.per_trade * bankroll,
                  limits.per_event * bankroll - event_used,
                  limits.per_day * bankroll - day_used)
    n = int(max(0.0, dollars) / cost)
    return n if liquidity is None else min(n, int(liquidity))
