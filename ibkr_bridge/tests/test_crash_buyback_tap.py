"""The buy-backs the crash plan promises reach the owner's tap with the reasons on the order, also when the
report card has cut the 'reentry' strategy.
"""
import json
from types import SimpleNamespace as NS

import pytest

from ibkr_bridge import overlimit
from ibkr_bridge.tests.test_accounts import NOW, PLAN, setup

BUY = {**PLAN, "symbol": "AAPL", "qty": 5, "limit": 100.0, "stop": 95.0,
       "meta": {"strategy": "reentry", "crash_buyback": True, "claude_decided": True, "reentry": True, "auto": True}}


def _cut(tmp_path):
    (tmp_path / "evidence").mkdir(exist_ok=True)
    (tmp_path / "evidence" / "cut.json").write_text(json.dumps({"reentry": {"why": "the average result is below zero"}}))


def _meta(**kw):
    return {**BUY, "meta": {**BUY["meta"], **kw}}


def test_it_waits_for_the_owners_tap_with_the_reason_on_it(tmp_path):
    b, real = setup(tmp_path)
    _cut(tmp_path)
    p = b.propose(dict(BUY), now=NOW)
    assert p["status"] == "proposed", p["message"]
    assert any("cut by the report card" in x for x in p["intent"]["meta"]["over_limit"])
    assert "YOUR CALL" in p["intent"]["rationale"] and p["intent"]["meta"]["tier"] == "approve"
    b.autopilot(now=NOW)
    assert b.store.get(p["id"])["status"] == "proposed"
    for by in ("standing approval (claude)", "claude (round)", "autopilot"):
        with pytest.raises(ValueError):
            b.approve(p["id"], confirm=lambda *a: True, by=by, now=NOW)
    assert b.store.get(p["id"])["status"] == "proposed"
    b.approve(p["id"], confirm=lambda *a: True, by="Owner (app)", now=NOW)
    assert b.store.get(p["id"])["status"] == "submitted"


@pytest.mark.parametrize("kw", [dict(crash_buyback=False), dict(claude_decided=False)])
def test_any_other_buy_of_a_cut_strategy_waits_with_a_warning(tmp_path, kw):
    b, _ = setup(tmp_path)
    _cut(tmp_path)
    p = b.propose(_meta(**kw), now=NOW)
    your_call(p, "cut by the report card")


def test_hard_limits_still_refuse_it(tmp_path):
    b, _ = setup(tmp_path)
    _cut(tmp_path)
    p = b.propose({**BUY, "qty": 600}, now=NOW)                  # no cash: still refused
    assert p["status"] == "rejected"
    p = b.propose({**BUY, "qty": 200, "stop": 90.0}, now=NOW)    # 2,000 at risk = over 2%: a warning, the owner's call
    your_call(p, "over the hard 2% ceiling")


def test_a_switched_off_part_still_refuses_it(tmp_path):
    from ibkr_bridge import sysctl
    b, _ = setup(tmp_path)
    (tmp_path / "ai").mkdir(exist_ok=True)
    (tmp_path / "ai" / "sysctl.json").write_text(json.dumps({"switches": {"reentry": {"on": False, "by": "Owner (app)"}}}))
    assert sysctl.violation(tmp_path, dict(BUY))
    p = b.propose(dict(BUY), now=NOW)                            # switched off by the owner = stays off
    assert p["status"] == "rejected" and "switched OFF" in p["message"]


def test_the_extra_soft_reasons_are_for_crash_buy_backs_only():
    v = ["strategy cut by the report card — x", "costs: the round trip …",
         "needs $9,000 but only $2,000 cash is free (no margin)"]
    soft, hard = overlimit.split(v, BUY)
    assert soft == v[:2] and hard == v[2:]
    for it in (None, PLAN, _meta(crash_buyback=False), _meta(claude_decided=False), {**BUY, "type": "option_buy"}):
        assert overlimit.split(v, it) == ([], v)


def test_a_low_score_and_a_busy_day_do_not_drop_it(monkeypatch):
    monkeypatch.setattr(overlimit, "today_symbols", lambda s, n: {f"S{i}" for i in range(6)})
    monkeypatch.setattr(overlimit, "hard_caps", lambda *a: [])
    v = ["strategy cut by the report card — x"]
    it, left = overlimit.apply(_meta(score={"value": 20}), v, None, None, NOW)
    assert left == [] and it["meta"]["over_limit"] == v
    other = _meta(score={"value": 20}, crash_buyback=False)
    assert overlimit.apply(other, ["NEM would be 25% of net liq (max 20%)"], None, None, NOW)[1]


