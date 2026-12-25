import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from kalshi_bots import backtest as bt
from kalshi_bots.arb import find_arb
from kalshi_bots.client import KalshiClient, OrdersDisabledError
from kalshi_bots.fees import order_fee
from kalshi_bots.history import Candle, parse_candle
from kalshi_bots.markets import Book, Level, Market, ticker_date
from kalshi_bots.nbm import TempForecast, parse_bulletin, parse_temps, uncovered_extreme
from kalshi_bots.risk import Limits, size
from kalshi_bots.weather import Calibrator, Dist, bucket_probability, find_signals

BULLETIN = b"""
 KAAA    NBM  NBP GUIDANCE    12/20/2026  1300 UTC
    MON 21| TUE 22
 UTC    12| 00  12
 FHR    23| 35  47
 TXNMN  10| 20  30
 TXNSD   1|  2   1

 KNYC    NBM  NBP GUIDANCE    12/20/2026  1300 UTC
    MON 21| TUE 22
 UTC    12| 00  12
 FHR    23| 35  47
 TXNMN  -4|102  37
 TXNSD   1|  2   1
 TXNP1  -5|100  36
 TXNP9  -3|105  39
"""


def mkt(strike_type="between", floor=39, cap=40, result="", ticker="KXHIGHNY-26DEC22-B39.5"):
    return Market(ticker, ticker.rsplit("-", 1)[0], "active", strike_type, floor, cap,
                  0.4, 0.42, 10, 10, result, "", None)


# -- fees: the published examples --------------------------------------------
@pytest.mark.parametrize("price,count,fee", [(0.50, 100, 1.75), (0.10, 100, 0.63), (0.90, 100, 0.63),
                                             (0.50, 1, 0.02), (0.05, 1, 0.01)])
def test_taker_fee(price, count, fee):
    assert order_fee(price, count) == pytest.approx(fee)


def test_fee_rounding_matches_kalshi_doc_example():
    # 1 contract at $0.055: documented total of $0.005, balance change $0.06
    assert order_fee(0.055, 1) == pytest.approx(0.005)


def test_maker_is_free_unless_series_charges():
    assert order_fee(0.5, 100, maker=True) == 0
    assert order_fee(0.5, 100, maker=True, maker_fees=True) == pytest.approx(0.44)


# -- parsing -----------------------------------------------------------------
def test_bulletin_columns_and_dates():
    low, high, low2 = parse_bulletin(BULLETIN, ["KNYC"])
    assert (low.kind, low.target, low.mean) == ("low", date(2026, 12, 21), -4)
    # valid 00Z on the 22nd is the afternoon high of the 21st
    assert (high.kind, high.target, high.mean) == ("high", date(2026, 12, 21), 102)
    assert low2.target == date(2026, 12, 22)
    assert high.available == datetime(2026, 12, 20, 14, 30, tzinfo=timezone.utc)


def test_ticker_date():
    assert ticker_date("KXHIGHNY-26DEC22-B39.5") == date(2026, 12, 22)
    assert ticker_date("KXBTCY") is None


def test_candle_live_and_historical_shapes_agree():
    live = {"end_period_ts": 1, "yes_bid": {"close_dollars": "0.10"},
            "yes_ask": {"close_dollars": "0.12"}, "price": {}, "volume_fp": "3.00"}
    old = {"end_period_ts": 1, "yes_bid": {"close": "0.10"}, "yes_ask": {"close": "0.12"},
           "price": {}, "volume": "3.00"}
    assert parse_candle(live) == parse_candle(old) == Candle(1, 0.10, 0.12, None, None, 3.0)


# -- model -------------------------------------------------------------------
def test_buckets_cover_everything_once():
    ms = [mkt("less", None, 37), mkt("between", 37, 38), mkt("between", 39, 40),
          mkt("greater", 40, None)]
    assert sum(bucket_probability(m, Dist("high", 38.3, 2.1, 36, 2)) for m in ms) == pytest.approx(1)


def test_midnight_warmth_ahead_of_a_cold_front_sets_the_high():
    """Real NYC bulletin for Christmas 2026: daytime high 41, but 55 at midnight."""
    nbs = (b"\n KNYC    NBM  NBS GUIDANCE    12/24/2026  1900 UTC\n"
           b" UTC  00 03 06 09 12 15 18 21 00 03 06\n"
           b" FHR  05 08 11 14 17 20 23 26 29 32 35\n"
           b" TMP  64 59 53 47 41 39 39 37 37 37 36\n"
           b" TSD   2  3  3  3  3  2  2  2  1  1  2\n")
    issued = datetime(2026, 12, 24, 19, tzinfo=timezone.utc)
    temps = parse_temps(nbs, "KNYC", issued)
    assert temps[datetime(2026, 12, 25, 6, tzinfo=timezone.utc)] == (53, 3)
    alt = uncovered_extreme(temps, "high", date(2026, 12, 25), -5)
    assert alt == (pytest.approx(55), pytest.approx(3))
    m = mkt("between", 55, 56)
    assert bucket_probability(m, Dist("high", 41, 1.8)) < 0.001
    assert bucket_probability(m, Dist("high", 41, 1.8, *alt)) > 0.2


