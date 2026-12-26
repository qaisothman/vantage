"""Agent: tool-use loop executes the system's tools, prepares orders for a tap, alerts fire once."""
import json
from types import SimpleNamespace

from ibkr_bridge import agent
from ibkr_bridge.config import AIConfig


def cfg(tmp_path):
    return SimpleNamespace(ai=AIConfig(), state_path=tmp_path)


class Store:
    def __init__(self):
        self.ps = []

    def list(self, statuses=None, limit=100):
        return [p for p in self.ps if not statuses or p["status"] in statuses]

    def get(self, pid):
        return next((p for p in self.ps if p["id"] == pid), None)

    def set_status(self, pid, status, msg=""):
        self.get(pid)["status"] = status


class Bridge:
    def __init__(self):
        self.store = Store()

    def propose(self, it, now=None):
        p = {"id": f"p{len(self.store.ps) + 1}", "status": "proposed", "intent": it, "created_at": "2026-10-23T10:00"}
        self.store.ps.append(p)
        return p


def scripted(steps):
    """Fake API: returns the scripted responses in order and records requests."""
    def post(body, key):
        post.bodies.append(json.loads(json.dumps(body, default=str)))
        return steps[len(post.bodies) - 1]
    post.bodies = []
    return post


def tool_use(i, name, inp):
    return {"type": "tool_use", "id": f"t{i}", "name": name, "input": inp}


def test_loop_runs_tools_and_prepares_orders(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr("ibkr_bridge.ai.quotes", lambda syms: {s: {"last": 100.0, "prevClose": 105.0} for s in syms})
    post = scripted([
        {"content": [tool_use(1, "get_portfolio", {}), tool_use(2, "get_quote", {"symbols": ["JPM"]})],
         "stop_reason": "tool_use", "usage": {"input_tokens": 3000, "output_tokens": 100}},
        {"content": [tool_use(3, "propose_order", {"action": "buy", "symbol": "JPM", "qty": 4, "limit": 98.0, "stop": 90,
                                                   "tif": "GTC", "why": "asked for"}),
                     tool_use(4, "set_alert", {"symbol": "JPM", "above": 105.0, "note": "look again"})],
         "stop_reason": "tool_use", "usage": {"input_tokens": 4000, "output_tokens": 100}},
        {"content": [{"type": "text", "text": "A bid for JPM is ready; it waits for your tap."}],
         "stop_reason": "end_turn", "usage": {"input_tokens": 4500, "output_tokens": 200}},
    ])
    b = Bridge()
    res = agent.run(cfg(tmp_path), "Buy JPM and set an alert", bridge=b, post=post)
    assert res["tools"] == ["get_portfolio", "get_quote", "propose_order", "set_alert"] and res["steps"] == 3
    it = b.store.ps[0]["intent"]
    assert it["type"] == "stock_buy" and it["account"] == "live" and it["meta"]["strategy"] == "ask"
    assert "for your tap" in res["answer"] and "ALERT JPM above 105.0" in res["answer"]
    # tool results went back to Claude
    second = post.bodies[1]["messages"]
    assert second[-1]["role"] == "user" and second[-1]["content"][0]["type"] == "tool_result"
    assert "workingOrders" in second[-1]["content"][0]["content"] and "100.0" in second[-1]["content"][1]["content"]


def test_withdraw_only_waiting_live(tmp_path):
    b = Bridge()
    b.propose({"type": "stock_buy", "symbol": "X", "account": "live"})
    c = agent.Ctx(cfg(tmp_path), b)
    assert "WITHDRAWN" in agent.execute(c, "withdraw_order", {"id": "p1"})["result"]
    assert "error" in agent.execute(c, "withdraw_order", {"id": "p1"})


def test_alerts_fire_once(tmp_path):
    c = agent.Ctx(cfg(tmp_path))
    agent.execute(c, "set_alert", {"symbol": "KO", "below": 100})
    pushes = []
    rem = SimpleNamespace(alert=lambda *a, **k: pushes.append(a))
    assert agent.check_alerts(tmp_path, rem, quote=lambda s: {"KO": {"last": 110}}) == 0
    assert agent.check_alerts(tmp_path, rem, quote=lambda s: {"KO": {"last": 99}}) == 1
    assert agent.check_alerts(tmp_path, rem, quote=lambda s: {"KO": {"last": 95}}) == 0 and len(pushes) == 1


def test_bad_tool_input_is_an_error_not_a_crash(tmp_path):
    c = agent.Ctx(cfg(tmp_path))
    assert "error" in agent.execute(c, "get_chart", {"symbol": "not a ticker!"})
    assert "error" in agent.execute(c, "nope", {})


def test_attached_picture_goes_to_claude(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    img = tmp_path / "chart.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
    post = scripted([{"content": [{"type": "text", "text": "That chart shows a range up to 110."}],
                      "stop_reason": "end_turn", "usage": {"input_tokens": 100, "output_tokens": 20}}])
    res = agent.run(cfg(tmp_path), "What do you see?", post=post, image=img)
    first = post.bodies[0]["messages"][0]["content"]
    assert first[0]["type"] == "image" and first[0]["source"]["media_type"] == "image/jpeg"
    assert "attached a picture" in first[1]["text"] and "range up to 110" in res["answer"]


def _ctx(tmp_path, store=None):
    cfg = SimpleNamespace(state_path=str(tmp_path))
    return agent.Ctx(cfg, SimpleNamespace(store=store) if store else None, None, "q")


def test_alert_list_edit_remove(tmp_path):
    (tmp_path / "alerts.json").write_text(json.dumps([dict(symbol="PLD", below=100, status="active", note="old")]))
    c = _ctx(tmp_path)
    al = agent.execute(c, "list_alerts", {})
    aid = al[0]["id"]
    assert aid and al[0]["below"] == 100
    assert "below 95" in agent.execute(c, "edit_alert", {"id": aid, "below": 95})["result"]
    assert agent.execute(c, "set_alert", {"symbol": "CAT", "below": 100})["result"].startswith("ALERT CAT")
    assert "PLD" in agent.execute(c, "remove_alert", {"symbol": "PLD", "all": True})["result"]
    left = [x for x in json.loads((tmp_path / "alerts.json").read_text()) if x["status"] == "active"]
    assert [x["symbol"] for x in left] == ["CAT"] and all(x.get("id") for x in left)


def test_get_activity_explains_a_sale(tmp_path):
    from datetime import datetime, timezone
    from ibkr_bridge.store import Store
    st = Store(tmp_path / "b.db")
    now = datetime.now(timezone.utc)
    p = st.add(dict(type="stock_sell", symbol="LIN", qty=1, limit=100.0, account="live",
                    rationale="CRASH PROTOCOL (trigger: QQQ -5.0%): sell all LIN",
                    meta={"rule": "crash", "level": "crash", "trigger": "QQQ -5.0%"}), [], now)
    st.set_status(p["id"], "approved", "confirmed by standing approval (exits) · checked by Claude: ok", now=now)
    st.set_status(p["id"], "filled", "filled 1 @ 100.50", now=now)
    (tmp_path / "ai").mkdir()
    (tmp_path / "ai" / "autojudge.json").write_text(json.dumps({p["id"] + ":x": dict(ok=True, why="emergency exit")}))
    out = agent.execute(_ctx(tmp_path, st), "get_activity", {"symbol": "LIN"})
    r = out["orders"][0]
    assert r["rule"] == "crash" and r["trigger"] == "QQQ -5.0%" and r["status"] == "filled"
    assert "standing approval" in r["approvedBy"] and r["claudeCheck"]["why"] == "emergency exit"
