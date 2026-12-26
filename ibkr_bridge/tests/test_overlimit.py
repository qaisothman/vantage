"""A good idea over a SOFT limit waits for the owner's tap (never the autopilot); hard ceilings stay."""
from types import SimpleNamespace as NS

import pytest

from ibkr_bridge import accounts as live_accounts, overlimit, risk
from ibkr_bridge.models import AccountState
from ibkr_bridge.tests.test_accounts import NOW, PLAN, setup


def test_soft_vs_hard():
    soft, hard = overlimit.split([
        "already 3 new system positions this week (max 3)",
        "NEM would be $12,000 = 24% of net liq (max 20%)",
        "risk to stop $750 > 1% of net liq ($500)",
        "too much of one bet: XOM moves with CVX",
        "needs $9,000 but only $2,000 cash is free (no margin)",
        "live trading is paused: the account fell 30% from its high (resume it in the app)",
    ])
    assert len(soft) == 4 and len(hard) == 2


def test_hard_caps():
    st = AccountState("U1", 50_000, 50_000, 50_000, [])
    live = NS()
    ok = dict(type="stock_buy", symbol="NEM", qty=100, limit=100.0, stop=95.0)
    assert overlimit.hard_caps(ok, st) == []
    assert "hard 2%" in overlimit.hard_caps({**ok, "stop": 85.0}, st)[0]           # $1,500 at risk, over $1,000
    assert "hard 25%" in overlimit.hard_caps({**ok, "qty": 130}, st)[-1]           # 26% of the account


def test_apply_marks_good_ideas_only(tmp_path):
    from ibkr_bridge.store import Store
    st = AccountState("U1", 50_000, 50_000, 50_000, [])
    store = Store(tmp_path / "s.db")
    it = {**PLAN, "qty": 120, "meta": {**PLAN["meta"], "score": {"value": 70}}}
    out, v = overlimit.apply(it, ["NEM would be $12,000 = 24% of net liq (max 20%)"], st, store, NOW)
    assert v == [] and out["meta"]["over_limit"] and out["meta"]["tier"] == "approve"
    weak = {**it, "meta": {**it["meta"], "score": {"value": 40}}}
    _, v = overlimit.apply(weak, ["NEM would be $12,000 = 24% of net liq (max 20%)"], st, store, NOW)
    assert any("score is 40" in x for x in v)
    _, v = overlimit.apply(it, ["NEM would be $12,000 = 24% of net liq (max 20%)",
                                "needs $12,000 but only $10 cash is free"], st, store, NOW)
    assert any("cash is free" in x for x in v)                                          # hard -> still rejected


def test_only_the_owners_tap_sends_it(tmp_path):
    b, real = setup(tmp_path)
    p = b.propose({**PLAN, "qty": 120}, now=NOW)                # 24% of the account, 1.2% risk: over two soft caps
    assert p["status"] == "proposed", p["violations"] if "violations" in p else p
    assert p["intent"]["meta"]["over_limit"]
    from ibkr_bridge import standing
    assert standing.risk_tier(p["intent"]) == "approve"
    with pytest.raises(ValueError, match="only the owner"):
        b.approve(p["id"], lambda *_: True, now=NOW, by="standing approval (claude)")
    r = b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")
    assert r["status"] == "submitted"
    assert b.store.events_for(p["id"], "override")


def test_a_weak_idea_reaches_the_owner_too(tmp_path):
    """No score gate hides a weak idea: it reaches the owner, who decides the risk."""
    b, _ = setup(tmp_path)
    p = b.propose({**PLAN, "qty": 120}, now=NOW)
    your_call(p, "")
    with pytest.raises(ValueError, match="only the owner"):
        b.approve(p["id"], lambda *_: True, now=NOW, by="standing approval (claude)")


def your_call(p, text):
    """A rule is a warning on the buy: the order reaches the owner and only the owner's tap sends it."""
    m = p["intent"].get("meta") or {}
    assert p["status"] == "proposed", p.get("message")
    assert m.get("tap_only") and any(text in w for w in list(m.get("warnings") or []) + list(m.get("over_limit") or [])), m
    return m


def test_only_the_owners_module_writes_the_owner_marker():
    """overlimit matches refusals by their text: "owner: " in any other refusal would turn a hard limit soft."""
    import inspect
    for mod in (risk, live_accounts):
        assert "owner: " not in inspect.getsource(mod), mod.__name__
