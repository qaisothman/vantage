"""SPY at the account's exposure: how much of the result is the market, how much the trading."""
import json
from datetime import date

import pytest

from ibkr_bridge import resultscurve as rc
from ibkr_bridge import yardstick as y

D1, D2, D3 = "2026-11-16", "2026-11-17", "2026-11-18"
SPY = {"2026-11-13": 600.0, D1: 600.0, D2: 606.0, D3: 600.0}          # +1%, then -0.99%
TODAY = date(2026, 11, 18)


def fill(sym, side, qty, px, t, sec="STK", book="real", **kw):
    return dict(acct="U1", book=book, sec=sec, sym=sym, side=side, qty=qty, px=px, t=t, comm=1.0, **kw)


def test_stock_moves_by_beta_times_spy():
    f = [fill("AMZN", "BOT", 10, 100.0, "2026-11-16T15:00:00+00:00")]
    closes = {"AMZN": {D1: 100.0, D2: 103.0}}
    r = y.build(f, None, closes, SPY, TODAY, {"AMZN": 2.0})
    days = {d["d"]: d for d in r["days"]}
    assert days[D1]["market"] == 0                                   # bought that day: no market part yet
    assert days[D2]["market"] == pytest.approx(10 * 100 * 2.0 * 0.01, abs=0.01)
    assert days[D1]["exposure"] == pytest.approx(2000.0)            # 10 x 100 x beta 2
    assert r["byDay"][D2] == pytest.approx(20.0, abs=0.01)


def test_same_day_round_trip_and_paper_carry_no_market_part():
    f = [fill("MSFT", "BOT", 10, 100.0, "2026-11-16T15:00:00+00:00"),
         fill("MSFT", "SLD", 10, 98.0, "2026-11-16T18:00:00+00:00"),
         fill("KO", "BOT", 50, 100.0, "2026-11-16T15:00:00+00:00", book="paper")]
    r = y.build(f, None, {"MSFT": {D1: 99.0}, "KO": {D1: 100.0}}, SPY, TODAY, {})
    assert all(d["market"] == 0 for d in r["days"]) and all(d["exposure"] == 0 for d in r["days"])


def test_cheap_option_cannot_lose_more_than_it_is_worth():
    """A bought option's loss is capped at its worth: counted at its delta, a 1-day call would lose more on a big
    down day."""
    f = [fill("SPY", "BOT", 2, 0.50, "2026-11-16T15:00:00+00:00", sec="OPT", exp="20261117", k=610.0, right="C",
              mult=100.0)]
    spy = {"2026-11-13": 600.0, D1: 600.0, D2: 580.0}
    closes = {"SPY": {D1: 600.0}, "^VIX": {D1: 20.0}}
    r = y.build(f, None, closes, spy, date(2026, 11, 17), {})
    worth = 2 * 100 * y.bs_price(600.0, 610.0, 1.25 / 365, 0.20, "C")
    loss = r["byDay"][D2]
    assert -worth - 0.01 <= loss < 0
    assert r["days"][0]["exposure"] > 0                              # delta dollars still shown as exposure


def test_put_gains_on_a_down_day_and_expired_options_drop_out():
    f = [fill("SPY", "BOT", 1, 5.0, "2026-11-16T15:00:00+00:00", sec="OPT", exp="20261218", k=600.0, right="P",
              mult=100.0),
         fill("SPY", "BOT", 1, 1.0, "2026-11-13T15:00:00+00:00", sec="OPT", exp="20261113", k=620.0, right="C",
              mult=100.0)]
    closes = {"SPY": {"2026-11-13": 600.0, D1: 600.0, D2: 606.0}, "^VIX": {D1: 18.0, D2: 17.0}}
    r = y.build(f, None, closes, SPY, TODAY, {})
    days = {d["d"]: d for d in r["days"]}
    assert days[D2]["market"] < 0 and days[D3]["market"] > 0        # SPY up: the put loses; down: it gains
    assert days[D1]["exposure"] < 0                                  # the expired call no longer counts