def test_calibrator_learns_bias_but_ignores_the_future():
    cal, d0 = Calibrator(), date(2026, 9, 1)

    def fc(i):
        day = d0 + timedelta(days=i)
        return TempForecast("KNYC", "high", day,
                            datetime(day.year, day.month, day.day, 7, tzinfo=timezone.utc), 70, 2)
    for i in range(60):
        cal.add(fc(i), 73)
    assert cal.correct(fc(60), d0) == Dist("high", 70, 2)
    assert 72 < cal.correct(fc(60), d0 + timedelta(days=60)).mean < 73


def test_signal_edge_is_net_of_fee_and_slippage():
    s, = find_signals([(mkt(), 0.30, 0.32)], Dist("high", 39.5, 0.8), min_edge=0.05)
    assert s.side == "yes" and s.price == 0.33
    assert s.edge == pytest.approx(s.prob - 0.33 - 0.07 * 0.33 * 0.67)


# -- sizing ------------------------------------------------------------------
def test_size_limits():
    assert size(0.4, 0.5, 1000) == 0
    assert size(0.9, 0.5, 1000) == 40  # 2% cap
    assert size(0.9, 0.5, 1000, liquidity=7.9) == 7
    assert size(0.9, 0.5, 1000, event_used=25) == 10
    assert size(0.9, 0.5, 1000, day_used=150) == 0
    assert size(0.9, 0.5, 1000, day_pnl=-50) == 0
    assert size(0.9, 0.5, 1000, limits=Limits(per_trade=0.01)) == 20


# -- arbitrage ---------------------------------------------------------------
def book(yes_bid, no_bid, n=100):
    return Book((Level(yes_bid, n),), (Level(no_bid, n),))


def test_no_basket_pays_only_when_bids_sum_past_fees():
    assert find_arb("E", {"A": book(.5, .49), "B": book(.51, .48)}) is None  # 1c gross < fees
    a = find_arb("E", {"A": book(.55, .44), "B": book(.55, .44)})
    assert a.side == "no" and a.count == 100
    assert a.profit == pytest.approx(100 - 90 - 2 * 1.74, abs=0.02)


def test_yes_basket_needs_exhaustive_flag():
    books = {"A": book(.40, .58), "B": book(.40, .58)}
    assert find_arb("E", books) is None
    assert find_arb("E", books, exhaustive=True).side == "yes"


# -- client ------------------------------------------------------------------
@pytest.fixture
def key(tmp_path, monkeypatch):
    from cryptography.hazmat.primitives import serialization as s
    from cryptography.hazmat.primitives.asymmetric import rsa
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    f = tmp_path / "k.pem"
    f.write_bytes(k.private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption()))
    monkeypatch.setenv("KALSHI_API_KEY_ID", "id")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY_PATH", str(f))
    return k.public_key()


def test_orders_are_refused_by_default(monkeypatch):
    monkeypatch.delenv("KALSHI_LIVE", raising=False)
    with pytest.raises(OrdersDisabledError):
        KalshiClient("demo").place("T", "yes", 0.5, 1)
    with pytest.raises(OrdersDisabledError):
        KalshiClient("prod", allow_orders=True)


def test_buying_no_becomes_a_signed_yes_ask(key):
    import base64

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(201, json={"order_id": "1", "fill_count": "2.00"})
    c = KalshiClient("demo", allow_orders=True, transport=httpx.MockTransport(handler))
    c.place("T", "no", 0.30, 2)
    r, = seen
    body = json.loads(r.content)
    assert r.url.path == "/trade-api/v2/portfolio/events/orders"
    assert (body["side"], body["price"], body["count"]) == ("ask", "0.7000", "2.00")
    msg = f"{r.headers['KALSHI-ACCESS-TIMESTAMP']}POST{r.url.path}".encode()
    key.verify(base64.b64decode(r.headers["KALSHI-ACCESS-SIGNATURE"]), msg,
               padding.PSS(padding.MGF1(hashes.SHA256()), padding.PSS.DIGEST_LENGTH), hashes.SHA256())


