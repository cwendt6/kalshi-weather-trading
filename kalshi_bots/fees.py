"""Kalshi trading fees, checked December 2026.

Taker: M * 0.07 * C * P * (1 - P), charged when the order fills, win or lose.
Maker: a quarter of that, and only on series with fee_type "quadratic_with_maker_fees".
There is no settlement fee. The old bots assumed 2% of winnings, which understates
the cost of a 50c contract by about 3x when taking.

Rounding: the trade fee rounds up to $0.000001, then cash rounds against you to the
account's precision ($0.01 for ordinary accounts). Overpayment is rebated across the
fills of one order, so rounding the whole order once is right.
"""
from __future__ import annotations

import math

TAKER_RATE = 0.07
MAKER_RATE = 0.0175


def _ceil(x: float, step: float) -> float:
    return math.ceil(round(x / step, 6)) * step


def order_fee(price: float, count: float, *, maker: bool = False, multiplier: float = 1.0,
              maker_fees: bool = False, precision: float = 0.01) -> float:
    """Fee in dollars for one order filled at one price."""
    if not 0 < price < 1:
        raise ValueError(f"price must be between 0 and 1 dollars, got {price}")
    if maker and not maker_fees:
        return 0.0
    rate = MAKER_RATE if maker else TAKER_RATE
    fee = _ceil(multiplier * rate * count * price * (1 - price), 1e-6)
    cost = price * count
    return round(_ceil(cost + fee, precision) - cost, 6)


def fee_per_contract(price: float, *, maker: bool = False, multiplier: float = 1.0,
                     maker_fees: bool = False) -> float:
    """Unrounded fee per contract, for ranking trades before size is known."""
    if maker and not maker_fees:
        return 0.0
    return multiplier * (MAKER_RATE if maker else TAKER_RATE) * price * (1 - price)
