# Kalshi bots (December 2026 rebuild)

`kalshi_bots/` replaces the trading code in `src/`, which no longer matches Kalshi's
API, fees or settlement source. Paper trading is the default.

**Nothing here is ready for real money.** The weather bot did not beat the market, and a
screen of Kalshi's other categories found no proven edge either.

## Commands

```bash
pip install -e ".[dev]"
python -m kalshi_bots fetch --start 2026-10-31   # forecasts, outcomes, quotes (slow: rate limited)
python -m kalshi_bots backtest --start 2026-10-31
python -m kalshi_bots weather                    # one paper scan; run at 09:00 and 21:00 UTC
python -m kalshi_bots settle                     # book results, show P&L
python -m kalshi_bots gas                        # unproven daily gas rule, paper only, run hourly
python -m kalshi_bots arb                        # report only, never orders
python -m kalshi_bots check-stations             # our stations next to the market rules
```

## What changed from the old bots

| | Old code | Now |
|---|---|---|
| Fee | 2% of winnings | taker 0.07 x P x (1-P) per contract, win or lose; no maker fee on these series |
| Orders | `/portfolio/orders`, integer cents | `/portfolio/events/orders`, dollar strings, YES side only |
| Settlement | NWS climate report | The Weather Company, from the August 14, 2026 markets |
| Forecast | one NWS number, fixed spread (5.2F a day ahead) | NOAA blend percentiles, corrected per city from settled days |
| Day | daytime high | midnight to midnight, standard time |

## Backtest, October 31 to December 23, 2026

Seven cities, highs and lows, $1,000 bankroll. Buys pay the hourly closing ask plus 1c
slippage and the full fee, capped at 10% of the next hour's volume, held to settlement.

| | Trades | Won | Model expected | Staked | Fees | P&L | Return (90% interval) |
|---|---|---|---|---|---|---|---|
| New bot | 583 | 39% | 57% | $2,809 | $96 | +$139 | +5.0% (-8% to +19%) |
| New bot without its 5 best trades | 578 | 39% | 57% | $2,724 | $91 | -$193 | -7.1% (-18% to +4%) |
| Old fixed spread, same engine | 699 | 42% | 81% | $3,456 | $127 | -$185 | -5.4% (-18% to +8%) |

The profit is luck: it comes from five trades, and the bot wins far less often than it
expects. Forecast accuracy settles it. Brier score, lower is better:

| | Model | Market price | Gap (90% interval) |
|---|---|---|---|
| High, day ahead | 0.119 | 0.097 | +0.017 to +0.028 |
| High, same day | 0.117 | 0.088 | +0.024 to +0.035 |
| Low, day ahead | 0.112 | 0.090 | +0.018 to +0.027 |

The market already knows more than NOAA's published forecast. A 50/50 blend of the two
is also worse than the market alone, so tuning thresholds will not fix this.

The "old fixed spread" row applies the old spread to the NOAA forecast in this engine.
It is not a replay of the old bot, whose exits and sizing were different.

Limits: 54 days, one season. Hourly quotes don't show depth. `max_edge` (0.25) was added
after a live scan showed absurd edges; without it the return is -3.9%.

## Resting orders on daily lows: tested, rejected

Weather series charge no maker fee, so resting bids were tried too. One of about 19 slices
looked profitable: bidding for NO at $0.65-0.95 on daily lows, 21:00 UTC the day before.
The rule was then fixed and run once on dates it had never seen. A bid counts as filled
only if a later trade went through its price within six hours.

| Dates | Fills | Gain per contract (90% interval) |
|---|---|---|
| Oct 31 to Dec 23 (where it was found) | 247 | +3.4c (+0.1c to +6.7c) |
| Aug 14 to Oct 30 (unseen) | 531 | -3.1c (-5.5c to -0.7c) |

It was chance.

## Other categories: screened, no proven edge

604 series outside weather, markets due November 10 to December 23, 2026. Candidates were
picked on dates up to December 5 and tested once on December 6 to 23. Entry times count back
from the scheduled end or forward from the open, never from the actual close. Costs: ask plus
1c and the taker fee, or a resting bid filled only when trades went through it.

Buying blind at the ask loses 2.5c to 4c a contract in every category with enough data:
sports, crypto, commodities, financials and economics. The best of 158 cells had t = 1.5,
which is less than luck alone usually produces from that many tries. Entertainment,
politics, elections and "mentions" had too few usable markets to judge.

| Rule | Early dates | Held-out dates (90% interval) |
|---|---|---|
| Crypto 15-minute: rest YES at $0.92-0.985, mid-life | +0.7c | +0.1c (-1.0c to +1.2c) |
| Commodities: buy NO at $0.80-0.92, 4h before end | +4.3c | +0.2c (-7.2c to +7.6c) |
| Economic data: buy NO at $0.75-0.92, 6h after open | +11.3c | +3.8c (-2.6c to +10.2c) |

The third rule was then run unchanged on older 2026 markets: +2.3c on 179 trades, then -2.5c
on 257 more. Over all 502 unseen trades it makes +0.1c (-3.4c to +3.5c). Rejected.

**Still open: daily gas prices (`KXAAAGASD`) alone.** Positive in each sample, +4.0c over 193
unseen trades (+0.0c to +8.0c). But it is one of eight series, picked after seeing the
results, so expect the true figure to be smaller. No older data exists, so only new trades
can settle it. `gas` paper-trades it, at roughly four trades a week.

## Going live

Orders need all of these: `--mode live`, `KALSHI_LIVE=yes-real-money`, `KALSHI_API_KEY_ID`,
and `KALSHI_PRIVATE_KEY_PATH` pointing at a key file outside this repository. Use
`--mode demo` with a demo key first: order placement is covered by tests against a fake
server and has not yet been run against Kalshi's demo exchange. A file named `STOP` in the
working directory halts the weather bot.