def test_holdings_older_than_the_log_come_from_the_snapshot():
    snap = {"all_positions": [dict(account="U1", sec_type="STK", symbol="KO", qty=20)]}
    f = [fill("XOM", "BOT", 1, 0.01, "2026-11-16T15:00:00+00:00"),            # the log starts on D1
         fill("KO", "BOT", 5, 90.0, "2026-11-17T15:00:00+00:00")]
    r = y.build(f, snap, {"KO": {D1: 90.0, D2: 90.0, D3: 90.0}, "XOM": {D1: 0.0}}, SPY, TODAY, {"KO": 0.5, "XOM": 0.0})
    days = {d["d"]: d for d in r["days"]}
    assert days[D1]["exposure"] == pytest.approx(15 * 90 * 0.5, abs=0.05)  # 15 held before the first fill
    assert days[D2]["exposure"] == pytest.approx(20 * 90 * 0.5, abs=0.05)
    assert any("before the fill log" in g for g in r["gaps"])


def test_a_zero_beta_holding_counts_zero_and_a_missing_close_uses_the_fill_price():
    f = [fill("BND", "BOT", 100, 100.0, "2026-11-16T15:00:00+00:00"),
         fill("VTI", "BOT", 10, 100.0, "2026-11-16T15:00:00+00:00")]
    r = y.build(f, None, {}, SPY, TODAY, {})
    assert r["days"][0]["exposure"] == pytest.approx(10 * 100.0)    # priced at its fill, beta 1
    assert r["byDay"][D2] == pytest.approx(10.0, abs=0.01)


def test_compare_line_says_what_the_trading_added_or_cost():
    yard = dict(byDay={D1: 0.0, D2: -900.0}, avgUsd=10_000.0)
    c = y.compare(-2400.0, yard, 50_000.0)
    assert c["market"] == -900.0 and c["trading"] == -1500.0
    assert "your trading cost $1,500 more" in c["line"] and "$10,000" in c["line"]
    assert "added +$300" in y.compare(-600.0, yard, 50_000.0)["line"]
    assert y.compare(None, yard, 1.0) == {} and y.compare(1.0, dict(byDay={}), 1.0) == {}


def test_results_curve_carries_the_market_line():
    daily = [dict(d=D1, system=-10.0, asked=0.0, app=0.0), dict(d=D2, system=-20.0, asked=0.0, app=-5.0)]
    yard = dict(byDay={D1: 0.0, D2: -12.0, D3: -15.0}, avgUsd=2000.0, weeks=[dict(week=D1)], gaps=[], method="m")
    doc = rc.curve(daily, {"system": 0.0}, SPY, 50_000.0, TODAY, yard)
    pts = {p["d"]: p for p in doc["points"]}
    assert pts[D2]["market"] == -12.0 and pts[D3]["market"] == -15.0
    ex = doc["exposure"]
    assert ex["actual"] == -35.0 and ex["market"] == -15.0 and ex["trading"] == -20.0 and ex["weeks"]
    assert "exposure" not in rc.curve(daily, {}, SPY, 50_000.0, TODAY)             # no yardstick: no block


def test_inputs_never_use_an_intraday_bar(tmp_path):
    (tmp_path / "corr").mkdir()
    today = date(2026, 11, 18)
    (tmp_path / "corr" / f"closes-{today.isoformat()}.json").write_text(json.dumps(
        {"AMZN": {D2: 100.0, D3: 95.0}, "^VIX": {D2: 20.0, D3: 30.0}}))
    f = [fill("AMZN", "BOT", 1, 100.0, "2026-11-17T15:00:00+00:00")]
    x = y.inputs(tmp_path, SPY, today, fills=f, snapshot={})
    assert x["closes"]["AMZN"] == {D2: 100.0} and x["closes"]["^VIX"] == {D2: 20.0}
