"""Claude decides: no real-money order is placed unless the owner tapped it or Claude said ok to it."""
import json
from datetime import datetime
from types import SimpleNamespace as NS

import pytest

from ibkr_bridge import autojudge
from ibkr_bridge.store import ET


def _p():
    return {"id": "x1", "intent": {"type": "option_buy", "symbol": "SPY", "qty": 2, "limit": 5.0, "account": "live",
                                   "meta": {"hedge": True}}}


def test_owner_tap_decides_itself(tmp_path):
    assert autojudge.gate(NS(state_path=tmp_path), None, _p(), "Owner") == (True, "Owner")


def test_rule_alone_never_places(tmp_path, monkeypatch):
    monkeypatch.setattr(autojudge, "judge", lambda *a, **k: (False, "the hedge is not needed", "Claude", True))
    ok, why = autojudge.gate(NS(state_path=tmp_path), None, _p(), "standing approval (exits)")
    assert not ok and "not needed" in why


def test_todays_claude_review_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(autojudge, "judge", lambda *a, **k: (_ for _ in ()).throw(AssertionError("not needed")))
    (tmp_path / "ai").mkdir()
    (tmp_path / "ai" / "reviews.json").write_text(json.dumps({"x1": {"verdict": "ok",
                                                                     "at": datetime.now(ET).isoformat()}}))
    assert autojudge.gate(NS(state_path=tmp_path), None, _p(), "standing approval (claude)") == (True, "Claude (review)")


def test_chat_only_tools_refused_outside_the_chat(tmp_path):
    from ibkr_bridge import agent
    c = agent.Ctx(NS(state_path=str(tmp_path)), None, None, "q")
    c.job = "agentic"
    for name in agent.CHAT_ONLY:
        assert "only runs when the owner asks" in agent.execute(c, name, {"ids": ["x"], "owner_words": "do it"})["error"]


def test_chat_queue_modify_cancel_and_no_approval(tmp_path):
    from datetime import timezone
    from ibkr_bridge import chatops
    from ibkr_bridge.store import Store
    st = Store(tmp_path / "b.db")
    p = st.add(dict(type="stock_buy", symbol="HON", qty=2, limit=100.0, stop=90.0, account="live"), [])
    calls = []

    class B:
        cfg = NS(state_path=tmp_path)
        store = st

        def approve(self, *a, **k):
            calls.append("approve")

        def _with_broker(self, ro, fn, live=False, account=None):
            class Br:
                def modify_working(s, ref, limit=None, qty=None):
                    calls.append(("modify", limit, qty)); return 1

                def adjust_stop(s, ref, price=None, qty=None):
                    calls.append(("stop", price)); return 1

                def cancel_ref(s, ref):
                    calls.append(("cancel",)); return 2
            return fn(Br())
    b = B()
    chatops.queue(tmp_path, "approve", p["id"], words="buy it")
    assert "unknown action" in chatops.process(b)[0] and not calls and st.get(p["id"])["status"] == "proposed"
    st.set_status(p["id"], "submitted", "ids [1]")                # the owner tapped it in the app
    chatops.queue(tmp_path, "modify", p["id"], limit=98.0, stop=92)
    chatops.queue(tmp_path, "modify", p["id"], stop=80)          # lower stop: refused
    r = chatops.process(b)
    assert r[0].startswith("Changed HON") and "only move up" in r[1]
    assert st.get(p["id"])["intent"]["limit"] == 98.0 and st.get(p["id"])["intent"]["stop"] == 92
    chatops.queue(tmp_path, "cancel", p["id"], why="changed my mind")
    assert chatops.process(b)[0].startswith("Cancelled") and st.get(p["id"])["status"] == "cancelled"
    assert len(chatops.results(tmp_path, [])) == 0 and chatops._load(tmp_path / "chat_actions_log.json", [])


@pytest.mark.parametrize("kind, limit, more", [
    ("stock_buy", 101, True), ("stock_buy", 99, False), ("option_buy", 101, True), ("stock_cover", 101, True),
    ("stock_sell", 99, True), ("stock_sell", 101, False), ("csp_open", 99, True), ("option_close", 99, True),
    ("option_close", 101, True), ("option_close", 100, False)])
def test_what_is_more_than_the_owner_approved(kind, limit, more):
    from ibkr_bridge.chatops import commits_more
    it = dict(type=kind, qty=2, limit=100.0)
    assert commits_more(it, None, limit) is more
    assert commits_more(it, 3) and not commits_more(it, 1) and not commits_more(it, 2)


def test_the_chat_has_no_tool_that_approves():
    from ibkr_bridge import agent
    assert not [t["name"] for t in agent.TOOLS if "execute" in t["name"] or "approve" in t["name"]]
    assert "Approve in Orders" in agent.SYSTEM


def test_approve_refuses_without_claude(tmp_path, monkeypatch):
    import inspect
    from ibkr_bridge import service
    src = inspect.getsource(service.Bridge._approve)      # approve() = lock + _approve()
    assert "autojudge.gate" in src and "Claude didn't approve this order" in src


def test_performance_tool(tmp_path, monkeypatch):
    import json
    from ibkr_bridge import agent
    c = agent.Ctx(NS(state_path=str(tmp_path)), None, None, "q")
    (tmp_path / "journal").mkdir()
    both = dict(acct="U1", book="real", sec="STK", sym="CAT", qty=1, mult=1, comm=-1)
    fills = {"1": dict(both, id="1", t="2026-10-29T14:00:00+00:00", side="BOT", px=100),
             "2": dict(both, id="2", t="2026-10-30T12:36:00+00:00", side="SLD", px=80)}
    (tmp_path / "journal" / "fills.json").write_text(json.dumps(fills))
    import ibkr_bridge.agent as ag
    monkeypatch.setitem(__import__("sys").modules, "yfinance", None)
    p = ag.execute(c, "get_performance", {"days": 365})
    assert p["closedTrades"] == 1 and p["realized"] < -15 and p["bySymbol"][0]["symbol"] == "CAT"
