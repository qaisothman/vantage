"""Early assignment on sold options (assignrisk.py): the rules, the afternoon check, the push after an
assignment, and the bought leg that stays with the shares.
"""
import json
import sys
import types
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ibkr_bridge import assignrisk as ar
from ibkr_bridge.store import Store

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 17, 15, 0, tzinfo=ET)          # Thursday, inside the afternoon slot
TODAY = NOW.date()
NEXT = [date(2026, 12, 18), date(2026, 12, 21), date(2026, 12, 22)]
EXP = "20270115"
ACCT = "U1234567"
REAL_FETCH = ar._fetch_div                    # conftest stubs it (no network in tests); its own test uses the real one


class Remote:
    def __init__(self):
        self.sent = []

    def alert(self, title, body, ticker="MARKET", priority="high", kind=None, **k):
        self.sent.append(dict(title=title, body=body, ticker=ticker, kind=kind, **k))


class Bridge:
    def __init__(self, tmp, refuse=None):
        self.cfg = SimpleNamespace(state_path=tmp, live=SimpleNamespace(account=ACCT))
        self.store = Store(tmp / "t.db")
        self.proposed = []
        self.refuse = refuse

    def propose(self, it, now=None):
        self.proposed.append(it)
        return self.store.add(it, [self.refuse] if self.refuse else [], now=now)


def filled(b, it):
    p = b.store.add({"account": "live", "purpose": "sleeve", "ibkr_account": ACCT, **it}, [])
    b.store.set_status(p["id"], "filled")
    return p


def opt(sym, qty, strike, right, mark=1.0, avg=1.0, exp=EXP, acct=ACCT):
    return dict(symbol=sym, sec_type="OPT", qty=qty, expiry=exp, strike=strike, right=right, market_price=mark,
                avg_cost=avg, account=acct)


def stk(sym, qty, acct=ACCT):
    return dict(symbol=sym, sec_type="STK", qty=qty, account=acct, market_price=10.0, avg_cost=10.0)


def snapshot(tmp, rows, cash=50_000, at=NOW):
    (tmp / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        at=at.astimezone(timezone.utc).isoformat(), all_positions=rows,
        account=dict(account_id=ACCT, cash=cash, net_liq=100_000))))


def q(bid, ask, at=NOW - timedelta(minutes=1)):
    return dict(bid=bid, ask=ask, tickAt=at.strftime("%Y-%m-%d %H:%M:%S"))


def key(sym, strike, right, exp=EXP):
    from ibkr_bridge.liveview import opt_key
    return opt_key(sym, exp, strike, right)


# ------------------------------------------------------------------ the rules
def test_put_line_is_the_interest_on_the_strike_with_a_floor():
    assert ar.put_line(100, 30) == pytest.approx(100 * ar.RATE * 30 / 365)
    assert ar.put_line(100, 1) == ar.MIN_TIME
    assert ar.put_line(600, 30) == pytest.approx(600 * ar.RATE * 30 / 365)


def test_expiry_day_in_or_near_the_money_is_at_risk():
    r = ar.risk("P", 100, TODAY, 98.0, 2.50, TODAY, NEXT, None)
    assert r["kind"] == "expiry" and "in the money" in r["why"]
    assert ar.risk("P", 100, TODAY, 100.5, 0.10, TODAY, NEXT, None)["kind"] == "expiry"      # within 1%
    assert ar.risk("P", 100, TODAY, 102.0, 0.02, TODAY, NEXT, None) is None                  # 2% away: expires worthless
    assert ar.risk("C", 100, TODAY, 99.5, 0.20, TODAY, NEXT, None)["kind"] == "expiry"


def test_a_call_before_ex_dividend_is_at_risk_only_when_the_dividend_beats_its_time_value():
    div = dict(date="2026-12-18", amount=1.00, estimated=False)
    r = ar.risk("C", 100, EXP, 110.0, 10.50, TODAY, NEXT, div)             # time value 0.50 < 1.00
    assert r["kind"] == "dividend" and "1.00" in r["why"] and "0.50" in r["why"]
    assert ar.risk("C", 100, EXP, 110.0, 12.00, TODAY, NEXT, div) is None   # time value 2.00 > dividend
    assert ar.risk("C", 100, EXP, 95.0, 0.10, TODAY, NEXT, div) is None     # out of the money: nobody exercises
    later = dict(div, date="2026-12-21")
    assert ar.risk("C", 100, EXP, 110.0, 10.50, TODAY, NEXT, later) is None  # announced, but not the next session yet
    est = dict(later, estimated=True)
    r = ar.risk("C", 100, EXP, 110.0, 10.50, TODAY, NEXT, est)              # an estimate counts a little earlier
    assert r["kind"] == "dividend" and "estimated" in r["why"]
    after = dict(div, date="2027-02-01")
    assert ar.risk("C", 100, EXP, 110.0, 10.50, TODAY, NEXT, after) is None  # ex-dividend after the expiry
    assert ar.risk("P", 100, EXP, 110.0, 0.30, TODAY, NEXT, div) is None     # a put isn't exercised for a dividend


def test_a_deep_put_with_less_time_value_than_the_interest_is_at_risk():
    dte = (date(2027, 1, 15) - TODAY).days
    line = ar.put_line(100, dte)
    assert ar.risk("P", 100, EXP, 85.0, 15.0 + line * 0.5, TODAY, NEXT, None)["kind"] == "deep"
    assert ar.risk("P", 100, EXP, 85.0, 15.0 + line * 2, TODAY, NEXT, None) is None
    assert ar.risk("P", 100, EXP, 105.0, 0.01, TODAY, NEXT, None) is None      # out of the money


def test_short_legs_pair_the_bought_legs_of_the_same_account_only():
    rows = [opt("XOM", -2, 100, "P"), opt("XOM", 2, 90, "P"), opt("XOM", 1, 80, "P", acct="U2"),
            opt("XOM", 1, 90, "C"), stk("XOM", 10)]
    legs = ar.short_legs(dict(all_positions=rows))
    assert len(legs) == 1 and legs[0]["qty"] == 2
    assert [x["strike"] for x in legs[0]["longs"]] == [90.0]


def test_system_shorts_count_contracts_through_opens_closes_rolls_and_the_owners_buybacks(tmp_path):
    b = Bridge(tmp_path)
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=2, expiry=EXP, short_strike=100, long_strike=90))
    k = ar.leg_key(ACCT, "XOM", EXP, 100, "P")
    e = ar.system_shorts(b.store, ACCT)[k]
    assert e["qty"] == 2 and e["partners"] == {90.0: 2}
    filled(b, dict(type="put_spread_close", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=90))
    assert ar.system_shorts(b.store, ACCT)[k]["qty"] == 1                     # a partial close leaves one
    filled(b, dict(type="put_spread_close", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=90))
    assert k not in ar.system_shorts(b.store, ACCT)
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=80))
    assert ar.system_shorts(b.store, ACCT)[k]["partners"] == {80.0: 1}         # opened again after the close
    filled(b, dict(type="cc_open", symbol="KO", qty=1, expiry=EXP, strike=100, ibkr_account="U2"))
    assert ar.system_shorts(b.store, ACCT)[ar.leg_key("U2", "KO", EXP, 100, "C")]["type"] == "cc_open"
    filled(b, dict(type="option_roll", symbol="KO", qty=1, expiry=EXP, strike=100, right="C", new_expiry="20270219",
                   new_strike=110, ibkr_account="U2"))
    sm = ar.system_shorts(b.store, ACCT)
    assert ar.leg_key("U2", "KO", EXP, 100, "C") not in sm and sm[ar.leg_key("U2", "KO", "20270219", 110, "C")]["qty"] == 1
    later = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    owner_buyback = dict(sec="OPT", book="real", side="BOT", ref=None, acct=ACCT, sym="XOM", exp=EXP, k=100.0,
                       right="P", qty=1, t=later)
    assert k not in ar.system_shorts(b.store, ACCT, [owner_buyback])            # the owner bought it back
    early = dict(owner_buyback, t="2026-01-01T00:00:00+00:00")
    assert ar.system_shorts(b.store, ACCT, [early])[k]["qty"] == 1           # before the system's open: not this