def test_the_owners_tap_waives_the_same_reasons_at_approval():
    st = NS(net_liq=50_000, stock_value=lambda s: 0.0)
    left, waived = overlimit.waive(["strategy cut by the report card — x"], BUY, st)
    assert left == [] and waived
    assert overlimit.waive(["strategy cut by the report card — x"], PLAN, st)[0]


# ---------------------------------------------------------------- only the crash protocol's own alerts carry it
def _fire(tmp_path, monkeypatch, **kw):
    from ibkr_bridge import agent, ai
    seen = []
    monkeypatch.setattr(ai, "place_orders", lambda b, os, q, s, made=None: seen.append(os[0]) or [])
    x = dict(id="a", symbol="CAT", by="crash", below=100.0,
             then=dict(action="buy", limits=[100.0], keep_qty=5, stop=90.0, crash_buyback=True))
    x.update(kw)
    agent._fire_plan(NS(keep_qty=False, store=NS(list=lambda **k: [])), tmp_path, x, 99.0, 100.0)
    return seen[0]


def test_a_claude_alert_cannot_carry_the_crash_plans_keys(tmp_path, monkeypatch):
    o = _fire(tmp_path, monkeypatch)
    assert o["meta_extra"]["crash_buyback"] and o["qty"] == 5
    for by in ("claude", None):
        o = _fire(tmp_path, monkeypatch, by=by)
        assert not (o["meta_extra"] or {}).get("crash_buyback") and not o["qty"]
    o = _fire(tmp_path, monkeypatch, by="claude", then=dict(action="sell", qty=3, limit=98.0, scale=True))
    assert not (o["meta_extra"] or {}).get("rule")


@pytest.mark.parametrize("ch, ok", [({"symbol": "AAPL"}, False), ({"keep_qty": 10}, False), ({"qty": 10}, False),
                                    ({"crash_buyback": False}, False), ({}, False), ({"action": "sell"}, False),
                                    ({"limits": [99.0]}, True), ({"stop": 92.0}, True)])
def test_a_crash_alert_keeps_its_stock_and_size(tmp_path, ch, ok):
    from ibkr_bridge import agent, alertbook
    alertbook.add(tmp_path, dict(id="a", symbol="CAT", by="crash", below=100.0, status="active",
                                 then=dict(action="buy", limits=[100.0], keep_qty=5, stop=90.0, crash_buyback=True)))
    c = agent.Ctx(NS(state_path=tmp_path), question="")
    assert ("result" in agent.t_edit_alert(c, {"id": "a", "then": ch})) is ok


def test_background_claude_and_its_reviews_leave_it_to_the_owner(tmp_path, monkeypatch):
    from ibkr_bridge import agent, ai
    b, _ = setup(tmp_path)
    _cut(tmp_path)
    p = b.propose(dict(BUY), now=NOW)
    for job, gone in (("agentic", False), ("desk", False), ("ask", True)):
        c = agent.Ctx(NS(state_path=tmp_path), bridge=NS(store=NS(get=lambda i: p, set_status=lambda *a: None)), question="")
        c.job = job
        assert ("result" in agent.t_withdraw_order(c, {"id": p["id"], "why": "x"})) is gone
    ai.act_on_review(b, [p], "skip", {}, "weak", NOW)
    assert b.store.get(p["id"])["status"] == "proposed"
    assert "still waits for your tap" in ai.review_title("skip", "AAPL", [p])
    other = {**p, "intent": _meta(crash_buyback=False)}
    assert ai.review_title("skip", "AAPL", [other]) == "Claude: skipped AAPL"


def test_it_does_not_use_up_the_days_over_limit_slots():
    row = lambda it: {"created_at": NOW.isoformat(), "intent": {**it, "meta": {**it["meta"], "over_limit": ["x"]}}}
    st = NS(list=lambda limit=0: [row(BUY), row(_meta(crash_buyback=False))])
    assert overlimit.today_symbols(st, NOW) == {"AAPL"}
    assert overlimit.today_symbols(NS(list=lambda limit=0: [row(BUY)]), NOW) == set()


def your_call(p, text):
    """A rule is a warning on the buy: the order reaches the owner and only the owner's tap sends it."""
    m = p["intent"].get("meta") or {}
    assert p["status"] == "proposed", p.get("message")
    assert m.get("tap_only") and any(text in w for w in m.get("warnings") or []), m.get("warnings")
    return m
