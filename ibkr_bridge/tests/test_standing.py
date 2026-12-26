"""Standing approvals: which real orders a rule that the owner switched on may send, and its caps."""
from datetime import datetime, timezone
from types import SimpleNamespace as NS

from ibkr_bridge import standing
from ibkr_bridge.config import StandingConfig

NOW = datetime(2026, 10, 26, 15, 0, tzinfo=timezone.utc)


class Store:
    def __init__(self, ps=(), approved=()):
        self.ps, self.approved = list(ps), set(approved)

    def list(self, statuses=None, limit=100):
        return [p for p in self.ps if not statuses or p["status"] in statuses]

    def events_for(self, pid, kind=None):
        return [{"detail": f"confirmed by {'Owner' if pid in self.approved else 'standing approval (x)'}"}]


def cfg(tmp_path, **kw):
    return NS(standing=StandingConfig(**kw), state_path=tmp_path)


def prop(pid, **it):
    return {"id": pid, "status": "proposed", "created_at": "2026-10-26T13:00:00+00:00",   # 2 h old: review wait over
            "intent": {"account": "live", **it}}


def test_off_by_default(tmp_path):
    p = prop("a", type="option_close", symbol="CAT", qty=1, meta={"rule": "take"})
    assert standing.check(cfg(tmp_path), Store(), p, NOW) == (None, None)


def test_exits_but_not_guard_or_rolls(tmp_path):
    c = cfg(tmp_path, exits=True)
    assert standing.check(c, Store(), prop("a", type="option_close", meta={"rule": "take"}), NOW)[0] == "exits"
    assert standing.check(c, Store(), prop("b", type="stock_sell", meta={"rule": "guard"}), NOW)[0] is None
    assert standing.check(c, Store(), prop("c", type="option_roll"), NOW)[0] is None


def sure(tmp_path, *ids, market="GO"):
    import json
    (tmp_path / "ai").mkdir(exist_ok=True)
    (tmp_path / "ai" / "reviews.json").write_text(json.dumps({i: {"verdict": "ok", "at": "2026-10-26T10:00"} for i in ids}))
    (tmp_path / "pulse").mkdir(exist_ok=True)
    (tmp_path / "pulse" / "regime.json").write_text(json.dumps({"state": market}))


def test_day_cap(tmp_path):
    c = cfg(tmp_path, claude=True, day_usd=5000)  # explicit cap for the test
    p = prop("w", type="stock_buy", symbol="CAT", qty=100, limit=90.0, meta={"strategy": "claude", "claude_decided": True})
    sure(tmp_path, "w", "w2")
    rule, why = standing.check(c, Store(), p, NOW)
    assert rule == "claude" and "budget" in why            # $9,000 > $5,000 a day
    c.standing.day_usd = 10000
    assert standing.check(c, Store(), p, NOW) == ("claude", None)
    standing.record(c, p, "claude", NOW)
    assert "budget" in standing.check(c, Store(), {**p, "id": "w2"}, NOW)[1]


def test_ladder_needs_one_rung_from_owner(tmp_path):
    c = cfg(tmp_path, ladders=True)
    r1 = {"id": "r1", "status": "submitted", "intent": {"type": "stock_buy", "meta": {"ladder": "ask-NEM-2026-10-26"}}}
    r2 = prop("r2", type="stock_buy", symbol="NEM", qty=5, limit=100, meta={"ladder": "ask-NEM-2026-10-26"})
    assert standing.check(c, Store([r1]), r2, NOW)[0] is None
    assert standing.check(c, Store([r1], approved={"r1"}), r2, NOW)[0] == "ladders"