def _leg(qty=2, longs=((90.0, 2),)):
    return dict(acct=ACCT, symbol="XOM", expiry=EXP, strike=100.0, right="P", qty=qty, mark=0, avg=0,
                longs=[dict(strike=k, qty=q) for k, q in longs])


def test_close_intents_are_one_combo_per_bought_leg_never_more_than_the_systems():
    sys_ = dict(type="put_spread_open", qty=2, partners={90.0: 2})
    its, prob = ar.close_intents(_leg(), sys_, {100.0: 15.0, 90.0: 6.0}, "why", ACCT, 2)
    assert prob is None and len(its) == 1
    it = its[0]
    assert it["type"] == "put_spread_close" and it["qty"] == 2 and it["short_strike"] == 100 and it["long_strike"] == 90
    assert it["limit"] == pytest.approx(min(10.0, 9.0 + max(ar.PAD_MIN, 9.0 * ar.PAD_PCT)))
    assert it["meta"]["rule"] == "assignment_risk" and it["meta"]["system_plan"] and it["ibkr_account"] == ACCT
    its, _ = ar.close_intents(_leg(qty=3, longs=((90.0, 3),)), sys_, {100.0: 15.0, 90.0: 6.0}, "w", ACCT, 2)
    assert its[0]["qty"] == 2                                                # the owner's third contract is not touched
    two = dict(type="put_spread_open", qty=2, partners={90.0: 1, 80.0: 1})
    its, prob = ar.close_intents(_leg(longs=((90.0, 1), (80.0, 1))), two, {100.0: 15.0, 90.0: 6.0, 80.0: 2.0}, "w",
                                 ACCT, 2)
    assert prob is None and sorted((i["long_strike"], i["qty"]) for i in its) == [(80.0, 1), (90.0, 1)]
    call = dict(acct=ACCT, symbol="MSFT", expiry=EXP, strike=100.0, right="C", qty=1, longs=[dict(strike=90.0, qty=2)])
    its, _ = ar.close_intents(call, dict(type="debit_spread_open", qty=1, partners={90.0: 1}),
                              {100.0: 5.0, 90.0: 13.0}, "w", ACCT, 1)
    assert its[0]["type"] == "debit_spread_close" and its[0]["qty"] == 1 and its[0]["limit"] < 8.0
    assert ar.close_intents(_leg(), sys_, {90.0: 6.0}, "w", ACCT, 2) == ([], "price")
    its, prob = ar.close_intents(_leg(), sys_, {100.0: 15.0}, "w", ACCT, 2)
    assert its == [] and prob == "price"
    assert ar.close_intents(_leg(longs=()), sys_, {100.0: 15.0}, "w", ACCT, 2) == ([], "leg")


def test_what_exercise_leaves_is_said_for_what_is_really_held():
    call = dict(symbol="KO", strike=100.0, right="C", longs=[])
    assert ar._if_exercised(call, 1, 100) == "100 of the 100 KO shares held are sold at 100"
    assert ar._if_exercised(call, 1, 0).startswith("the account is short 100 KO")
    assert "covers them" in ar._if_exercised(dict(call, longs=[dict(strike=90.0)]), 1, 0)
    assert ar._if_exercised(_leg(), 2, 0).startswith("the account buys 200 XOM at 100 ($20,000)")


# ------------------------------------------------------------------ the afternoon check
def _spread_case(tmp_path, cash=2_000, refuse=None, short_qty=-2):
    b = Bridge(tmp_path, refuse=refuse)
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=2, expiry=EXP, short_strike=100, long_strike=90))
    snapshot(tmp_path, [opt("XOM", short_qty, 100, "P", mark=15.0, avg=2.0), opt("XOM", -short_qty, 90, "P", mark=6.0,
                                                                                avg=1.0)], cash=cash)
    stream = {key("XOM", 100, "P"): q(14.5, 15.5), key("XOM", 90, "P"): q(5.5, 6.5)}
    return b, stream


def test_the_systems_deep_put_spread_is_closed_when_cash_does_not_cover_the_shares(tmp_path):
    b, stream = _spread_case(tmp_path)
    r = Remote()
    out = ar.run(b, r, NOW, stream=stream, spots={"XOM": 85.0}, divs={})
    assert len(out["made"]) == 1
    it = b.proposed[0]
    assert it["type"] == "put_spread_close" and it["qty"] == 2 and it["meta"]["rule"] == "assignment_risk"
    assert it["source"] == "assignrisk" and it["meta"]["system_plan"]
    assert len(r.sent) == 1 and r.sent[0]["title"] == "Assignment risk: XOM" and r.sent[0]["must"]
    assert "Claude's check" in r.sent[0]["body"] and r.sent[0]["route"] is False
    again = ar.run(b, r, NOW + timedelta(minutes=5), stream=stream, spots={"XOM": 85.0}, divs={})
    assert again["made"] == [] and len(b.proposed) == 1 and len(r.sent) == 1      # once a day


def test_hands_off_my_positions_does_not_stop_the_systems_own_close(tmp_path):
    from ibkr_bridge import handsoff
    b, stream = _spread_case(tmp_path)
    handsoff.set_mine(tmp_path, True, by="Owner (test)")
    ar.run(b, Remote(), NOW, stream=stream, spots={"XOM": 85.0}, divs={})
    it = b.proposed[0]
    assert handsoff.violation(tmp_path, it, b.store) is None                  # XOM has no system share buy
    plain = dict(it, meta={k: v for k, v in it["meta"].items() if k != "system_plan"})
    assert handsoff.violation(tmp_path, plain, b.store)                       # without the stamp it is refused
    handsoff.set_symbol(tmp_path, "XOM", True, by="Owner (test)")
    assert handsoff.violation(tmp_path, it, b.store)                # the owner's hands-off on the name still stops it


def test_the_owners_contract_next_to_the_systems_gets_a_push_and_is_not_closed(tmp_path):
    b, stream = _spread_case(tmp_path, short_qty=-3)                          # the owner sold one more of the same put
    r = Remote()
    ar.run(b, r, NOW, stream=stream, spots={"XOM": 85.0}, divs={})
    assert [i["qty"] for i in b.proposed] == [2]
    assert {m["title"] for m in r.sent} == {"Assignment risk: XOM", "Assignment risk: your XOM 15 Jan 100P"}
    by_owner = [m for m in r.sent if m["title"].startswith("Assignment risk: your")][0]
    assert "x1" in by_owner["body"] and "places nothing" in by_owner["body"]


def test_cash_that_covers_the_shares_means_a_push_and_no_order(tmp_path):
    b, stream = _spread_case(tmp_path, cash=50_000)
    r = Remote()
    out = ar.run(b, r, NOW, stream=stream, spots={"XOM": 85.0}, divs={})
    assert out["made"] == [] and b.proposed == []
    assert [m["title"] for m in r.sent] == ["May be assigned: XOM"] and "nothing is sold" in r.sent[0]["body"]
    ar.run(b, r, NOW + timedelta(days=1), stream=stream, spots={"XOM": 85.0}, divs={})
    assert len(r.sent) == 1                                                  # told once


