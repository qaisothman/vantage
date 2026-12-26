"""Every real-money alert goes through Claude: queue -> agent acts -> push says what it did."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

from ibkr_bridge import agentic
from ibkr_bridge.config import AIConfig


def test_routing_rules():
    assert agentic.should_route("HD above 100", "x", "market", None, None)
    assert agentic.should_route("Guard: DUK down 10%", "x", "guard", "real", True)
    assert not agentic.should_route("x", "y", "market", "paper", None)                  # the paper account
    assert not agentic.should_route("x", "y", "market", None, False)                    # already silent
    assert not agentic.should_route("HD above 100 — order ready", "y", "market", None, None)
    assert not agentic.should_route("Real: 2 orders to approve", "y", "orders", "real", None)
    assert not agentic.should_route("Claude: fixed JPM", "y", "review", "real", None)


def test_remote_alert_queues_and_goes_silent(tmp_path, monkeypatch):
    from ibkr_bridge.remote import Remote
    r = Remote("https://x", "k", "s")
    r.state_path = tmp_path
    sent = []
    monkeypatch.setattr(r, "_rpc", lambda fn, body: sent.append(body))
    r.alert("SPY broke 600", "level break", "SPY", "normal", "market")
    assert sent[0]["p_silent"] is True                                   # raw event: inbox only
    q = json.loads((tmp_path / "agentic" / "queue.json").read_text())
    assert q[0]["title"] == "SPY broke 600"
    r.alert("x", "y", "SPY", "normal", "market", push=True, route=False, must=True)  # Claude's own push rings
    assert "p_silent" in sent[1] and sent[1]["p_silent"] is False


def test_ready_waits_a_minute_unless_urgent(tmp_path):
    agentic.enqueue(tmp_path, dict(title="a", body="b", kind="market", priority="normal"))
    now = datetime.now(timezone.utc)
    assert not agentic.ready(tmp_path, now)
    assert agentic.ready(tmp_path, now + timedelta(seconds=61))
    agentic.enqueue(tmp_path, dict(title="g", body="b", kind="guard", priority="high"))
    assert agentic.ready(tmp_path, now)


class Store:
    def __init__(self):
        self.ps = []

    def list(self, statuses=None, limit=100):
        return [p for p in self.ps if not statuses or p["status"] in statuses]


def test_dispatch_pushes_claudes_decision(tmp_path, monkeypatch):
    for t in ("HD above 100", "SPY broke 600"):
        agentic.enqueue(tmp_path, dict(title=t, body="...", ticker="HD", kind="market", priority="normal"))
    store = Store()
    bridge = NS(cfg=NS(state_path=tmp_path, ai=AIConfig()), store=store)

    def fake_run(cfg, q, **kw):
        assert "1. [market] HD above 100" in q and kw["job"] == "agentic" and "ACTING ON ALERTS" in kw["system_extra"]
        store.ps.append({"id": "p1", "status": "proposed", "created_at": datetime.now(timezone.utc).isoformat(),
                         "intent": {"account": "live", "symbol": "HD", "type": "stock_buy",
                                    "meta": {"claude_decided": True}}})          # the dispatcher's own order
        store.ps.append({"id": "p2", "status": "proposed", "created_at": datetime.now(timezone.utc).isoformat(),
                         "intent": {"account": "live", "symbol": "KO", "type": "stock_buy",
                                    "meta": {"asked": True}}})    # made by ANOTHER process while the dispatcher ran
        return dict(answer=json.dumps({"events": [
            {"i": [1], "title": "HD above 100 -> buy prepared", "body": "Prepared 10 @ 99", "priority": "high",
             "push": True},
            {"i": [2], "title": "SPY level", "body": "nothing to do", "push": False}]}),
            actions=["BUY 10 HD @ 99.00 — waiting for your tap in Orders"], usd=0.12, steps=4, tools=[])
    monkeypatch.setattr("ibkr_bridge.agent.run", fake_run)
    pushes, saved = [], []
    rem = NS(alert=lambda *a, **k: pushes.append((a, k)), review_save=lambda *a: saved.append(a),
             sync=lambda rows: {}, publish=lambda *a: None)
    monkeypatch.setattr("ibkr_bridge.remote.push", lambda b, r, now=None: None)
    d = agentic.dispatch(bridge, rem, log=lambda *a: None)
    assert d["handled"] == 2 and len(pushes) == 1
    a, k = pushes[0]
    assert a[0] == "HD above 100 -> buy prepared" and a[4] == "orders" and k["route"] is False and "Done: BUY 10" in a[1]
    rv = json.loads((tmp_path / "ai" / "reviews.json").read_text())
    assert rv["p1"]["verdict"] == "ok" and saved                          # the 'claude' rule may place it
    assert "p2" not in rv            # an order it did not make is never stamped "Claude: ok"
    assert json.loads((tmp_path / "agentic" / "queue.json").read_text()) == []


def test_spend_never_stops_claude(tmp_path, monkeypatch):
    """Nothing is skipped for cost: a $500 day still goes to Claude."""
    agentic.enqueue(tmp_path, dict(title="x", body="y", kind="market", priority="normal"))
    from ibkr_bridge.store import ET
    (tmp_path / "agentic" / "log.json").write_text(json.dumps([dict(at=datetime.now(ET).isoformat(), usd=500.0)]))
    called = []
    monkeypatch.setattr("ibkr_bridge.agent.run", lambda cfg, q, **kw: called.append(q) or dict(
        answer=json.dumps({"events": [{"i": [1], "title": "x", "body": "nothing to do", "push": False}]}),
        actions=[], usd=0.01, steps=1, tools=[]))
    pushes = []
    bridge = NS(cfg=NS(state_path=tmp_path, ai=AIConfig()), store=Store())
    rem = NS(alert=lambda *a, **k: pushes.append((a, k)), review_save=lambda *a: None, publish=lambda *a: None)
    d = agentic.dispatch(bridge, rem, log=lambda *a: None)
    assert called and not d.get("plain")


def test_parse_events_salvages_broken_json():
    bad = ('{"events":[{"i":[1],"title":"SPY put -> no action","body":"Nothing needed."</parameter>"priority":"normal",'
           '"push":true},{"i":[2],"title":"GOOGL -> bids","body":"10 @ 100.00 and 10 @ 95.00",'
           '"priority":"high","push":true}]}')
    ev = agentic.parse_events(bad)
    assert [e["title"] for e in ev] == ["SPY put -> no action", "GOOGL -> bids"] and ev[1]["i"] == [2]
    good = agentic.parse_events('{"events":[{"i":[1],"title":"a","body":"b","push":false}]}')
    assert good[0]["push"] is False
