"""Claude's desk: strategies send ideas, Claude decides them together."""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest

from ibkr_bridge import desk
from ibkr_bridge.remote import rows_for
from ibkr_bridge.store import Store

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 6, 11, 0, tzinfo=ET)


def buy(sym, strategy="swingdesk", **meta):
    return {"type": "stock_buy", "symbol": sym, "qty": 10, "limit": 100.0, "stop": 90.0, "tif": "DAY",
            "account": "live", "purpose": "sleeve", "rationale": f"{strategy} idea on {sym}",
            "meta": {"strategy": strategy, "score": {"value": 70, "grade": "B", "reasons": ["+ trend"]}, **meta}}


def bridge(tmp_path):
    store = Store(tmp_path / "ibkr.db")

    def reject(pid, msg, now=None):
        store.set_status(pid, "rejected", msg, now=now)
    return NS(cfg=NS(state_path=tmp_path), store=store, reject=reject)


def post(b, it, at):
    return b.store.add(desk.mark(it, at), [], at)


def test_gate_only_strategy_openings():
    assert desk.gate(buy("MSFT"))
    assert not desk.gate(buy("MSFT", asked=True))                       # the owner's ask
    assert not desk.gate(buy("MSFT", claude_decided=True))              # Claude already decided (dispatcher)
    assert not desk.gate(buy("MSFT", needs_tap=True)) and not desk.gate(buy("MSFT", tap_only=True))     # the owner's call
    assert not desk.gate(buy("SPY", hedge=True))
    assert not desk.gate({**buy("VTI"), "purpose": "core"})             # long-term funds
    assert not desk.gate({**buy("MSFT"), "account": "paper"})
    assert not desk.gate({**buy("MSFT"), "type": "stock_sell"})          # exits never wait
    assert not desk.gate(buy("MSFT", rule="crash"))


def test_take_wait_drop_and_the_app_only_sees_taken(tmp_path):
    b = bridge(tmp_path)
    a = post(b, buy("MSFT"), NOW - timedelta(seconds=60))
    w = post(b, buy("AMZN", "claude"), NOW - timedelta(seconds=60))
    d = post(b, buy("KO"), NOW - timedelta(seconds=60))
    assert desk.ready(b.store, tmp_path, NOW)
    assert not desk.ready(b.store, tmp_path, NOW - timedelta(seconds=30))     # still settling
    seen = []

    def decide(q):
        seen.append(q)
        return json.dumps({"decisions": [
            {"id": a["id"], "action": "take", "limit": 98.0, "qty_factor": 0.5, "why": "best of the three"},
            {"id": w["id"], "action": "wait", "until": "14:00", "why": "after the jobs dust settles"},
            {"id": d["id"], "action": "drop", "days": 1, "why": "same bet as what the owner holds"}],
            "summary": "took MSFT"}), 0.10, []
    out = desk.run(b, None, log=lambda *x: None, now=NOW, decide=decide)
    assert "MSFT" in seen[0] and len(out["taken"]) == 1 and len(out["waiting"]) == 1 and len(out["dropped"]) == 1
    na = b.store.get(a["id"])
    assert not desk.is_pending(na) and na["intent"]["limit"] == 98.0 and na["intent"]["qty"] == 5
    assert na["intent"]["meta"]["desk"]["action"] == "take" and "Claude's desk" in na["intent"]["rationale"]
    rv = json.loads((tmp_path / "ai" / "reviews.json").read_text())
    assert rv[a["id"]]["verdict"] == "ok"                                     # the standing 'claude' rule may place it
    assert desk.is_pending(b.store.get(w["id"]))
    assert b.store.get(d["id"])["status"] == "rejected"
    shown = {r["symbol"] for r in rows_for(b.store, now=NOW)}
    assert shown == {"MSFT"}                                                  # waiting + passed ideas stay off Orders
    # the same ideas are posted again an hour later: the wait holds, the drop passes without asking Claude
    later = NOW + timedelta(hours=1)
    post(b, buy("KO"), later - timedelta(seconds=60))
    ask, auto = desk.todo(b.store, tmp_path, later)
    assert not ask and [p["intent"]["symbol"] for p, _ in auto] == ["KO"]
    out2 = desk.run(b, None, log=lambda *x: None, now=later, decide=lambda q: pytest.fail("no Claude call"))
    assert out2["passed"] == ["KO"]
    ask, _ = desk.todo(b.store, tmp_path, NOW.replace(hour=14, minute=1))
    assert [p["intent"]["symbol"] for p in ask] == ["AMZN"]                   # the wait is over


def test_claude_down_releases_ideas_never_hides_them(tmp_path):
    b = bridge(tmp_path)
    a = post(b, buy("MSFT"), NOW - timedelta(seconds=60))

    def boom(q):
        raise RuntimeError("API 529")
    out = desk.run(b, None, log=lambda *x: None, now=NOW, decide=boom)
    p = b.store.get(a["id"])
    assert out["released"] == ["MSFT"] and not desk.is_pending(p) and p["intent"]["meta"]["desk"]["action"] == "released"
    assert {r["symbol"] for r in rows_for(b.store, now=NOW)} == {"MSFT"}      # back on the normal path


def test_undecided_ideas_are_released_after_30_minutes(tmp_path):
    b = bridge(tmp_path)
    a = post(b, buy("MSFT"), NOW - timedelta(minutes=31))
    assert desk.release_stale(b, NOW, log=lambda *x: None) == 1
    assert not desk.is_pending(b.store.get(a["id"]))


def test_standing_rules_wait_for_the_desk(tmp_path):
    from ibkr_bridge import standing
    from ibkr_bridge.config import StandingConfig
    b = bridge(tmp_path)
    a = post(b, buy("MSFT", "claude", claude_decided=True), NOW)
    cfg = NS(state_path=tmp_path, standing=StandingConfig(claude=True, exits=True))
    rule, why = standing.check(cfg, b.store, b.store.get(a["id"]), NOW)
    assert why == "waiting for Claude's desk"
