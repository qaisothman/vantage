"""Claude's review verdicts are acted on, the 'claude' rule needs a fresh ok, and which events reach the dispatcher."""
import json
from datetime import datetime
from types import SimpleNamespace as NS

import pytest

from ibkr_bridge import agentic, ai, scoring, standing
from ibkr_bridge.config import StandingConfig
from ibkr_bridge.store import ET


class Store:
    def __init__(self, ps=()):
        self.ps = list(ps)

    def list(self, statuses=None, limit=100):
        return [p for p in self.ps if not statuses or p["status"] in statuses]

    def get(self, pid):
        return next((p for p in self.ps if p["id"] == pid), None)

    def events_for(self, pid, kind=None):
        return []


class Bridge:
    def __init__(self, tmp, ps=()):
        self.cfg = NS(state_path=tmp)
        self.store = Store(ps)
        self.rejected, self.proposed = [], []

    def reject(self, pid, why, now=None):
        self.rejected.append((pid, why))
        self.store.get(pid)["status"] = "rejected"

    def propose(self, it, now=None):
        p = {"id": f"n{len(self.proposed)}", "status": "proposed", "intent": it}
        self.proposed.append(p)
        self.store.ps.append(p)
        return p


def buy(pid, sym, qty, lim, stop):
    return {"id": pid, "status": "proposed", "intent": dict(type="stock_buy", symbol=sym, qty=qty, limit=lim, stop=stop,
                                                            account="live", meta={"strategy": "swingdesk"})}


def test_fix_reprices_and_resizes(tmp_path):
    b = Bridge(tmp_path, [buy("a", "KO", 11, 100.0, 90.0)])
    now = datetime.now(ET)
    msg = ai.act_on_review(b, b.store.list(), "fix", {"limit": 98.0, "qty_factor": 0.5, "tif": "GTC"}, "chasing", now)
    assert "re-proposed" in msg and b.rejected[0][0] == "a"
    it = b.proposed[0]["intent"]
    assert it["limit"] == 98.0 and it["qty"] == 5 and it["tif"] == "GTC" and it["meta"]["claude_fix"]
    rv = json.loads((tmp_path / "ai" / "reviews.json").read_text())
    assert rv["n0"]["verdict"] == "ok" and rv["n0"]["fixed"]


def test_claude_standing_rule_needs_fresh_ok(tmp_path):
    c = NS(standing=StandingConfig(claude=True), state_path=tmp_path)
    p = {**buy("x", "JPM", 5, 100.0, 90.0), "created_at": "2026-10-27T13:00:00+00:00"}
    p["intent"]["meta"] = {"strategy": "claude", "claude_decided": True}
    now = datetime.now(ET)
    assert standing.check(c, Store(), p, now) == ("claude", "waiting for Claude's review")
    (tmp_path / "ai").mkdir(exist_ok=True)
    (tmp_path / "ai" / "reviews.json").write_text(json.dumps({"x": {"verdict": "ok", "at": now.isoformat()}}))
    assert standing.check(c, Store(), p, now) == ("claude", None)
    (tmp_path / "ai" / "reviews.json").write_text(json.dumps({"x": {"verdict": "ok", "at": "2020-01-01T10:00"}}))
    assert "earlier day" in standing.check(c, Store(), p, now)[1]          # yesterday's ok is stale
    off = NS(standing=StandingConfig(), state_path=tmp_path)
    assert standing.rule_for(off, Store(), p) is None


def test_what_may_go_out_without_the_owners_tap(tmp_path):
    t = lambda kind, sym="KO", **m: standing.risk_tier(dict(type=kind, symbol=sym, right="P", meta=m))
    assert t("stock_stop", strategy="protect") == "auto" and t("stock_sell") == "auto"
    assert t("option_buy", strategy="hedge", hedge=True) == "auto"
    assert t("stock_buy", strategy="claude", claude_decided=True) == "auto"
    for s in ("swingdesk", "ask", "never_heard_of_it"):
        assert t("stock_buy", strategy=s) == "approve", s
    assert t("option_buy", strategy="claude", claude_decided=True) == "approve"
    assert t("stock_buy", "SOXL", claude_decided=True) == "approve"                                # leveraged
    for flag in ("over_limit", "tap_only", "needs_tap", "reentry"):
        assert t("stock_buy", claude_decided=True, **{flag: True}) == "approve", flag


def test_claudes_ok_is_not_enough_for_a_buy_the_owner_decides(tmp_path):
    c = NS(standing=StandingConfig(claude=True), state_path=tmp_path)
    (tmp_path / "ai").mkdir()
    today = datetime.now(ET).isoformat(timespec="minutes")
    (tmp_path / "ai" / "reviews.json").write_text(json.dumps({"y": {"verdict": "ok", "at": today}}))
    assert standing.rule_for(c, Store(), buy("y", "JPM", 5, 100.0, 90.0)) is None


def test_the_order_card_says_what_an_order_is_for_and_scores_a_buy(tmp_path):
    it = dict(type="stock_buy", symbol="JPM", qty=2, limit=100.0, stop=95.0, account="live", purpose="sleeve",
              meta={"strategy": "swingdesk", "target": 110.0, "regime": "GO", "grade": "A"})
    m = scoring.attach(it, tmp_path)["meta"]
    assert m["kind"] == "Swing" and m["tier"] == "approve"
    assert m["score"]["value"] == scoring.START + 3 * scoring.POINTS and m["score"]["grade"] == "A"
    assert any("market status GO" in r for r in m["score"]["reasons"])
    stop = scoring.attach(dict(type="stock_stop", symbol="CAT", meta={"strategy": "protect"}), tmp_path)["meta"]
    assert stop["kind"] == "Protect" and "score" not in stop


def test_reprice_from_the_app():
    from ibkr_bridge.remote import with_changes
    order = dict(type="stock_buy", symbol="JPM", qty=10, limit=100.0, stop=90.0, account="live")
    it = with_changes(order, limit=98.0)
    assert it["limit"] == 98.0 and "100.00 -> 98.00" in it["rationale"]
    with pytest.raises(ValueError):
        with_changes(order, limit=89.0)                                 # under the stop


@pytest.mark.parametrize("title, kind, reaches", [
    ("Crash protocol: SPY -3.0%", "guard", True), ("Stop gapped: AAPL", "guard", True),
    ("System check: gateway down", "system", True), ("News: CAT guidance cut", "market", True),
    ("Market status: SELLOFF (was GO)", "market", True), ("Weekly report", "report", False),
    ("Order filled", "orders", False)])
def test_which_events_reach_the_dispatcher(title, kind, reaches):
    assert agentic.should_route(title, "", kind, "real", None) is reaches