def test_a_timed_out_order_is_not_sent_twice(key):
    calls = []

    def handler(req):
        calls.append(req)
        raise httpx.ReadTimeout("slow")
    c = KalshiClient("demo", allow_orders=True, transport=httpx.MockTransport(handler))
    with pytest.raises(httpx.ReadTimeout):
        c.place("T", "yes", 0.30, 2)
    assert len(calls) == 1


# -- backtest ----------------------------------------------------------------
def test_backtest_uses_quote_after_publication_and_books_real_costs():
    day = date(2026, 12, 22)
    m = mkt(result="yes")
    m = Market(**{**vars(m), "expiration_value": "40.00"})
    fc = TempForecast("KNYC", "high", day, datetime(2026, 12, 22, 7, tzinfo=timezone.utc), 39.5, .8)
    nine = int(datetime(2026, 12, 22, 9, tzinfo=timezone.utc).timestamp())
    cs = [Candle(nine - 3600, .05, .06, None, None, 1e6), Candle(nine, .30, .32, None, None, 1e6),
          Candle(nine + 3600, .8, .9, None, None, 1e6)]
    data = bt.Data([("KXHIGHNY", m)], {m.ticker: cs}, [fc])
    r = bt.run(data, bt.SLOTS["high-same-day"], bt.Params(), day, day)
    t, = r.trades
    assert t.price == 0.33 and t.side == "yes" and t.won
    assert t.pnl == pytest.approx(t.count * 0.67 - order_fee(0.33, t.count))


# -- live scan ---------------------------------------------------------------
def test_scan_paper_fills_from_the_book_once_and_settles(monkeypatch):
    from kalshi_bots import runner
    from kalshi_bots.ledger import Ledger
    day = date(2026, 12, 25)
    fc = TempForecast("KNYC", "high", day, datetime(2026, 12, 25, 7, tzinfo=timezone.utc), 39.5, 1)
    monkeypatch.setattr(runner.nbm, "latest", lambda *a, **k: [fc])
    m = mkt(ticker="KXHIGHNY-26DEC25-B39.5")

    class Fake:
        def markets(self, series_ticker, status):
            return [m] if series_ticker == "KXHIGHNY" else []

        def book(self, t):
            return Book((), (Level(.58, 5), Level(.50, 100)))  # YES asks 0.42 x5, 0.50 x100

        def request(self, *a, **k):
            return {"market": {"status": "finalized", "result": "yes",
                               "settlement_value_dollars": "1.0000"}}
    led, kw = Ledger(":memory:"), dict(min_edge=.05, max_edge=.5, market_weight=0, bankroll_cap=1000)
    now = datetime(2026, 12, 25, 9, tzinfo=timezone.utc)
    for _ in range(2):  # a repeated scan must not buy again
        runner.scan_weather(Fake(), led, "paper", Calibrator(), now=now, **kw)
    t, = led.open("paper")
    assert (t["side"], t["count"], round(t["price"], 6)) == ("yes", 5, .42)
    late = runner.scan_weather(Fake(), Ledger(":memory:"), "paper", Calibrator(),
                               now=now + timedelta(hours=5), **kw)
    assert "too late" in late[0]
    runner.settle(Fake(), led, "paper")
    assert led.realized("paper") == pytest.approx(5 * .58 - order_fee(.42, 5))


def test_gas_rule_trades_only_at_six_hours_and_in_range():
    from kalshi_bots import runner
    from kalshi_bots.ledger import Ledger
    now = datetime(2026, 12, 25, 20, tzinfo=timezone.utc)

    def m(name, hours, bid, volume=100):
        return Market.from_api({"ticker": name, "yes_bid_dollars": str(bid), "volume_fp": str(volume),
                                "yes_ask_dollars": str(bid + .02), "close_time": "2026-12-26T00:00:00Z",
                                "open_time": (now - timedelta(hours=hours)).isoformat()})
    ms = [m("GOOD", 6.5, .15), m("EARLY", 5, .15), m("LATE", 8, .15), m("CHEAP", 6.5, .40),
          m("QUIET", 6.5, .15, 5)]

    class Fake:
        def markets(self, series_ticker, status):
            return ms if series_ticker == "KXAAAGASD" else []

        def book(self, t):
            return Book((Level(.15, 50),), ())
    led = Ledger(":memory:")
    for _ in range(2):
        runner.scan_gas(Fake(), led, bankroll_cap=1000, now=now)
    t, = led.open("paper")
    assert (t["ticker"], t["side"], t["count"], round(t["price"], 4)) == ("GOOD", "no", 23, .85)