def test_a_close_already_on_its_way_is_not_doubled_and_the_owner_is_told(tmp_path):
    b, stream = _spread_case(tmp_path)
    b.store.add(dict(type="put_spread_close", account="live", ibkr_account=ACCT, symbol="XOM", qty=2, expiry=EXP,
                     short_strike=100, long_strike=90, limit=9.5), [])
    r = Remote()
    out = ar.run(b, r, NOW, stream=stream, spots={"XOM": 85.0}, divs={})
    assert out["made"] == [] and b.proposed == []
    assert "already waiting" in r.sent[0]["body"]


def test_a_close_the_checks_refuse_tells_the_owner_to_do_it(tmp_path):
    b, stream = _spread_case(tmp_path, refuse="not enough room")
    r = Remote()
    ar.run(b, r, NOW, stream=stream, spots={"XOM": 85.0}, divs={})
    assert "refused" in r.sent[0]["body"] and "buy it back in IBKR" in r.sent[0]["body"]


def test_no_live_price_retries_through_the_slot_and_tells_the_owner_at_its_end(tmp_path):
    b, _ = _spread_case(tmp_path)
    r = Remote()
    when = datetime(2027, 1, 15, 14, 45, tzinfo=ET)                           # expiry day, the stock under the strike
    snapshot(tmp_path, [opt("XOM", -2, 100, "P", mark=2.0, avg=2.0), opt("XOM", 2, 90, "P", mark=1.0, avg=1.0)],
             at=when)
    assert ar.run(b, r, when, stream={}, spots={"XOM": 98.0}, divs={})["made"] == [] and r.sent == []
    late = when.replace(hour=15, minute=30)
    snapshot(tmp_path, [opt("XOM", -2, 100, "P", mark=2.0, avg=2.0), opt("XOM", 2, 90, "P", mark=1.0, avg=1.0)],
             at=late)
    ar.run(b, r, late, stream={}, spots={"XOM": 98.0}, divs={})
    assert b.proposed == [] and "can't be closed automatically" in r.sent[0]["body"]
    assert "no live IBKR price" in r.sent[0]["body"]


def test_ibkrs_own_mark_may_tell_the_owner_but_never_places_an_order(tmp_path):
    b = Bridge(tmp_path)
    snapshot(tmp_path, [opt("XOM", -1, 100, "P", mark=15.0, avg=1.0)], cash=100)
    r = Remote()
    ar.run(b, r, NOW, stream={}, spots={"XOM": 85.0}, divs={})
    assert b.proposed == [] and r.sent[0]["title"].startswith("Assignment risk: your XOM")
    snapshot(tmp_path, [opt("XOM", -1, 100, "P", mark=15.0, avg=1.0)], cash=100, at=NOW - timedelta(minutes=12))
    r2 = Remote()
    ar._load(tmp_path / "assign" / "state.json", {})
    (tmp_path / "assign" / "state.json").unlink()
    ar.run(b, r2, NOW, stream={}, spots={"XOM": 85.0}, divs={})
    assert r2.sent == []                                                     # a 12-minute-old mark: not a price


def test_the_owners_covered_call_before_ex_dividend_gets_a_true_push_and_no_order(tmp_path):
    b = Bridge(tmp_path)
    snapshot(tmp_path, [opt("KO", -1, 100, "C", mark=10.5, avg=1.0), stk("KO", 100)])
    stream = {key("KO", 100, "C"): q(10.0, 10.5)}
    r = Remote()
    out = ar.run(b, r, NOW, stream=stream, spots={"KO": 110.0},
                 divs={"KO": dict(date="2026-12-18", amount=0.50, estimated=False)})
    assert out["made"] == [] and b.proposed == []
    m = r.sent[0]
    assert m["title"].startswith("Assignment risk: your KO") and "places nothing" in m["body"]
    assert "100 of the 100 KO shares held are sold at 100" in m["body"] and "short" not in m["body"]
    assert m["kind"] == "guard" and m["must"]


def test_a_single_sold_put_or_call_is_left_alone_even_on_expiry_day(tmp_path):
    b = Bridge(tmp_path)
    filled(b, dict(type="csp_open", symbol="WMT", qty=1, expiry="20261217", strike=100))
    filled(b, dict(type="cc_open", symbol="KO", qty=1, expiry=EXP, strike=100))
    snapshot(tmp_path, [opt("WMT", -1, 100, "P", mark=2.0, avg=1.0, exp="20261217"),
                        opt("KO", -1, 100, "C", mark=10.5, avg=1.0), stk("KO", 100)], cash=100)
    r = Remote()
    stream = {key("WMT", 100, "P", "20261217"): q(1.5, 2.5), key("KO", 100, "C"): q(10.0, 10.5)}
    out = ar.run(b, r, NOW, stream=stream, spots={"WMT": 98.0, "KO": 110.0},
                 divs={"KO": dict(date="2026-12-18", amount=0.50, estimated=False)})
    assert out == dict(made=[], told=[]) and r.sent == [] and b.proposed == []


def test_nothing_outside_the_slot_or_on_an_old_snapshot(tmp_path):
    b, stream = _spread_case(tmp_path)
    r = Remote()
    assert ar.run(b, r, NOW.replace(hour=11), stream=stream, spots={"XOM": 85.0}, divs={})["made"] == []
    snapshot(tmp_path, [opt("XOM", -2, 100, "P", mark=15.0), opt("XOM", 2, 90, "P", mark=6.0)],
             at=NOW - timedelta(hours=2))
    assert ar.run(b, r, NOW, stream=stream, spots={"XOM": 85.0}, divs={})["made"] == []   # snapshot too old
    assert b.proposed == [] and r.sent == []


def test_the_slot_follows_half_days_and_holidays():
    assert ar.in_slot(datetime(2026, 12, 17, 14, 30, tzinfo=ET))
    assert not ar.in_slot(datetime(2026, 12, 17, 15, 45, tzinfo=ET))
    assert ar.in_slot(datetime(2026, 11, 27, 12, 0, tzinfo=ET))          # day after Thanksgiving: 13:00 close
    assert not ar.in_slot(datetime(2026, 11, 27, 14, 45, tzinfo=ET))
    assert not ar.in_slot(datetime(2026, 12, 25, 15, 0, tzinfo=ET))      # Christmas
    assert ar._late(datetime(2026, 12, 17, 15, 30, tzinfo=ET)) and not ar._late(datetime(2026, 12, 17, 15, 0, tzinfo=ET))


# ------------------------------------------------------------------ after the fact
def fill(fid, sec, side, qty, px, t, sym="XOM", k=None, right=None, exp=None, otype=None, acct=ACCT, ref=None):
    return dict(id=fid, acct=acct, book="real", t=t, sec=sec, sym=sym, exp=exp, k=k, right=right, side=side, qty=qty,
                px=px, ref=ref, otype=otype)


ASSIGN = [fill("o1", "OPT", "BOT", 2, 0.0, "2026-12-17T04:30:00+00:00", k=100.0, right="P", exp=EXP),
          fill("s1", "STK", "BOT", 200, 100.0, "2026-12-17T04:30:00+00:00")]


