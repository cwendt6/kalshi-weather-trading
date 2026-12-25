"""One scan of each bot. Run on a schedule; each scan is safe to repeat."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import nbm
from .arb import find_arb
from .backtest import SLOTS
from .cities import CITIES, STATIONS
from .client import KalshiClient
from .fees import order_fee
from .ledger import Ledger
from .markets import Market, ticker_date
from .risk import Limits, size
from .weather import Calibrator, find_signals

STOP_FILE = Path("STOP")
# The backtest buys at the first full hour after a forecast is published.
MAX_FORECAST_AGE = timedelta(hours=2)
MODES = ("paper", "demo", "live")


def open_client(mode: str) -> KalshiClient:
    """Paper reads real prices and cannot order. Demo and live can."""
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    return KalshiClient("demo" if mode == "demo" else "prod", allow_orders=mode != "paper",
                        per_second=5)


def fill(client: KalshiClient, ledger: Ledger, mode: str, bot: str, group: str, ticker: str,
         side: str, day: date, price: float, count: int, prob: float | None = None) -> float:
    """Buy up to `count` at `price` or better and record what filled. Returns contracts bought."""
    order_id = None
    if mode == "paper":
        left, cost = float(count), 0.0
        for lv in client.book(ticker).asks(side):
            if lv.price > price + 1e-9 or left <= 0:
                break
            take = min(left, lv.size)
            cost, left = cost + take * lv.price, left - take
        got = float(int(count - left))
        if got < 1:
            return 0.0
        avg = cost / (count - left)
        fee = order_fee(avg, got)
    else:
        # The same scan always sends the same id, so the exchange rejects a repeat.
        r = client.place(ticker, side, price, count,
                         client_order_id=f"{bot}-{side}-{ticker}-{group}"[:64])
        got, order_id = float(r["fill_count"]), r["order_id"]
        if got <= 0:
            return 0.0
        yes_px = float(r["average_fill_price"])
        avg = yes_px if side == "yes" else 1 - yes_px
        fee = float(r.get("average_fee_paid") or 0) * got
    ledger.add(mode, bot, group, ticker, side, day, got, avg, fee, prob, order_id)
    return got


def bankroll(client: KalshiClient, ledger: Ledger, mode: str, cap: float) -> float:
    if mode == "paper":
        return max(0.0, cap + ledger.realized(mode))
    return min(cap, client.balance() + ledger.staked(mode))


def scan_weather(client: KalshiClient, ledger: Ledger, mode: str, cal: Calibrator, *,
                 min_edge: float, max_edge: float, market_weight: float, bankroll_cap: float,
                 limits: Limits = Limits(), now: datetime | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    if STOP_FILE.exists():
        return ["STOP file present: not trading"]
    log = []
    fcs = nbm.latest(STATIONS, now, {s.cycle for s in SLOTS.values()})
    if now - fcs[0].available > MAX_FORECAST_AGE:
        return [f"newest forecast came out at {fcs[0].available:%H:%M} UTC; the backtest traded "
                f"within the hour, so this scan is too late. Run at 09:00 or 21:00 UTC."]
    cash = bankroll(client, ledger, mode, bankroll_cap)
    day_pnl = ledger.pnl_since(mode, now - timedelta(days=1))
    by_key = {(f.station, f.kind, f.target): f for f in fcs}
    for city in CITIES.values():
        for kind, series in (("high", city.high_series), ("low", city.low_series)):
            events: dict[str, list[Market]] = defaultdict(list)
            for m in client.markets(series_ticker=series, status="open"):
                events[m.event_ticker].append(m)
            for event, ms in events.items():
                day = ticker_date(event)
                # Trade only what was backtested: this kind, model run and days ahead.
                if not any((x.kind, x.cycle, x.days_ahead) ==
                           (kind, fcs[0].issued.hour, (day - fcs[0].issued.date()).days)
                           for x in SLOTS.values()):
                    continue
                fc = by_key.get((city.station, kind, day))
                if fc is None or ledger.has(mode, "weather", event):
                    continue
                dist = cal.correct(fc, now.date() - timedelta(days=1))
                sigs = find_signals([(m, m.yes_bid, m.yes_ask) for m in ms], dist,
                                    min_edge=min_edge, max_edge=max_edge,
                                    market_weight=market_weight)
                log.append(f"{event}: forecast {dist}, {len(sigs)} signal(s)")
                for s in sigs[:1]:
                    n = size(s.prob, s.price + order_fee(s.price, 100) / 100, cash,
                             day_used=ledger.staked(mode, day=day), day_pnl=day_pnl, limits=limits)
                    got = fill(client, ledger, mode, "weather", event, s.ticker, s.side, day,
                               s.price, n, s.prob) if n else 0
                    log.append(f"  {mode}: wanted {n}, bought {got:g} {s.side.upper()} {s.ticker} "
                               f"at <= {s.price:.2f} (we say {s.prob:.0%}, edge {s.edge:.3f})")
    return log


def scan_arb(client: KalshiClient, *, max_events: int | None = None, min_profit: float = 0.05,
             ) -> Iterator[str]:
    """Report baskets only. Legs can't be filled atomically, so this never orders."""
    seen, near, found = 0, 0, 0
    mult: dict[str, float] = {}
    for ev in client.events(status="open"):
        seen += 1
        if max_events and seen > max_events:
            break
        ms = [Market.from_api(m) for m in ev.get("markets") or [] if m.get("status") == "active"]
        if not ev.get("mutually_exclusive") or len(ms) < 2:
            continue
        # Cheap pre-filter on best quotes before spending a call per order book.
        if sum(m.yes_bid for m in ms) <= 1:
            continue
        near += 1
        s = ev["series_ticker"]
        if s not in mult:
            mult[s] = float(client.series(s).get("fee_multiplier", 1))
        # A NO basket only needs outcomes that someone is bidding for.
        books = {m.ticker: client.book(m.ticker) for m in ms if m.yes_bid > 0}
        a = find_arb(ev["event_ticker"], books, multiplier=mult[s], min_profit=min_profit)
        if a:
            found += 1
            yield (f"{a.event_ticker}: buy {a.count} NO on {len(a.legs)} outcomes for "
                   f"${a.cost:.2f}, pays at least ${a.payout:.2f}, profit ${a.profit:.2f}")
        if near % 25 == 0:
            yield f"... {seen} events, {near} with bids over $1, {found} profitable after fees"
    yield (f"checked {min(seen, max_events or seen)} events, {near} with bids over $1, "
           f"{found} profitable after fees")


def settle(client: KalshiClient, ledger: Ledger, mode: str) -> list[str]:
    log = []
    for t in ledger.open(mode):
        d = client.request("GET", f"/markets/{t['ticker']}")["market"]
        if d.get("status") != "finalized":
            continue
        value = d.get("settlement_value_dollars")
        yes = float(value) if value else float(d["result"] == "yes")
        pnl = ledger.settle(t["id"], t["side"], t["count"], t["price"], t["fee"], yes)
        log.append(f"{t['ticker']} {t['side']}: {pnl:+.2f}")
    return log
