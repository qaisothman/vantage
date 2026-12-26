"""Resting exits for bought options: legs, attachment, IBKR fills -> scorecard, manual closes."""
from datetime import datetime
from zoneinfo import ZoneInfo

from ibkr_bridge import optprotect as op
from ibkr_bridge.broker import FakeBroker, describe
from ibkr_bridge.config import Config
from ibkr_bridge.exits import ExitRules, plan_exits
from ibkr_bridge.models import AccountState, Position
from ibkr_bridge.service import Bridge
from ibkr_bridge.store import Store

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 10, 20, 11, 0, tzinfo=ET)
CALL = dict(type="option_buy", symbol="LIN", qty=5, expiry="20261218", strike=100, right="C", limit=2.0,
            thesis_stop=90.0, rationale="t", meta=dict(strategy="ask"))


def test_legs_split_and_sum():
    for q in range(1, 12):
        lg = op.legs(q, 4.0, "LIN", {"thesis": 90, "when": "below"})
        assert sum(x["n"] for x in lg) == q
        assert sum(1 for x in lg if x["runner"]) == (0 if q == 1 else 1)
    five = op.legs(5, 4.0, "LIN", {"thesis": 90, "when": "below"})
    assert [(x["n"], x["take"]) for x in five] == [(2, 8.0), (3, None)]      # half at twice the cost, the rest runs
    assert all(x["stop"] == 2.0 and x["thesis"] == 90 for x in five)        # every leg: half the cost, the stock's level
    assert op.legs(1, 4.0, "LIN", {})[0]["take"] == 8.0
    assert op.legs(1, 3.01, "SPY", {})[0]["take"] == 6.02                    # penny ticks on SPY
    assert op.legs(1, 3.01, "LIN", {})[0]["take"] == 6.05                   # nickel ticks elsewhere


def bridge(tmp_path, positions=()):
    cfg = Config(state_dir=str(tmp_path))
    paper = FakeBroker(AccountState("DU1", 100_000, 100_000, 100_000, list(positions)))
    return Bridge(cfg, Store(tmp_path / "t.db"), lambda ro: paper, None), paper


def test_propose_attaches_protection_but_not_to_hedges(tmp_path):
    b, _ = bridge(tmp_path)
    p = b.propose(CALL, now=NOW)
    assert p["intent"]["protect"] == {"thesis": 90.0, "when": "below"}
    lines = describe(p["intent"])
    assert any("RUNNER" in l for l in lines) and any("LIN trades below 90" in l for l in lines)
    put = {**CALL, "right": "P", "thesis_stop": 110.0}
    assert b.propose(put, now=NOW)["intent"]["protect"]["when"] == "above"
    hedge = {**CALL, "symbol": "SPY", "meta": {"hedge": True}}
    assert "protect" not in b.propose(hedge, now=NOW)["intent"]


def test_bracket_fills_are_booked_and_blended(tmp_path):
    b, paper = bridge(tmp_path)
    p = b.propose(CALL, now=NOW)
    b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")
    assert not [o for o in paper.orders[p["id"]] if o.get("kind")]   # nothing attached to the buy itself
    assert b.protect_pending()
    paper.fill(p["id"], 2.0)
    paper.state.positions = [Position("LIN", "OPT", 5, 2.0, 2.0, "20261218", 100.0, "C")]
    b.refresh(now=NOW)                                               # fill seen -> standalone exits placed
    kids = [o for o in paper.orders[p["id"]] if o.get("kind")]
    assert len(kids) == 5 and sum(o["qty"] for o in kids if o["kind"] == "stop") == 5
    assert b.store.events_for(p["id"], "protected") and not b.protect_pending()
    paper.fill_exit(p["id"], "take", leg=0, price=4.0)               # 2 at +100%
    paper.fill_exit(p["id"], "stop", leg=1, price=1.0)               # the runner at its backstop
    b.refresh(now=NOW)
    ev = b.store.events_for(p["id"], "exit_fill")
    assert sum(e["detail"]["qty"] for e in ev) == 5 and b.store.events_for(p["id"], "exits_done")
    from ibkr_bridge.scorecard import build_trades, grade
    t = [x for x in build_trades(b.store) if x["id"] == p["id"]][0]
    g = grade([t], lambda s, d: 120.0, lambda *a: None, lambda s: None, NOW.date())[0]
    avg = (2 * 4.0 + 3 * 1.0) / 5
    assert g["status"] == "closed" and abs(g["exit"]["px"] - avg) < 1e-9
    assert g["pnl"] == round((avg - 2.0) * 500, 2)


def test_manual_close_cancels_resting_exits_first(tmp_path):
    b, paper = bridge(tmp_path)
    p = b.propose(CALL, now=NOW)
    b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")
    paper.fill(p["id"], 2.0)
    paper.state.positions = [Position("LIN", "OPT", 5, 2.0, 1.5, "20261218", 100.0, "C")]
    b.refresh(now=NOW)
    assert [o for o in paper.open_orders() if o["sec_type"] == "OPT"]
    c = b.propose(dict(type="option_close", symbol="LIN", qty=5, expiry="20261218", strike=100, right="C",
                       limit=1.5, rationale="by hand"), now=NOW)
    b.approve(c["id"], lambda *_: True, now=NOW, by="Owner")
    assert not [o for o in paper.open_orders() if o["sec_type"] == "OPT"]


def test_exits_leave_protected_options_to_ibkr_until_21_dte():
    pos = Position("LIN", "OPT", 5, 4.0, 9.0, "20261218", 100.0, "C")     # +125%: closed when unprotected
    state = AccountState("DU1", 50_000, 50_000, 50_000, [pos])
    resting = [dict(sec_type="OPT", action="SELL", symbol="LIN", expiry="20261218", strike=100.0, right="C",
                    type="STP", qty=1)]
    acts, notes = plan_exits(state, resting, [], lambda *a: 9.0, NOW.date(), ExitRules())
    assert not acts and any("resting at IBKR" in n for n in notes)
    acts, _ = plan_exits(state, [], [], lambda *a: 9.0, NOW.date(), ExitRules())
    assert acts and acts[0]["type"] == "option_close"                       # unprotected: closed in full


def test_backfill_protects_held_options_once(tmp_path):
    b, paper = bridge(tmp_path)
    old = {k: v for k, v in CALL.items() if k != "thesis_stop"}
    pid = b.store.add(old, [], NOW)["id"]
    b.store.set_status(pid, "filled", now=NOW)
    b.store.log(pid, "fill", {"price": 4.0, "qty": 5}, NOW)
    paper.state.positions = [Position("LIN", "OPT", 3, 4.0, 4.5, "20261218", 100.0, "C")]   # 2 already sold
    assert b.protect_held(dry=True) == ["LIN 20261218 100C: would protect 3x from 4.00"]
    out = b.protect_held()
    assert "3x protected" in out[0]
    assert sum(o["qty"] for o in paper.orders[pid] if o.get("kind") == "stop") == 3
    assert b.protect_held() == []                                    # now has protect -> skipped