def test_assignments_are_read_from_the_fills():
    ev = ar.assignments(ASSIGN)
    assert len(ev) == 1 and ev[0]["qty"] == 2 and ev[0]["right"] == "P" and ev[0]["strike"] == 100
    exercised = [fill("o2", "OPT", "SLD", 1, 0.0, "2026-12-17T04:30:00+00:00", k=100.0, right="P", exp=EXP),
                 fill("s2", "STK", "SLD", 100, 100.0, "2026-12-17T04:30:00+00:00")]
    assert ar.assignments(exercised) == []                                  # the owner's BOUGHT put exercised: not this
    odd = [dict(exercised[0]), fill("s3", "STK", "BOT", 100, 100.0, "2026-12-17T04:30:00+00:00")]
    assert ar.assignments(odd) == []                                        # the option leg was SOLD: never this
    expired = [fill("o3", "OPT", "BOT", 1, 0.0, "2026-12-17T04:30:00+00:00", k=70.0, right="P", exp=EXP)]
    assert ar.assignments(expired) == []                                    # a sold put expiring worthless
    call = [fill("o4", "OPT", "BOT", 1, 0.0, "2026-12-17T04:30:00+00:00", sym="KO", k=100.0, right="C", exp=EXP),
            fill("s4", "STK", "SLD", 100, 100.0, "2026-12-17T04:30:00+00:00", sym="KO")]
    assert ar.assignments(call)[0]["right"] == "C"
    other_day = [ASSIGN[0], dict(ASSIGN[1], t="2026-12-19T15:00:00+00:00")]
    assert ar.assignments(other_day) == []
    by_order = [ASSIGN[0], dict(ASSIGN[1], ref="order001")]
    assert ar.assignments(by_order) == []                                   # a system order at the strike: not IBKR's


def _assigned_case(tmp_path, snap_at, cash=-2_000):
    b = Bridge(tmp_path)
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=2, expiry=EXP, short_strike=100, long_strike=90))
    snapshot(tmp_path, [stk("XOM", 200), opt("XOM", 2, 90, "P", mark=6.0)], cash=cash, at=snap_at)
    _fills_file(tmp_path, [])
    return b


def test_a_new_assignment_rings_once_and_the_first_run_only_remembers(tmp_path):
    b = _assigned_case(tmp_path, NOW)
    r = Remote()
    assert ar.check_assigned(b, r, NOW, rows=[]) == [] and r.sent == []     # first run: remembers what is there
    _fills_file(tmp_path, ASSIGN)
    told = ar.check_assigned(b, r, NOW, rows=ASSIGN)
    assert len(told) == 1 and r.sent[0]["title"] == "Assigned: XOM" and r.sent[0]["must"]
    body = r.sent[0]["body"]
    assert "The system's" in body and "early" in body and "stays with the shares" in body and "margin loan" in body
    assert "Held now: +200 XOM" in body
    assert ar.check_assigned(b, r, NOW, rows=ASSIGN) == [] and len(r.sent) == 1


def test_the_push_waits_for_an_account_read_made_after_the_assignment(tmp_path):
    b = _assigned_case(tmp_path, datetime(2026, 12, 16, 19, 0, tzinfo=ET))   # read before the 23:30 assignment
    r = Remote()
    ar.check_assigned(b, r, NOW, rows=[])
    soon = datetime(2026, 12, 16, 23, 45, tzinfo=ET)
    assert ar.check_assigned(b, r, soon, rows=ASSIGN) == [] and r.sent == []   # waits
    later = soon + timedelta(minutes=31)
    ar.check_assigned(b, r, later, rows=ASSIGN)
    assert "next account read shows" in r.sent[0]["body"] and "Held now" not in r.sent[0]["body"]


def test_a_covered_call_assigned_is_not_called_a_short(tmp_path):
    b = Bridge(tmp_path)
    snapshot(tmp_path, [stk("KO", 0)])
    rows = [fill("o4", "OPT", "BOT", 1, 0.0, "2026-12-17T04:30:00+00:00", sym="KO", k=100.0, right="C", exp=EXP),
            fill("s4", "STK", "SLD", 100, 100.0, "2026-12-17T04:30:00+00:00", sym="KO")]
    r = Remote()
    ar.check_assigned(b, r, NOW, rows=[])
    ar.check_assigned(b, r, NOW, rows=rows)
    assert "isn't short" in r.sent[0]["body"] and "buy-to-cover" not in r.sent[0]["body"]


def test_an_old_assignment_is_history_not_news(tmp_path):
    b = Bridge(tmp_path)
    snapshot(tmp_path, [])
    r = Remote()
    ar.check_assigned(b, r, NOW, rows=[])
    assert ar.check_assigned(b, r, NOW + timedelta(days=9), rows=ASSIGN) == [] and r.sent == []


def _fills_file(tmp, rows):
    (tmp / "journal").mkdir(exist_ok=True)
    (tmp / "journal" / "fills.json").write_text(json.dumps({r["id"]: r for r in rows}))
    ar._KEPT.clear()


def test_only_the_systems_own_bought_leg_is_kept_and_only_while_the_shares_are_held(tmp_path):
    b = Bridge(tmp_path)
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=2, expiry=EXP, short_strike=100, long_strike=90))
    _fills_file(tmp_path, ASSIGN)
    snapshot(tmp_path, [stk("XOM", 200), opt("XOM", 2, 90, "P"), opt("XOM", 1, 70, "P"),
                        opt("XOM", 1, 90, "P", acct="U2")])
    assert ar.kept(tmp_path, b.store, ACCT, NOW) == {(ACCT, "XOM", EXP, 90.0, "P")}   # not the owner's 70P, not U2's
    snapshot(tmp_path, [stk("XOM", 0), opt("XOM", 2, 90, "P")])
    ar._KEPT.clear()
    assert ar.kept(tmp_path, b.store, ACCT, NOW) == set()                   # the shares went: on its own again
    snapshot(tmp_path, [stk("XOM", 200), opt("XOM", 2, 90, "P")])
    ar._KEPT.clear()
    assert ar.kept(tmp_path, b.store, ACCT, datetime(2027, 1, 20, 12, tzinfo=ET)) == set()   # after its expiry
    (tmp_path / "by_owner").mkdir(exist_ok=True)
    by_owner = Bridge(tmp_path / "by_owner")
    ar._KEPT.clear()
    assert ar.kept(tmp_path, by_owner.store, ACCT, NOW) == set()                 # the owner's own spread: their plans decide


def test_the_exit_manager_never_sells_a_kept_leg_alone():
    from ibkr_bridge.exits import plan_exits
    from ibkr_bridge.models import AccountState, Position
    st = AccountState(ACCT, 50_000, -2_000, 0, [Position("XOM", "STK", 200, 100.0, 85.0),
                                              Position("XOM", "OPT", 2, 1.0, 0.4, EXP, 90, "P")])
    args = (st, [], [], lambda *a: 0.4, TODAY)
    intents, _ = plan_exits(*args)
    assert intents and intents[0]["type"] == "option_close"                 # -60%: the stop rule would sell it
    intents, notes = plan_exits(*args, kept={("XOM", EXP, 90.0, "P")})
    assert intents == [] and any("kept with the shares" in n for n in notes)


