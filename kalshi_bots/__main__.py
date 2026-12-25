"""python -m kalshi_bots <command>. See docs/BOTS.md."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import history, nbm, runner
from .backtest import SLOTS, Data, Params, brier, run, summary
from .cities import CITIES, STATIONS
from .client import KalshiClient
from .ledger import Ledger
from .weather import Calibrator

MARKETS, CANDLES, NBM = "markets.jsonl", "candles.jsonl", "nbm.csv"


def load_data(d: Path) -> Data:
    markets, candles = history.load(d / MARKETS, d / CANDLES)
    return Data(markets, candles, nbm.load_history(d / NBM))


def calibrator(d: Path) -> Calibrator:
    cal = Calibrator()
    if not (d / MARKETS).exists() or not (d / NBM).exists():
        print("no local history: running uncalibrated. Run `fetch` first.")
        return cal
    data = load_data(d)
    for f in data.fc.values():
        if (actual := data.actual.get((f.station, f.kind, f.target))) is not None:
            cal.add(f, actual)
    return cal


def main() -> None:
    ap = argparse.ArgumentParser(prog="kalshi_bots")
    ap.add_argument("--data", type=Path, default=Path("data/bots"))
    ap.add_argument("--db", type=Path, default=Path("data/bots.db"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch", help="download forecasts, outcomes and quotes")
    f.add_argument("--start", type=date.fromisoformat, default=date.today() - timedelta(days=90))
    b = sub.add_parser("backtest")
    b.add_argument("--start", type=date.fromisoformat, default=date(2026, 8, 14))
    b.add_argument("--end", type=date.fromisoformat, default=date.today() - timedelta(days=1))
    b.add_argument("--min-edge", type=float, default=0.05)
    b.add_argument("--max-edge", type=float, default=0.25)
    b.add_argument("--market-weight", type=float, default=0.0)
    w = sub.add_parser("weather", help="one scan of the weather bot")
    w.add_argument("--mode", choices=runner.MODES, default="paper")
    w.add_argument("--bankroll", type=float, default=1000)
    w.add_argument("--min-edge", type=float, default=0.05)
    w.add_argument("--max-edge", type=float, default=0.25)
    w.add_argument("--market-weight", type=float, default=0.0)
    e = sub.add_parser("gas", help="unproven daily gas-price rule; paper only, run hourly")
    e.add_argument("--bankroll", type=float, default=1000)
    a = sub.add_parser("arb", help="report arbitrage baskets; never orders")
    a.add_argument("--max-events", type=int)
    s = sub.add_parser("settle", help="book results and show P&L")
    s.add_argument("--mode", choices=runner.MODES, default="paper")
    sub.add_parser("check-stations", help="print each series' rules next to our station")
    o = ap.parse_args()

    if o.cmd == "fetch":
        o.data.mkdir(parents=True, exist_ok=True)
        n = nbm.download_history(o.start - timedelta(days=2), datetime.now(timezone.utc).date(),
                                 STATIONS, o.data / NBM)
        print(f"{n} forecasts")
        c = KalshiClient("prod", per_second=8)
        ms = history.download_markets(c, o.start, o.data / MARKETS)
        print(f"{len(ms)} markets, downloading quotes")
        history.download_candles(c, ms, o.data / CANDLES)
    elif o.cmd == "backtest":
        data = load_data(o.data)
        p = Params(min_edge=o.min_edge, max_edge=o.max_edge, market_weight=o.market_weight)
        for slot in SLOTS.values():
            r = run(data, slot, p, o.start, o.end)
            print(f"\n{slot.name}")
            if r.forecasts:
                print(f"  Brier score (lower is better): model {brier(r.forecasts, 1):.4f}, "
                      f"market {brier(r.forecasts, 2):.4f}, {len(r.forecasts)} buckets")
            for k, v in summary(r.trades).items():
                print(f"  {k}: {v:.3f}" if isinstance(v, float) else f"  {k}: {v}")
    elif o.cmd == "weather":
        with_ledger = Ledger(o.db)
        for ln in runner.scan_weather(runner.open_client(o.mode), with_ledger, o.mode,
                                      calibrator(o.data), min_edge=o.min_edge, max_edge=o.max_edge,
                                      market_weight=o.market_weight, bankroll_cap=o.bankroll):
            print(ln)
    elif o.cmd == "gas":
        print("\n".join(runner.scan_gas(runner.open_client("paper"), Ledger(o.db),
                                         bankroll_cap=o.bankroll)))
    elif o.cmd == "arb":
        for ln in runner.scan_arb(KalshiClient("prod", per_second=5), max_events=o.max_events):
            print(ln, flush=True)
    elif o.cmd == "settle":
        led = Ledger(o.db)
        print("\n".join(runner.settle(runner.open_client(o.mode), led, o.mode)) or "nothing new")
        print(f"{o.mode} P&L {led.realized(o.mode):+.2f}, open stake {led.staked(o.mode):.2f}")
    elif o.cmd == "check-stations":
        c = KalshiClient("prod", per_second=3)
        for city in CITIES.values():
            for s in (city.high_series, city.low_series):
                ms = c.markets(series_ticker=s, status="open")
                print(f"{s} -> {city.station}: {ms[0].rules if ms else 'no open market'}")


if __name__ == "__main__":
    main()
