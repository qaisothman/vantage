"""Alerts that prepare an order when they fire (agent.set_alert `then`)."""
import json
from types import SimpleNamespace as NS

from ibkr_bridge import agent


def test_alert_plan_prepares_order_and_respects_invalidation(tmp_path, monkeypatch):
    import ibkr_bridge.ai as ai_
    calls = []

    def place(bridge, orders, q, state, made=None):
        made.append({"id": "p1"})
        calls.append(orders[0])
        return [f"PREPARED BUY {orders[0]['symbol']}"]
    monkeypatch.setattr(ai_, "place_orders", place)
    c = agent.Ctx(NS(state_path=tmp_path), bridge=object(), question="set the HON alerts")
    r = agent.t_set_alert(c, {"symbol": "HON", "below": 101, "then": {
        "action": "buy", "limits": [100, 95, 92], "stop": 88, "invalid_below": 90, "conviction": "low"}})
    assert "then prepare BUY 100/95/92" in r["result"]
    agent.t_set_alert(c, {"symbol": "AAA", "below": 100, "then": {"action": "buy", "limits": [99], "invalid_below": 95}})
    pushes = []
    rm = NS(alert=lambda *a, **k: pushes.append(a[0]))
    quote = lambda syms: {"HON": {"last": 98.0}, "AAA": {"last": 94.0}}
    n = agent.check_alerts(tmp_path, rm, quote=quote, bridge=object())
    assert n == 2
    assert calls[0]["limits"] == [98.2, 95, 92] and calls[0]["stop"] == 88          # a bid above the market is capped
    assert len(calls) == 1                                                           # AAA under its invalidation
    assert any("order ready" in t for t in pushes) and any("no order" in t for t in pushes)
    al = json.loads((tmp_path / "alerts.json").read_text())
    assert al[0]["status"] == "fired" and al[0]["planLines"]


def test_plan_validation(tmp_path):
    c = agent.Ctx(NS(state_path=tmp_path), question="")
    assert "error" in agent.t_set_alert(c, {"symbol": "X", "below": 1, "then": {"action": "buy"}})