def test_the_real_exit_managers_option_closes_are_the_systems_plan(monkeypatch):
    from types import SimpleNamespace as NS
    from ibkr_bridge import exits, service
    from ibkr_bridge.models import AccountState, Position
    it = dict(type="put_spread_open", account="live", purpose="sleeve", symbol="XOM", expiry=EXP, short_strike=100,
              long_strike=90, qty=1, limit=2.0)
    by_owner = dict(type="option_buy", account="live", purpose="sleeve", symbol="SPY", expiry=EXP, strike=600.0, right="C",
               qty=1, limit=5.0, meta={"strategy": "ask", "asked": True})        # the owner's chat order (propose_option)
    monkeypatch.setattr(exits, "plan_exits", lambda *a, **k: (
        [dict(type="put_spread_close", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=90, limit=0.1,
              meta={"rule": "take"}),
         dict(type="stock_sell", symbol="XOM", qty=5, limit=85.0, meta={"rule": "time"}),
         dict(type="option_close", symbol="SPY", qty=1, expiry=EXP, strike=600.0, right="C", limit=2.0,
              meta={"rule": "18"})], []))
    acct = AccountState(ACCT, 50_000, 20_000, 20_000, [Position("XOM", "OPT", -1, 2.0, 0.1, EXP, 100.0, "P"),
                                                      Position("SPY", "OPT", 1, 5.0, 2.0, EXP, 600.0, "C")])
    me = NS(cfg=NS(live=NS(account=ACCT), exits=None, state_path=Path("/nonexistent")),
            live_accounts=lambda: {ACCT: "active"},
            _with_broker=lambda ro, fn, live=True, account=None: fn(NS(account_state=lambda: acct, open_orders=lambda: [])),
            store=NS(list=lambda statuses=(), limit=0: [
                {"status": "filled", "intent": it}, {"status": "filled", "intent": by_owner}]
                     if "filled" in statuses else []),
            is_live=lambda i: True, swing_positions=lambda live=True: {}, propose=lambda i, now=None: i)
    made = service.Bridge._live_exits(me, None, NOW, [])
    assert made[0]["meta"]["system_plan"] and made[0]["meta"]["rule"] == "take"
    assert not made[1]["meta"].get("system_plan")                           # a share sale is never stamped
    assert not made[2]["meta"].get("system_plan")                 # an option asked for in chat: hands-off still holds


def test_two_closes_of_one_spread_can_not_both_work(tmp_path):
    from ibkr_bridge.config import Config, LiveConfig
    from ibkr_bridge.broker import FakeBroker
    from ibkr_bridge.models import AccountState, Position
    from ibkr_bridge.service import Bridge as RealBridge
    cfg = Config(state_dir=str(tmp_path))
    cfg.live = LiveConfig(enabled=True, account=ACCT, sleeve_enabled=True)
    pos = [Position("XOM", "OPT", -2, 2.0, 15.0, EXP, 100.0, "P"), Position("XOM", "OPT", 2, 1.0, 6.0, EXP, 90.0, "P")]
    real = FakeBroker(AccountState(ACCT, 50_000, 10_000, 10_000, pos), live=True)
    b = RealBridge(cfg, Store(tmp_path / "t.db"), lambda ro: real, lambda ro, acct=None: real)
    it = dict(type="put_spread_close", account="live", purpose="sleeve", ibkr_account=ACCT, symbol="XOM", qty=2,
              expiry=EXP, short_strike=100, long_strike=90, limit=9.5)
    first = b.store.add(dict(it), [])
    b.store.set_status(first["id"], "submitted", "order ids ['1']", now=NOW)
    st = AccountState(ACCT, 50_000, 10_000, 10_000, pos)
    assert "would sell more than held" in str(b._exit_overlap(dict(it), st, NOW))
    other = dict(it, long_strike=80)                                         # a different spread: not counted
    assert b._exit_overlap(other, st, NOW) is None


# ------------------------------------------------------------------ dividends
class _Series:
    def __init__(self, days, amts):
        self.index = [datetime.combine(d, datetime.min.time()) for d in days]
        self.values = amts


def _fake_yf(monkeypatch, days, amts, cal):
    t = SimpleNamespace(dividends=_Series(days, amts), calendar=cal)
    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=lambda s: t))


def test_dividend_dates_announced_estimated_or_unknown(monkeypatch):
    q_days = [date(2025, 9, 15), date(2025, 12, 15), date(2026, 3, 16), date(2026, 6, 15), date(2026, 9, 14)]
    _fake_yf(monkeypatch, q_days, [0.5] * 5, {"Ex-Dividend Date": date(2026, 12, 18)})
    assert REAL_FETCH("KO", TODAY) == dict(date="2026-12-18", amount=0.5, estimated=False)
    _fake_yf(monkeypatch, q_days, [0.5] * 5, {"Ex-Dividend Date": date(2026, 9, 14)})   # Yahoo shows the past one
    assert REAL_FETCH("KO", TODAY)["date"] is None        # the usual date has passed unpaid: not trusted
    later = [date(2025, 10, 15), date(2026, 1, 15), date(2026, 4, 15), date(2026, 7, 15), date(2026, 10, 15)]
    _fake_yf(monkeypatch, later, [0.5] * 5, {"Ex-Dividend Date": date(2026, 10, 15)})
    d = REAL_FETCH("KO", TODAY)
    assert d["estimated"] and d["date"] == (date(2026, 10, 15) + timedelta(days=91)).isoformat()
    odd = [date(2025, 1, 2), date(2025, 2, 20), date(2025, 7, 1), date(2025, 8, 1), date(2026, 9, 1)]
    _fake_yf(monkeypatch, odd, [0.5] * 5, {})
    assert REAL_FETCH("XYZ", TODAY)["date"] is None                     # irregular: no date to act on
    _fake_yf(monkeypatch, [], [], {})
    assert REAL_FETCH("ABC", TODAY)["date"] is None


def test_the_dividend_read_is_cached_per_day_and_a_failure_retried_later(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(ar, "_fetch_div", lambda s, t: calls.append(s) or dict(date=None, amount=None, estimated=False))
    now = NOW.astimezone(timezone.utc)
    ar.dividend(tmp_path, "KO", TODAY, now)
    ar.dividend(tmp_path, "KO", TODAY, now + timedelta(hours=1))
    assert calls == ["KO"]
    monkeypatch.setattr(ar, "_fetch_div", lambda s, t: calls.append(s) or None)
    ar.dividend(tmp_path, "PG", TODAY, now)
    ar.dividend(tmp_path, "PG", TODAY, now + timedelta(minutes=10))
    assert calls == ["KO", "PG"]
    ar.dividend(tmp_path, "PG", TODAY, now + timedelta(minutes=40))
    assert calls == ["KO", "PG", "PG"]


def test_a_close_that_did_not_fill_is_tried_and_told_again_the_next_day(tmp_path):
    b, stream = _spread_case(tmp_path, refuse=None)
    r = Remote()
    ar.run(b, r, NOW, stream=stream, spots={"XOM": 85.0}, divs={})
    first = b.store.list(statuses=("proposed",))[0]
    b.store.set_status(first["id"], "expired", "not filled")
    nxt = NOW + timedelta(days=1)                                            # Friday, same slot
    snapshot(tmp_path, [opt("XOM", -2, 100, "P", mark=15.0, avg=2.0), opt("XOM", 2, 90, "P", mark=6.0, avg=1.0)],
             cash=2_000, at=nxt)
    stream2 = {k: q(v["bid"], v["ask"], at=nxt - timedelta(minutes=1)) for k, v in stream.items()}
    b.refuse = "no room today"
    ar.run(b, r, nxt, stream=stream2, spots={"XOM": 85.0}, divs={})
    assert len(b.proposed) == 2 and len(r.sent) == 2 and "refused" in r.sent[1]["body"]


def test_an_unpriced_bought_leg_is_retried_and_the_priced_one_never_sent_twice(tmp_path):
    b = Bridge(tmp_path)
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=90))
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=80))
    rows = [opt("XOM", -2, 100, "P", mark=15.0, avg=2.0), opt("XOM", 1, 90, "P", mark=6.0, avg=1.0),
            opt("XOM", 1, 80, "P", mark=2.0, avg=0.5)]
    snapshot(tmp_path, rows, cash=2_000)
    part = {key("XOM", 100, "P"): q(14.5, 15.5), key("XOM", 90, "P"): q(5.5, 6.5)}
    r = Remote()
    ar.run(b, r, NOW, stream=part, spots={"XOM": 85.0}, divs={})
    assert [(i["long_strike"], i["qty"]) for i in b.proposed] == [(90.0, 1)]
    full = dict(part, **{key("XOM", 80, "P"): q(1.5, 2.5)})
    ar.run(b, r, NOW + timedelta(minutes=2), stream=full, spots={"XOM": 85.0}, divs={})
    assert [(i["long_strike"], i["qty"]) for i in b.proposed] == [(90.0, 1), (80.0, 1)]    # no second 90 combo
    assert not any("already waiting" in m["body"] for m in r.sent)          # its own order isn't "someone else's"
    ar.run(b, r, NOW + timedelta(minutes=4), stream=full, spots={"XOM": 85.0}, divs={})
    assert len(b.proposed) == 2


