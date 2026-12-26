"""Gaps stops can't catch: swing positions out before their own earnings; night stops via the overnight venue."""
from datetime import date

from ibkr_bridge import gapguard


def test_reporting_window():
    ev = {"earnings": [dict(symbol="LIN", date="2026-10-29", when="after close"),
                       dict(symbol="AAPL", date="2026-10-30", when="before open"),
                       dict(symbol="XOM", date="2026-10-29", when="before open"),        # already out
                       dict(symbol="AMZN", date="2026-10-30", when="after close")]}     # tomorrow night
    assert gapguard.reporting(ev, date(2026, 10, 29)) == {"LIN": "tonight", "AAPL": "before the open"}
    # Friday -> Monday before the open
    assert gapguard.reporting({"earnings": [dict(symbol="X", date="2026-11-02", when="before open")]},
                              date(2026, 10, 30)) == {"X": "before the open"}


def test_swing_sells_long_term_fund_holds_own_asks_claude():
    pos = [dict(symbol="CAT", sec_type="STK", qty=1, market_price=100, account="U1"),
           dict(symbol="VTI", sec_type="STK", qty=3, market_price=100, account="U1"),
           dict(symbol="LIN", sec_type="STK", qty=1, market_price=100, account="U1")]
    origins = {("CAT",): {"type": "stock_buy", "account": "live", "meta": {"strategy": "swingdesk"}},
               ("VTI",): {"type": "stock_buy", "symbol": "VTI", "account": "live", "meta": {"strategy": "ask"}}}
    sells, ask = gapguard.earnings_plan(pos, origins, {"CAT": "tonight", "VTI": "tonight", "LIN": "tonight"})
    assert [s["symbol"] for s in sells] == ["CAT"] and sells[0]["meta"]["rule"] == "earnings_exit"
    assert sells[0]["cancel_stops"] and [a["symbol"] for a in ask] == ["LIN"]


def test_night_breaks():
    pos = [dict(symbol="HD", sec_type="STK", qty=10, account="U1"), dict(symbol="CAT", sec_type="STK", qty=10)]
    out = gapguard.night_breaks(pos, {"HD": 100.0, "CAT": 100.0}, {"HD": 95.0, "CAT": 110.0})
    limit = round(95.0 * (1 - gapguard.NIGHT_SLIP), 2)
    assert len(out) == 1 and out[0]["symbol"] == "HD" and out[0]["overnight"] and out[0]["limit"] == limit


def test_fraction_of_a_share_gets_no_earnings_sell():
    """The order API can't sell 0.5 shares, so no 'sell 0' order is made."""
    pos = [dict(symbol="CAT", sec_type="STK", qty=0.5, market_price=100, account="U1"),
           dict(symbol="GOOGL", sec_type="STK", qty=1.5, market_price=100, account="U1")]
    origins = {("CAT",): {"type": "stock_buy", "account": "live", "meta": {"strategy": "swingdesk"}},
               ("GOOGL",): {"type": "stock_buy", "account": "live", "meta": {"strategy": "swingdesk"}}}
    sells, ask = gapguard.earnings_plan(pos, origins, {"CAT": "tonight", "GOOGL": "tonight"})
    assert [(s["symbol"], s["qty"]) for s in sells] == [("GOOGL", 1)]
    assert [(a["symbol"], a.get("fraction")) for a in ask] == [("CAT", True)]       # the owner hears about it


def test_earnings_exit_never_sells_a_spread_leg_alone_or_a_long_dated_option():
    """Selling the long leg of a call spread alone leaves a naked short call. A long-dated call is kept through a
    report because the volatility drop barely touches it."""
    from ibkr_bridge.sleeves import _okey
    pos = [dict(symbol="JPM", sec_type="OPT", qty=2, expiry="20270115", strike=300.0, right="C", market_price=5.0,
                account="U1"),
           dict(symbol="JPM", sec_type="OPT", qty=-2, expiry="20270115", strike=320.0, right="C", market_price=1.0,
                account="U1"),
           dict(symbol="CAT", sec_type="OPT", qty=1, expiry="20271203", strike=500.0, right="C", market_price=10.0,
                account="U1"),
           dict(symbol="DUK", sec_type="OPT", qty=1, expiry="20270115", strike=200.0, right="C", market_price=5.0,
                account="U1")]
    swing = {"type": "option_buy", "account": "live", "meta": {"strategy": "swingdesk"}}
    origins = {_okey(p): swing for p in pos}
    sells, ask = gapguard.earnings_plan(pos, origins, {"JPM": "tonight", "CAT": "tonight", "DUK": "tonight"},
                                        today=date(2026, 12, 17))
    assert [(s["symbol"], s["strike"]) for s in sells] == [("DUK", 200.0)] and ask == []
