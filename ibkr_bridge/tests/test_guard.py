"""Intraday market guard (no network)."""
from datetime import date

from ibkr_bridge.config import GuardConfig
from ibkr_bridge.guard import OPTION_SLIP, close_intent, evaluate, occ, watch_list

CFG = GuardConfig()
TODAY = date(2026, 10, 14)


def test_occ_symbol():
    assert occ("SPY", "20261023", "C", 600) == "SPY261023C00600000"


def test_watch_list_covers_both_accounts():
    paper = [dict(symbol="SPY", sec_type="OPT", qty=2, avg_cost=1.0, expiry="20261023", strike=600.0, right="C"),
             dict(symbol="MSFT", sec_type="STK", qty=10, avg_cost=100.0)]
    live = [dict(symbol="LIN", sec_type="STK", qty=1, avg_cost=100.0, account="U1234567")]
    items = watch_list(paper, live)
    keys = {i["key"]: i for i in items}
    assert keys["paper:SPY261023C00600000"]["kind"] == "long_opt" and keys["paper:MSFT"]["close"]["type"] == "stock_sell"
    assert keys["paper:SPY261023C00600000"]["cost"] == 1.0
    assert keys["live-567:LIN"]["close"]["ibkr_account"] == "U1234567"


def test_long_term_funds_are_not_watched():
    pos = [dict(symbol=s, sec_type="STK", qty=10, avg_cost=100.0) for s in ("VTI", "BND", "KO")]
    assert [i["symbol"] for i in watch_list([], pos)] == ["KO"]


def test_alerts_once_and_a_close_for_each():
    items = watch_list([dict(symbol="SPY", sec_type="OPT", qty=2, avg_cost=1.0, expiry="20261023", strike=600.0,
                             right="C")],
                       [dict(symbol="JPM", sec_type="STK", qty=1, avg_cost=110.0, account="U1")])
    quotes = {"SPY": (582.0, 600.0), "^VIX": (26.0, 20.0), "SPY261023C00600000": (0.6, 1.2), "JPM": (94.0, 100.0)}
    sent = {}
    alerts, closes = evaluate(quotes, items, CFG, sent, TODAY)
    titles = " | ".join(a["title"] for a in alerts)
    assert "SPY -3.0%" in titles and "VIX" in titles and "down 50% today" in titles and "JPM down 6.0% today" in titles
    assert [c["item"]["book"] for c in closes] == ["paper", "live"]
    ci = close_intent(closes[0])
    assert ci["type"] == "option_close" and ci["rationale"].startswith("GUARD")
    assert ci["limit"] == round(0.6 * (1 - OPTION_SLIP), 2)
    again, closes2 = evaluate(quotes, items, CFG, sent, TODAY)
    assert again == [] and closes2 == []                                # no repeat alerts the same day
    worse = {**quotes, "SPY": (570.0, 600.0)}
    a3, _ = evaluate(worse, items, CFG, sent, TODAY)
    assert any("falling hard" in a["title"] for a in a3)


def test_short_option_and_live_close_waits_for_tap():
    items = watch_list([], [dict(symbol="KO", sec_type="OPT", qty=-1, avg_cost=1.0, expiry="20261120", strike=100.0,
                                 right="P")])
    alerts, closes = evaluate({"KO261120P00100000": (2.0, 1.5)}, items, CFG, {}, TODAY)
    assert alerts and closes
    ci = close_intent(closes[0])
    assert ci["account"] == "live" and ci["limit"] == round(2.0 * (1 + OPTION_SLIP), 2)


def test_fraction_of_a_share_is_alerted_but_never_a_sell_0_order():
    """A drop in a holding of less than one share is alerted; no order to sell 0 shares is proposed."""
    items = watch_list([], [dict(symbol="HON", sec_type="STK", qty=0.5, avg_cost=100.0, account="U1"),
                            dict(symbol="LIN", sec_type="STK", qty=1.5, avg_cost=100.0, account="U1")])
    by = {i["symbol"]: i for i in items}
    assert by["HON"]["close"] is None and by["LIN"]["close"]["qty"] == 1
    alerts, closes = evaluate({"HON": (94.0, 100.0), "LIN": (94.0, 100.0)}, items, CFG, {}, TODAY)
    assert [c["item"]["symbol"] for c in closes] == ["LIN"]
    hon = next(a for a in alerts if "HON" in a["title"])
    assert "IBKR app" in str(hon)