def test_the_owners_extra_contracts_next_to_a_single_are_still_told(tmp_path):
    b = Bridge(tmp_path)
    filled(b, dict(type="csp_open", symbol="WMT", qty=1, expiry=EXP, strike=100))
    snapshot(tmp_path, [opt("WMT", -2, 100, "P", mark=10.0, avg=1.0)], cash=100)
    r = Remote()
    ar.run(b, r, NOW, stream={key("WMT", 100, "P"): q(9.5, 10.5)}, spots={"WMT": 90.0}, divs={})
    assert b.proposed == [] and len(r.sent) == 1 and "x1" in r.sent[0]["body"] and "your" in r.sent[0]["title"]


def test_a_partly_covered_call_says_both_parts():
    call = dict(symbol="KO", strike=100.0, right="C", longs=[])
    assert ar._if_exercised(call, 2, 100) == "the 100 KO shares held are sold at 100 and the account is short 100 more"


def test_the_assignment_push_trusts_the_ibkr_read_time_not_the_file_time(tmp_path):
    b = Bridge(tmp_path)
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        at="2026-12-17T05:00:00+00:00", read_at="2026-12-17T04:20:00+00:00",     # read before, written after 04:30
        all_positions=[stk("XOM", 0)], account=dict(account_id=ACCT, cash=5_000))))
    r = Remote()
    ar.check_assigned(b, r, NOW, rows=[])
    ar.check_assigned(b, r, datetime(2026, 12, 16, 23, 45, tzinfo=ET), rows=ASSIGN)    # 15 min after it
    assert r.sent == []                                                      # waits for a read made after it


def test_a_bought_strike_whose_contracts_were_closed_is_not_kept(tmp_path):
    b = Bridge(tmp_path)
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=90))
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=80))
    filled(b, dict(type="put_spread_close", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=80))
    _fills_file(tmp_path, [dict(ASSIGN[0], qty=1), dict(ASSIGN[1], qty=100)])
    snapshot(tmp_path, [stk("XOM", 100), opt("XOM", 1, 90, "P"), opt("XOM", 1, 80, "P")])
    assert ar.kept(tmp_path, b.store, ACCT, NOW) == {(ACCT, "XOM", EXP, 90.0, "P")}      # the owner's 80P stays theirs


def _exit_manager(monkeypatch, filled_intents, positions, closes):
    from types import SimpleNamespace as NS
    from ibkr_bridge import exits, service
    from ibkr_bridge.models import AccountState
    monkeypatch.setattr(exits, "plan_exits", lambda *a, **k: (closes, []))
    acct = AccountState(ACCT, 50_000, 20_000, 20_000, positions)
    me = NS(cfg=NS(live=NS(account=ACCT), exits=None, state_path=Path("/nonexistent")),
            live_accounts=lambda: {ACCT: "active"},
            _with_broker=lambda ro, fn, live=True, account=None: fn(NS(account_state=lambda: acct, open_orders=lambda: [])),
            store=NS(list=lambda statuses=(), limit=0: [{"status": "filled", "intent": x} for x in filled_intents]
                     if "filled" in statuses else []),
            is_live=lambda i: True, swing_positions=lambda live=True: {}, propose=lambda i, now=None: i)
    return service.Bridge._live_exits(me, None, NOW, [])


def test_the_stamp_never_covers_more_than_the_system_opened_or_the_other_right(monkeypatch):
    from ibkr_bridge.models import Position
    sys_call = dict(type="option_buy", account="live", purpose="sleeve", symbol="SPY", expiry=EXP, strike=600.0,
                    right="C", qty=1, limit=5.0, meta={"strategy": "swingdesk"})
    close2 = dict(type="option_close", symbol="SPY", qty=2, expiry=EXP, strike=600.0, right="C", limit=2.0,
                  meta={"rule": "18"})
    made = _exit_manager(monkeypatch, [sys_call], [Position("SPY", "OPT", 2, 5.0, 2.0, EXP, 600.0, "C")], [close2])
    assert not made[0]["meta"].get("system_plan")                     # the owner holds one more than the system opened
    made = _exit_manager(monkeypatch, [sys_call], [Position("SPY", "OPT", 1, 5.0, 2.0, EXP, 600.0, "C")],
                         [dict(close2, qty=1)])
    assert made[0]["meta"]["system_plan"]
    put_close = dict(close2, qty=1, right="P")
    made = _exit_manager(monkeypatch, [sys_call], [Position("SPY", "OPT", 1, 5.0, 2.0, EXP, 600.0, "P")], [put_close])
    assert not made[0]["meta"].get("system_plan")                     # the system's 600C says nothing about the owner's 600P
    closed = dict(type="option_close", account="live", purpose="sleeve", symbol="SPY", expiry=EXP, strike=600.0,
                  right="C", qty=1, limit=3.0)
    made = _exit_manager(monkeypatch, [closed, sys_call], [Position("SPY", "OPT", 1, 5.0, 2.0, EXP, 600.0, "C")],
                         [dict(close2, qty=1)])
    assert not made[0]["meta"].get("system_plan")                     # the system's one was closed: this one is the owner's


def test_a_second_close_refused_later_in_the_day_still_rings(tmp_path):
    b = Bridge(tmp_path)
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=90))
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=80))
    snapshot(tmp_path, [opt("XOM", -2, 100, "P", mark=15.0, avg=2.0), opt("XOM", 1, 90, "P", mark=6.0, avg=1.0),
                        opt("XOM", 1, 80, "P", mark=2.0, avg=0.5)], cash=2_000)
    part = {key("XOM", 100, "P"): q(14.5, 15.5), key("XOM", 90, "P"): q(5.5, 6.5)}
    r = Remote()
    ar.run(b, r, NOW, stream=part, spots={"XOM": 85.0}, divs={})
    b.refuse = "no room"
    ar.run(b, r, NOW + timedelta(minutes=2), stream=dict(part, **{key("XOM", 80, "P"): q(1.5, 2.5)}),
           spots={"XOM": 85.0}, divs={})
    assert len(r.sent) == 2 and "refused" in r.sent[1]["body"]


