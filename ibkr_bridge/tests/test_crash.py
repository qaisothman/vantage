"""Crash protocol: a market crash sells before the stops, around the clock, and Claude can plan the buy-back."""
from types import SimpleNamespace as NS

from ibkr_bridge import crash
from ibkr_bridge.config import CrashConfig


def q(last, prev):
    return {"last": last, "prevClose": prev}


def test_signal_lines():
    assert crash.signal("regular", {"SPY": q(96.0, 100.0), "QQQ": q(97.0, 100.0)}, {}, None)[0]
    assert crash.signal("regular", {"SPY": q(98.0, 100.0), "QQQ": q(95.0, 100.0)}, {}, None)[0]
    assert not crash.signal("regular", {"SPY": q(97.0, 100.0), "QQQ": q(96.0, 100.0)}, {}, None)[0]
    sev = {"level": "severe", "night": "n1", "why": ["ES -5%"]}
    assert crash.signal("pre", {}, sev, "n1")[0]
    assert not crash.signal("regular", {}, sev, "n1")[0]          # in regular hours only the tape counts


def test_plan_sells_risky_all_and_half_of_the_rest(tmp_path):
    held = [dict(symbol="TQQQ", qty=10, account="U1"), dict(symbol="KO", qty=10, account="U1"),
            dict(symbol="CAT", qty=10, account="U1"), dict(symbol="VTI", qty=10, account="U1")]
    qs = {"TQQQ": q(90.0, 100.0), "KO": q(99.0, 100.0), "CAT": q(89.0, 100.0), "VTI": q(97.0, 100.0)}
    its = {i["symbol"]: i for i in crash.plan(held, qs, "regular", CrashConfig(), tmp_path, core={"VTI"})}
    assert set(its) == {"TQQQ", "KO", "CAT"}                       # long-term fund kept
    assert its["TQQQ"]["qty"] == 10 and its["TQQQ"]["cancel_stops"]   # leveraged: all
    assert its["CAT"]["qty"] == 10                                 # -11% today, past the -10% line: all
    assert its["KO"]["qty"] == 5 and its["KO"]["keep_qty"] == 5   # ordinary: half, stop shrinks
    assert its["KO"]["limit"] == round(99.0 * (1 - CrashConfig().slip), 2) and its["KO"]["meta"]["rule"] == "crash"
    ext = crash.plan(held[:1], qs, "pre", CrashConfig(), tmp_path, core=set())[0]
    assert ext["outside_rth"] and ext["limit"] == round(90.0 * (1 - CrashConfig().ext_slip), 2)


def test_standing_exits_rule_places_crash_sells(tmp_path):
    from ibkr_bridge import standing
    from ibkr_bridge.config import StandingConfig
    c = NS(standing=StandingConfig(exits=True), state_path=tmp_path)
    p = {"id": "c1", "status": "proposed", "created_at": "2026-10-28T14:00:00+00:00",
         "intent": {"type": "stock_sell", "symbol": "KO", "qty": 5, "limit": 99.0, "account": "live",
                    "meta": {"rule": "crash"}}}
    assert standing.rule_for(c, None, p) == "exits"


def test_night_sells_go_to_the_overnight_venue(tmp_path):
    from ibkr_bridge.broker import describe
    it = crash.plan([dict(symbol="TQQQ", qty=10, account="U1")], {"TQQQ": q(90.0, 100.0)}, "overnight",
                    CrashConfig(), tmp_path, core=set())[0]
    assert it["overnight"] and it["outside_rth"] and it["limit"] == round(90.0 * (1 - CrashConfig().night_slip), 2)
    assert any(l.startswith("OVERNIGHT SESSION · SELL 10 TQQQ") for l in describe(it))


def test_shock_sells_only_leveraged_and_calls(tmp_path):
    lvl, why = crash.level("regular", {"SPY": q(97.5, 100.0), "QQQ": q(97.5, 100.0)}, {}, None)
    assert lvl == "shock" and "SPY" in why
    assert crash.level("regular", {"SPY": q(98.5, 100.0), "QQQ": q(98.0, 100.0)}, {}, None)[0] is None
    assert crash.level("pre", {}, {"night": "n", "futures": -0.025, "level": "shock"}, "n")[0] == "shock"
    assert crash.level("regular", {"SPY": q(96.0, 100.0)}, {}, None)[0] == "crash"
    held = [dict(symbol="TQQQ", qty=10, account="U1"), dict(symbol="KO", qty=10, account="U1")]
    qs = {"TQQQ": q(90.0, 100.0), "KO": q(99.0, 100.0)}
    its = crash.plan(held, qs, "regular", CrashConfig(), tmp_path, core=set(), lvl="shock")
    assert [i["symbol"] for i in its] == ["TQQQ"] and its[0]["rationale"].startswith("SHOCK PROTOCOL")
    calls = crash.call_closes([dict(sec_type="OPT", symbol="GOOGL", qty=2, expiry="20261120", strike=200.0, right="C",
                                    market_price=5.0, account="U1"),
                               dict(sec_type="OPT", symbol="SPY", qty=1, expiry="20261120", strike=600.0, right="P",
                                    market_price=2.0)], {})
    assert len(calls) == 1 and calls[0]["type"] == "option_close" and calls[0]["limit"] == 4.5


def test_prev_close_premarket_uses_yesterday():
    import pandas as pd
    from ibkr_bridge import ai
    d = pd.Series([100.0, 90.0], index=pd.to_datetime(["2026-12-14", "2026-12-15"]))   # today's bar not there yet
    assert ai.prev_close(d, pd.Timestamp("2026-12-16 07:45")) == 90.0
    d2 = pd.Series([100.0, 90.0, 80.0], index=pd.to_datetime(["2026-12-14", "2026-12-15", "2026-12-16"]))
    assert ai.prev_close(d2, pd.Timestamp("2026-12-16 11:00")) == 90.0


def test_premarket_etf_quotes_never_fire_crash():
    q = {"QQQ": {"last": 94.0, "prevClose": 100.0}, "SPY": {"last": 98.5, "prevClose": 100.0}}   # QQQ -6%
    assert crash.signal("pre", q, {}, None) == (False, "")
    assert crash.signal("regular", q, {}, None)[0] is True
    assert crash.level("pre", q, {}, None)[0] == "shock"          # still the light level (leveraged only)
    assert crash.signal("pre", {}, {"level": "severe", "why": ["ES -5%"], "night": "n"}, "n")[0] is True


def test_half_of_one_share_is_nothing(tmp_path):
    cfg = NS(high_beta=1.3, fraction=0.5, slip=0.01, ext_slip=0.015, night_slip=0.03)
    held = [dict(symbol="LIN", qty=1), dict(symbol="JPM", qty=2)]
    q = {"LIN": {"last": 99.0, "prevClose": 100.0}, "JPM": {"last": 98.0, "prevClose": 100.0}}
    out = crash.plan(held, q, "regular", cfg, tmp_path, set(), "crash", "SPY -5%")
    assert [(i["symbol"], i["qty"]) for i in out] == [("JPM", 1)]
    assert "trigger: SPY -5%" in out[0]["rationale"] and out[0]["meta"]["trigger"] == "SPY -5%"
