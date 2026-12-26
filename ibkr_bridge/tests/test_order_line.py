"""The line on an order says whether it needs the owner's tap."""
from types import SimpleNamespace as NS


def test_order_line_says_whether_a_tap_is_needed(monkeypatch):
    from ibkr_bridge import ai
    b = NS(cfg=NS(), store=NS())
    over = {"id": "x", "status": "proposed", "intent": {"meta": {
        "over_limit": ["owner: VTI belongs to the long-term funds"]}}}
    assert ai._goes(b, over).startswith("waits for your tap") and "long-term funds" in ai._goes(b, over)
    monkeypatch.setattr("ibkr_bridge.standing.check", lambda cfg, store, p, now: ("exits", None))
    monkeypatch.setattr("ibkr_bridge.standing.is_buyback", lambda it: False)
    sell = {"id": "y", "status": "proposed", "intent": {"type": "stock_sell", "meta": {}}}
    assert ai._goes(b, sell).startswith("goes out on its own (standing 'exits'")
    monkeypatch.setattr("ibkr_bridge.standing.check", lambda cfg, store, p, now: (None, None))
    assert ai._goes(b, sell) == "waiting for your tap in Orders"
    monkeypatch.setattr("ibkr_bridge.standing.check", lambda cfg, store, p, now: ("claude", "no review yet"))
    assert ai._goes(b, sell) == "waits for your tap in Orders (no review yet)"