def test_the_cant_push_counts_only_what_is_left(tmp_path):
    b = Bridge(tmp_path)
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=90))
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=80))
    snapshot(tmp_path, [opt("XOM", -2, 100, "P", mark=15.0, avg=2.0), opt("XOM", 1, 90, "P", mark=6.0, avg=1.0),
                        opt("XOM", 1, 80, "P", mark=2.0, avg=0.5)], cash=2_000)
    part = {key("XOM", 100, "P"): q(14.5, 15.5), key("XOM", 90, "P"): q(5.5, 6.5)}
    r = Remote()
    ar.run(b, r, NOW, stream=part, spots={"XOM": 85.0}, divs={})
    late = NOW.replace(hour=15, minute=30)
    snapshot(tmp_path, [opt("XOM", -2, 100, "P", mark=15.0, avg=2.0), opt("XOM", 1, 90, "P", mark=6.0, avg=1.0),
                        opt("XOM", 1, 80, "P", mark=2.0, avg=0.5)], cash=2_000, at=late)
    part2 = {k: q(v["bid"], v["ask"], at=late - timedelta(minutes=1)) for k, v in part.items()}
    ar.run(b, r, late, stream=part2, spots={"XOM": 85.0}, divs={})
    cant = [m for m in r.sent if "can't be closed" in m["body"]]
    assert len(cant) == 1 and "100P x1 " in cant[0]["body"]


def test_the_cash_covered_push_counts_the_owners_contract_not_the_single(tmp_path):
    b = Bridge(tmp_path)
    filled(b, dict(type="csp_open", symbol="WMT", qty=1, expiry=EXP, strike=100))
    snapshot(tmp_path, [opt("WMT", -2, 100, "P", mark=10.0, avg=1.0)], cash=50_000)
    r = Remote()
    ar.run(b, r, NOW, stream={key("WMT", 100, "P"): q(9.5, 10.5)}, spots={"WMT": 90.0}, divs={})
    assert r.sent[0]["title"] == "May be assigned: WMT" and "Your sold WMT 15 Jan 100P x1 " in r.sent[0]["body"]
    assert "buys 100 WMT" in r.sent[0]["body"]


# ------------------------------------------------------------------ whose contract, and which price
def test_after_the_owners_buyback_and_resale_only_the_systems_contract_is_closed(tmp_path):
    b, stream = _spread_case(tmp_path)
    later = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    _fills_file(tmp_path, [dict(id="f1", sec="OPT", book="real", side="BOT", ref=None, acct=ACCT, sym="XOM", exp=EXP,
                                k=100.0, right="P", qty=1, px=10.0, t=later)])
    ar.run(b, Remote(), NOW, stream=stream, spots={"XOM": 85.0}, divs={})
    assert [i["qty"] for i in b.proposed] == [1]                              # the owner holds the other short


def test_a_single_deep_put_with_cash_rings_nothing(tmp_path):
    b = Bridge(tmp_path)
    filled(b, dict(type="csp_open", symbol="WMT", qty=1, expiry=EXP, strike=100))
    snapshot(tmp_path, [opt("WMT", -1, 100, "P", mark=10.0, avg=1.0)], cash=50_000)
    r = Remote()
    ar.run(b, r, NOW, stream={key("WMT", 100, "P"): q(9.5, 10.5)}, spots={"WMT": 90.0}, divs={})
    assert r.sent == [] and b.proposed == []


def test_a_stale_stream_line_is_not_a_price(tmp_path):
    b, stream = _spread_case(tmp_path)
    snapshot(tmp_path, [opt("XOM", -2, 100, "P", mark=2.0, avg=2.0), opt("XOM", 2, 90, "P", mark=1.0, avg=1.0)])
    old = {k: q(v["bid"], v["ask"], at=NOW - timedelta(minutes=30)) for k, v in stream.items()}
    r = Remote()
    ar.run(b, r, NOW, stream=old, spots={"XOM": 85.0}, divs={})
    assert b.proposed == [] and r.sent == []


def test_a_system_close_is_never_priced_from_ibkrs_mark(tmp_path):
    b, stream = _spread_case(tmp_path)
    only_long = {key("XOM", 90, "P"): stream[key("XOM", 90, "P")]}       # the sold leg has only IBKR's mark
    ar.run(b, Remote(), NOW, stream=only_long, spots={"XOM": 85.0}, divs={})
    assert b.proposed == []


def test_a_contract_both_the_owner_and_the_system_opened_is_not_stamped(monkeypatch):
    from ibkr_bridge.models import Position
    mine = dict(type="option_buy", account="live", purpose="sleeve", symbol="SPY", expiry=EXP, strike=600.0, right="C",
                qty=1, limit=5.0, meta={"strategy": "ask", "asked": True})
    sys_ = dict(mine, meta={"strategy": "swingdesk"})
    made = _exit_manager(monkeypatch, [sys_, mine], [Position("SPY", "OPT", 1, 5.0, 2.0, EXP, 600.0, "C")],
                         [dict(type="option_close", symbol="SPY", qty=1, expiry=EXP, strike=600.0, right="C", limit=2.0,
                               meta={"rule": "18"})])
    assert not made[0]["meta"].get("system_plan")                     # which one is left is unknown: hands-off decides


def _real_bridge(tmp_path, pos):
    from ibkr_bridge.config import Config, LiveConfig
    from ibkr_bridge.broker import FakeBroker
    from ibkr_bridge.models import AccountState
    from ibkr_bridge.service import Bridge as RealBridge
    cfg = Config(state_dir=str(tmp_path))
    cfg.live = LiveConfig(enabled=True, account=ACCT, sleeve_enabled=True)
    real = FakeBroker(AccountState(ACCT, 50_000, 10_000, 10_000, pos), live=True)
    return RealBridge(cfg, Store(tmp_path / "t.db"), lambda ro: real, lambda ro, acct=None: real)


def test_a_spread_is_held_as_many_times_as_its_smaller_leg(tmp_path):
    from ibkr_bridge.models import AccountState, Position
    pos = [Position("XOM", "OPT", -2, 2.0, 15.0, EXP, 100.0, "P"), Position("XOM", "OPT", 1, 1.0, 6.0, EXP, 90.0, "P")]
    b = _real_bridge(tmp_path, pos)
    it = dict(type="put_spread_close", account="live", purpose="sleeve", ibkr_account=ACCT, symbol="XOM", qty=1,
              expiry=EXP, short_strike=100, long_strike=90, limit=9.5)
    first = b.store.add(dict(it), [])
    b.store.set_status(first["id"], "submitted", "order ids ['1']", now=NOW)
    assert "would sell more than held" in str(b._exit_overlap(dict(it), AccountState(ACCT, 50_000, 1, 1, pos), NOW))


def test_the_combo_overlap_check_runs_when_a_close_is_proposed(tmp_path, monkeypatch):
    from ibkr_bridge.models import Position
    pos = [Position("XOM", "OPT", -2, 2.0, 15.0, EXP, 100.0, "P"), Position("XOM", "OPT", 2, 1.0, 6.0, EXP, 90.0, "P")]
    b = _real_bridge(tmp_path, pos)
    seen = []
    monkeypatch.setattr(type(b), "_exit_overlap", lambda self, intent, st, now=None: seen.append(intent["type"]))
    b.propose(dict(type="put_spread_close", account="live", purpose="sleeve", ibkr_account=ACCT, symbol="XOM", qty=2,
                   expiry=EXP, short_strike=100, long_strike=90, limit=9.5), now=NOW)
    assert seen == ["put_spread_close"]