def test_autopilot_actions_push(tmp_path):
    from ibkr_bridge.config import Config, LiveConfig
    from ibkr_bridge.service import Bridge
    from ibkr_bridge.store import Store
    cfg = Config(state_dir=str(tmp_path))
    cfg.live = LiveConfig(enabled=True, account="U1", sleeve_enabled=True)
    b = Bridge(cfg, Store(tmp_path / "t.db"), None, None)
    got = []
    b.notify = lambda t, body, sym: got.append((t, body, sym))
    it = dict(type="stock_buy", symbol="KO", qty=10, limit=100.0, stop=90.0, account="live", purpose="sleeve",
              rationale="a close above the 20-day high", meta={"strategy": "claude", "claude_decided": True})
    p = b.store.add(it, [])
    b._notify_auto(p, "placed")
    assert not got                                         # not approved by the autopilot -> no push
    b.store.log(p["id"], "approved", "confirmed by standing approval (claude)")
    b._notify_auto(p, "placed")
    b._notify_auto(p, "filled", price=99.50)
    assert got[0][0] == "Autopilot placed: KO" and "standing approval (claude)" in got[0][1]
    assert "BUY 10 KO" in got[0][1] and got[1][0] == "Autopilot filled: KO @ 99.50"
    q = b.store.add({**it, "symbol": "MSFT"}, [])
    b.store.log(q["id"], "approved", "confirmed by Owner")
    b._notify_auto(q, "filled", price=1.0)
    assert len(got) == 2                                   # the owner's own taps don't ring as autopilot


def test_claude_gate_on_new_money(tmp_path):
    import json
    c = cfg(tmp_path, claude=True)
    p = prop("g", type="stock_buy", symbol="CAT", qty=1, limit=90.0, meta={"strategy": "claude", "claude_decided": True})
    young = {**p, "created_at": "2026-10-26T14:50:00+00:00"}
    assert standing.check(c, Store(), young, NOW) == ("claude", "waiting for Claude's review")
    assert standing.check(c, Store(), p, NOW) == ("claude", "waiting for Claude's review")   # no review = never auto
    sure(tmp_path, "g")
    assert standing.check(c, Store(), young, NOW) == ("claude", None)
    (tmp_path / "ai" / "reviews.json").write_text(json.dumps({"g": {"verdict": "skip"}}))
    assert "skip" in standing.check(c, Store(), p, NOW)[1]
    c2 = cfg(tmp_path, exits=True)                       # closes never wait for Claude
    assert standing.check(c2, Store(), prop("g", type="option_close", meta={"rule": "take"}), NOW) == ("exits", None)


def test_app_resize_smaller_or_bigger():
    import pytest
    from ibkr_bridge.remote import with_changes
    order = dict(type="stock_buy", symbol="HON", qty=10, limit=100.0, stop=90.0, account="live")
    for none in (None, 10):
        assert with_changes(order, none) == order
    for not_possible in (31, 0):
        with pytest.raises(ValueError):
            with_changes(order, not_possible)
    it = with_changes(order, 5)
    assert it["qty"] == 5 and "10 -> 5" in it["rationale"]
    assert with_changes(order, 30)["qty"] == 30                          # up to 3x — risk re-check decides


def test_stops_are_stop_limits():
    from ibkr_bridge.broker import describe, stop_limit_price
    assert stop_limit_price(100.0) == 99.0                                   # at least 1%
    assert stop_limit_price(100.0, {"meta": {"stop": {"atr": 3.0}}}) == 98.5  # half an ATR when wider
    assert stop_limit_price(100.0, {"meta": {"stop": {"atr": 20.0}}}) == 98.0 # capped at 2% (IBKR refuses more)
    lines = describe(dict(type="stock_buy", symbol="HON", qty=5, limit=100.0, stop=90.0))
    assert "STP 90.00 LMT" in lines[1] and "regular hours" in lines[1]


def test_claudes_ok_today_decides(tmp_path):
    import json
    c = cfg(tmp_path, claude=True)
    good = {"value": 60, "grade": "C", "reasons": ["− market SELLOFF"]}
    p = prop("s", type="stock_buy", symbol="MSFT", qty=2, limit=500, purpose="sleeve",
             meta={"strategy": "claude", "claude_decided": True, "score": good})
    sure(tmp_path, "s", market="SELLOFF")
    assert standing.check(c, Store(), p, NOW) == ("claude", None)     # no rules veto on Claude's ok
    (tmp_path / "ai" / "reviews.json").write_text(json.dumps({"s": {"verdict": "ok", "at": "2026-10-25T10:00"}}))
    assert "earlier day" in standing.check(c, Store(), p, NOW)[1]
    (tmp_path / "ai" / "reviews.json").write_text(json.dumps({"s": {"verdict": "fix", "at": NOW.isoformat()}}))
    assert "fix" in standing.check(c, Store(), p, NOW)[1]
