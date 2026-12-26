"""The whole-book test: what a Nasdaq -5% day / -20% / +20% does to everything held together, with no help from
stops.
"""
from datetime import date

from ibkr_bridge import stress
from ibkr_bridge.optmath import bs

TODAY = date(2026, 11, 12)


def snap(positions, nl=20000):
    return {"accounts": [{"netLiq": nl}], "all_positions": positions}


def stk(sym, qty, px):
    return {"symbol": sym, "sec_type": "STK", "qty": qty, "avg_cost": px, "market_price": px}


def run(positions, betas=None, nl=20000):
    return stress.compute("/nonexistent", snap(positions, nl), quotes={}, today=TODAY, betas=betas or {})


def test_plain_stock_is_linear_and_uses_its_beta():
    r = run([stk("AAA", 100, 100)], {"AAA": 1.5})  # $10,000, beta 1.5 Nasdaq -20% -> S&P -16% -> the stock -24%
    assert r["scenarios"]["down20"]["usd"] == -2400 and r["scenarios"]["up20"]["usd"] == 2400
    assert r["scenarios"]["day5"]["usd"] == -600 and r["scenarios"]["day5"]["pct"] == -0.03
    assert r["shape"] == "linear" and r["ratio"] == 1.0


def test_bond_funds_do_not_move_and_an_empty_book_has_no_exposure():
    r = run([stk("BND", 100, 100)])
    assert r["scenarios"]["down20"]["usd"] == 0 and r["shape"] == "no exposure"


def test_leveraged_nasdaq_fund_moves_with_its_leverage():
    r = run([stk("TQQQ", 10, 100)])                                # $1,000 at 3x the Nasdaq
    assert r["scenarios"]["day5"]["usd"] == -150 and r["scenarios"]["down20"]["usd"] == -600
    r = run([stk("SSO", 10, 100)])                                 # 2x the S&P = 2 x 0.8 x the Nasdaq move
    assert r["scenarios"]["down20"]["usd"] == -320


def test_a_bought_call_is_convex_and_cannot_lose_more_than_it_is_worth():
    px = round(bs(100, 110, 90 / 365, 0.40, "C"), 2)
    call = {"symbol": "AAA", "sec_type": "OPT", "qty": 2, "market_price": px, "avg_cost": px,
            "expiry": "20270210", "strike": 110, "right": "C"}
    r = stress.compute("/nonexistent", snap([call]), quotes={"AAA": {"last": 100}}, today=TODAY, betas={"AAA": 1.5})
    down, up = r["scenarios"]["down20"]["usd"], r["scenarios"]["up20"]["usd"]
    assert -px * 200 <= down < 0 and up > -down
    assert r["shape"] == "convex"


def test_a_sold_put_is_concave():
    px = round(bs(100, 90, 60 / 365, 0.40, "P"), 2)
    put = {"symbol": "AAA", "sec_type": "OPT", "qty": -1, "market_price": px, "avg_cost": px,
           "expiry": "20270111", "strike": 90, "right": "P"}
    r = stress.compute("/nonexistent", snap([put]), quotes={"AAA": {"last": 100}}, today=TODAY, betas={"AAA": 1.5})
    assert r["scenarios"]["down20"]["usd"] < 0 < r["scenarios"]["up20"]["usd"]
    assert r["shape"] == "concave"


def test_an_option_without_a_price_is_named_not_guessed():
    opt = {"symbol": "AAA", "sec_type": "OPT", "qty": 1, "market_price": 0, "expiry": "20270111", "strike": 90,
           "right": "P"}
    r = run([opt, stk("BBB", 10, 100)])
    assert r["notPriced"] == ["AAA 20270111 90P"] and r["scenarios"]["down20"]["usd"] == -160


def test_the_line_says_all_three_numbers_and_the_shape():
    r = run([stk("AAA", 100, 100)], {"AAA": 1.5})
    assert "-5% in a day" in r["line"] and "$-2,400" in r["line"] and "$+2,400" in r["line"] and "linear" in r["line"]


def test_a_put_that_expires_tomorrow_is_not_protection_against_a_slow_fall():
    """A put that expires the next day does not count as protection in the slow -20% case."""
    put = {"symbol": "SPY", "sec_type": "OPT", "qty": 2, "market_price": 1.0, "avg_cost": 1.0,
           "expiry": "20261113", "strike": 590, "right": "P"}
    r = stress.compute("/nonexistent", snap([put]), quotes={"SPY": {"last": 600}}, today=TODAY, betas={})
    assert r["scenarios"]["down20"]["usd"] == -200 and r["scenarios"]["up20"]["usd"] == -200
    assert r["scenarios"]["day5"]["usd"] > 1000                    # it does pay if the drop comes tomorrow
    assert r["expiresFirst"] == ["SPY 20261113 590P"]
    # the puts' cost is the same both ways: it doesn't make a plain stock book look fragile
    r = stress.compute("/nonexistent", snap([put, stk("AAA", 100, 100)]), quotes={"SPY": {"last": 600}},
                       today=TODAY, betas={"AAA": 1.5})
    assert r["shape"] == "linear" and "count as lost" in r["line"]