def test_a_close_that_cant_be_built_is_told_again_the_next_day(tmp_path):
    b, _ = _spread_case(tmp_path)
    r = Remote()
    for d in (NOW, NOW + timedelta(days=1)):
        late = d.replace(hour=15, minute=30)
        snapshot(tmp_path, [opt("XOM", -2, 100, "P", mark=15.0, avg=2.0), opt("XOM", 2, 90, "P", mark=6.0, avg=1.0)],
                 cash=2_000, at=late)
        ar.run(b, r, late, stream={}, spots={"XOM": 85.0}, divs={})
    assert sum("can't be closed automatically" in m["body"] for m in r.sent) == 2


def test_the_cant_push_counts_what_was_really_sent_even_when_the_sold_legs_quote_goes_stale(tmp_path):
    b = Bridge(tmp_path)
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=90))
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=80))
    rows = [opt("XOM", -2, 100, "P", mark=15.0, avg=2.0), opt("XOM", 1, 90, "P", mark=6.0, avg=1.0),
            opt("XOM", 1, 80, "P", mark=2.0, avg=0.5)]
    snapshot(tmp_path, rows, cash=2_000)
    r = Remote()
    ar.run(b, r, NOW, stream={key("XOM", 100, "P"): q(14.5, 15.5), key("XOM", 90, "P"): q(5.5, 6.5)},
           spots={"XOM": 85.0}, divs={})
    late = NOW.replace(hour=15, minute=35)
    snapshot(tmp_path, rows, cash=2_000, at=late)
    ar.run(b, r, late, stream={}, spots={"XOM": 85.0}, divs={})           # the sold leg's own quote went stale
    cant = [m for m in r.sent if "can't be closed" in m["body"]]
    assert len(cant) == 1 and "100P x1 " in cant[0]["body"]


def test_a_contract_the_owner_also_bought_in_the_ibkr_app_is_not_stamped(monkeypatch, tmp_path):
    from ibkr_bridge.models import Position
    from types import SimpleNamespace as NS
    from ibkr_bridge import exits, service
    from ibkr_bridge.models import AccountState
    sys_call = dict(type="option_buy", account="live", purpose="sleeve", symbol="SPY", expiry=EXP, strike=600.0,
                    right="C", qty=3, limit=5.0, meta={"strategy": "swingdesk"})
    close = dict(type="option_close", symbol="SPY", qty=3, expiry=EXP, strike=600.0, right="C", limit=2.0,
                 meta={"rule": "21"})
    (tmp_path / "journal").mkdir()
    (tmp_path / "journal" / "fills.json").write_text(json.dumps({"x": dict(
        sec="OPT", book="real", ref=None, side="BOT", px=5.0, acct=ACCT, sym="SPY", exp=EXP, k=600.0, right="C",
        qty=2, t="2026-12-10T15:00:00+00:00")}))
    monkeypatch.setattr(exits, "plan_exits", lambda *a, **k: ([close], []))
    acct = AccountState(ACCT, 50_000, 20_000, 20_000, [Position("SPY", "OPT", 3, 5.0, 2.0, EXP, 600.0, "C")])
    me = NS(cfg=NS(live=NS(account=ACCT), exits=None, state_path=tmp_path), live_accounts=lambda: {ACCT: "active"},
            _with_broker=lambda ro, fn, live=True, account=None: fn(NS(account_state=lambda: acct, open_orders=lambda: [])),
            store=NS(list=lambda statuses=(), limit=0: [{"status": "filled", "intent": sys_call}]
                     if "filled" in statuses else []),
            is_live=lambda i: True, swing_positions=lambda live=True: {}, propose=lambda i, now=None: i)
    made = service.Bridge._live_exits(me, None, NOW, [])
    assert not made[0]["meta"].get("system_plan")


def test_a_close_that_filled_is_not_counted_twice_so_the_rest_still_rings(tmp_path):
    b = Bridge(tmp_path)
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=90))
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=80))
    rows = [opt("XOM", -2, 100, "P", mark=15.0, avg=2.0), opt("XOM", 1, 90, "P", mark=6.0, avg=1.0),
            opt("XOM", 1, 80, "P", mark=2.0, avg=0.5)]
    snapshot(tmp_path, rows, cash=2_000)
    r = Remote()
    ar.run(b, r, NOW, stream={key("XOM", 100, "P"): q(14.5, 15.5), key("XOM", 90, "P"): q(5.5, 6.5)},
           spots={"XOM": 85.0}, divs={})
    sent = b.store.list(statuses=("proposed",))[0]
    b.store.set_status(sent["id"], "filled")                                 # the 90 combo filled
    late = NOW.replace(hour=15, minute=35)
    snapshot(tmp_path, [opt("XOM", -1, 100, "P", mark=15.0, avg=2.0), opt("XOM", 1, 80, "P", mark=2.0, avg=0.5)],
             cash=2_000, at=late)
    ar.run(b, r, late, stream={key("XOM", 100, "P"): q(14.5, 15.5, at=late - timedelta(minutes=1))},
           spots={"XOM": 85.0}, divs={})
    cant = [m for m in r.sent if "can't be closed" in m["body"]]
    assert len(cant) == 1 and "100P x1 " in cant[0]["body"]


def test_a_refused_close_leaves_its_contracts_counted_as_open(tmp_path):
    b = Bridge(tmp_path, refuse="no room")
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=90))
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=80))
    rows = [opt("XOM", -2, 100, "P", mark=15.0, avg=2.0), opt("XOM", 1, 90, "P", mark=6.0, avg=1.0),
            opt("XOM", 1, 80, "P", mark=2.0, avg=0.5)]
    late = NOW.replace(hour=15, minute=35)
    snapshot(tmp_path, rows, cash=2_000, at=late)
    r = Remote()
    ar.run(b, r, late, stream={key("XOM", 100, "P"): q(14.5, 15.5, at=late - timedelta(minutes=1)),
                               key("XOM", 90, "P"): q(5.5, 6.5, at=late - timedelta(minutes=1))},
           spots={"XOM": 85.0}, divs={})
    cant = [m for m in r.sent if "can't be closed" in m["body"]]
    assert len(cant) == 1 and "100P x2 " in cant[0]["body"]                   # the refused x1 is still open too


def test_a_close_sent_in_the_same_late_pass_is_not_asked_of_the_owner_again(tmp_path):
    b = Bridge(tmp_path)
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=90))
    filled(b, dict(type="put_spread_open", symbol="XOM", qty=1, expiry=EXP, short_strike=100, long_strike=80))
    late = NOW.replace(hour=15, minute=35)
    snapshot(tmp_path, [opt("XOM", -2, 100, "P", mark=15.0, avg=2.0), opt("XOM", 1, 90, "P", mark=6.0, avg=1.0),
                        opt("XOM", 1, 80, "P", mark=2.0, avg=0.5)], cash=2_000, at=late)
    r = Remote()
    ar.run(b, r, late, stream={key("XOM", 100, "P"): q(14.5, 15.5, at=late - timedelta(minutes=1)),
                               key("XOM", 90, "P"): q(5.5, 6.5, at=late - timedelta(minutes=1))},
           spots={"XOM": 85.0}, divs={})
    assert [i["qty"] for i in b.proposed] == [1]
    cant = [m for m in r.sent if "can't be closed" in m["body"]]
    assert len(cant) == 1 and "100P x1 " in cant[0]["body"]
