"""The trace (trace.py): saved step by step, and tied to the order that came out of it."""
import json
import sqlite3
import types
from datetime import datetime, timedelta, timezone

import pytest

from ibkr_bridge import agent, ai, jobhealth, trace
from ibkr_bridge.store import Store

MODEL = "claude-opus-5-6"
INTENT = {"type": "stock_buy", "symbol": "CAT", "qty": 3, "limit": 100.0, "stop": 94.0, "account": "live", "meta": {}}


def cfg(tmp_path):
    from ibkr_bridge.config import Config
    from dataclasses import replace
    return replace(Config(), state_dir=str(tmp_path))


def reply(*blocks, stop="end_turn", **usage):
    return dict(id="msg_1", model=MODEL, stop_reason=stop, content=list(blocks),
                usage=dict(dict(input_tokens=100, output_tokens=20), **usage))


def text(t):
    return dict(type="text", text=t)


def use(name, **args):
    return dict(type="tool_use", id=f"toolu_{name}", name=name, input=args)


def script(*answers):
    left = list(answers)
    return lambda body, key: left.pop(0)


def the_only_trace(tmp_path):
    (r,) = trace.recent(tmp_path)
    return trace.spans(tmp_path, r["trace_id"])


@pytest.fixture
def order_tool(monkeypatch, tmp_path):
    """propose_order writes one order; get_quote works; get_chart fails."""
    store = Store(tmp_path / "ibkr.db")
    monkeypatch.setitem(agent.HANDLERS, "propose_order", lambda c, a: {"id": store.add(INTENT, [])["id"]})
    monkeypatch.setitem(agent.HANDLERS, "get_quote", lambda c, a: {"last": 100.0})
    monkeypatch.setitem(agent.HANDLERS, "get_chart", lambda c, a: {"error": "no bars"})
    yield store
    store.db.close()


def test_a_run_is_a_tree_of_calls_and_tools(tmp_path, order_tool):
    agent.run(cfg(tmp_path), "buy it?", log=lambda *_: None, post=script(
        reply(use("get_quote", symbol="CAT"), use("get_chart", symbol="CAT"), stop="tool_use"),
        reply(use("propose_order", action="buy"), stop="tool_use", cache_read_input_tokens=900),
        reply(text("It waits for your tap."))))
    rows = the_only_trace(tmp_path)
    assert [s["name"] for s in rows] == ["invoke_agent ask", f"chat {MODEL}", "execute_tool get_quote",
                                         "execute_tool get_chart",
                                         f"chat {MODEL}", "execute_tool propose_order", f"chat {MODEL}"]
    root = rows[0]
    assert root["parent_span_id"] is None and all(s["parent_span_id"] == root["span_id"] for s in rows[1:])
    assert all(s["ended_at"] for s in rows)
    assert [s["status"] for s in rows] == ["Ok", "Ok", "Ok", "Error", "Ok", "Ok", "Ok"]
    chat = rows[4]["attributes"]
    assert chat["gen_ai.usage.input_tokens"] == 1000 and chat["gen_ai.usage.cache_read.input_tokens"] == 900
    assert chat["gen_ai.response.finish_reasons"] == ["tool_use"] and chat["gen_ai.response.model"] == MODEL
    assert chat["vantage.cost_usd"] > 0
    # a later call holds only what is new, and the tool's answer stays in the tool's span
    assert "buy it?" in rows[1]["attributes"]["gen_ai.input.messages"] and "buy it?" not in chat["gen_ai.input.messages"]
    assert '"last":100.0' in rows[2]["attributes"]["gen_ai.tool.call.result"]


def test_the_order_leads_back_to_the_call_that_made_it(tmp_path, order_tool):
    agent.run(cfg(tmp_path), "buy it?", log=lambda *_: None, post=script(
        reply(use("propose_order", action="buy"), stop="tool_use"), reply(text("done"))))
    (p,) = order_tool.list()
    (link,) = trace.links(tmp_path, pid=p["id"])
    tool = next(s for s in the_only_trace(tmp_path) if s["name"] == "execute_tool propose_order")
    assert (link["role"], link["span_id"], link["trace_id"]) == ("made", tool["span_id"], tool["trace_id"])
    order_tool.set_status(p["id"], "submitted", "order ids [41]", order_refs=[41])
    shown = "\n".join(trace.show_order(order_tool, tmp_path, p["id"]))
    for part in ("MADE in trace", f"chat {MODEL}", "execute_tool propose_order", f"made order {p['id']}", "submitted",
                 f"IBKR order 41, reference {p['id']}"):
        assert part in shown


def test_what_happened_before_a_failure_is_saved(tmp_path, order_tool):
    """The API fails after the order was made: the order still leads back to its run."""
    def post(body, key, n=[0]):
        n[0] += 1
        if n[0] == 1:
            return reply(use("propose_order", action="buy"), stop="tool_use")
        raise RuntimeError("Anthropic API 529 overloaded")
    with pytest.raises(RuntimeError):
        agent.run(cfg(tmp_path), "buy it?", log=lambda *_: None, post=post)
    rows = the_only_trace(tmp_path)
    assert [s["status"] for s in rows] == ["Error", "Ok", "Ok", "Error"] and "529" in rows[-1]["attributes"]["vantage.error"]
    assert trace.links(tmp_path, pid=order_tool.list()[0]["id"])


def test_a_step_is_on_disk_before_the_next_one_starts(tmp_path, order_tool, monkeypatch):
    seen = []

    def tool(c, a):
        db = sqlite3.connect(tmp_path / "ibkr.db")                    # what another process, or a restart, would find
        seen.extend(db.execute("SELECT name, ended_at IS NOT NULL FROM spans ORDER BY rowid").fetchall())
        db.close()
        return {}
    monkeypatch.setitem(agent.HANDLERS, "get_quote", tool)
    agent.run(cfg(tmp_path), "x", log=lambda *_: None, post=script(
        reply(use("get_quote"), stop="tool_use"), reply(text("ok"))))
    assert seen == [("invoke_agent ask", 0), (f"chat {MODEL}", 1), ("execute_tool get_quote", 0)]


def test_a_job_that_answers_first_and_orders_after(tmp_path):
    """The round, the swing desk: Claude answers, then the code makes the order."""
    store = Store(tmp_path / "ibkr.db")
    with trace.run(tmp_path, "job round"):
        ai.call(cfg(tmp_path), "round", MODEL, "s", "u", post=script(reply(text("{}"))))
        p = store.add(INTENT, [])
    (link,) = trace.links(tmp_path, pid=p["id"])
    assert next(s for s in the_only_trace(tmp_path) if s["span_id"] == link["span_id"])["name"] == f"chat {MODEL}"


def test_an_alert_carries_the_run_that_set_it(tmp_path):
    from ibkr_bridge import alertbook
    store = Store(tmp_path / "ibkr.db")
    with trace.run(tmp_path, "job agentic"):
        ai.call(cfg(tmp_path), "agentic", MODEL, "s", "u", post=script(reply(text("{}"))))
        alertbook.add(tmp_path, dict(id="a1", symbol="CAT", then={"action": "buy"}), dict(id="a2", symbol="CAT"))
    with_plan, without = alertbook.load(tmp_path)
    assert with_plan["trace"] and "trace" not in without
    with trace.follow(with_plan["trace"]):                                # days later, in another process
        p = store.add(INTENT, [])
    assert [x["role"] for x in trace.links(tmp_path, pid=p["id"])] == ["planned"]


def test_a_check_is_tied_to_the_version_it_saw(tmp_path, monkeypatch):
    import importlib
    from ibkr_bridge import autojudge
    from ibkr_bridge.orderversion import order_version
    importlib.reload(autojudge)                                           # the shared setup replaces judge()
    monkeypatch.setattr(autojudge, "context", lambda *a: {})
    store = Store(tmp_path / "ibkr.db")
    p = store.add(dict(INTENT, type="stock_sell"), [])
    assert autojudge.judge(cfg(tmp_path), store, p, post=script(reply(text('{"verdict":"ok","why":"fine"}'))),
                           log=lambda *_: None)[0]
    (link,) = trace.links(tmp_path, pid=p["id"])
    assert link["role"] == "checked" and link["order_version"] == order_version(p["intent"])


def test_an_order_without_claude_says_so(tmp_path):
    store = Store(tmp_path / "ibkr.db")
    p = store.add(INTENT, [])
    assert "no Claude call made or judged this order" in "\n".join(trace.show_order(store, tmp_path, p["id"]))
    with trace.run(tmp_path, "job sync"):
        pass
    assert trace.recent(tmp_path) == []                                   # nothing happened in it


def test_old_traces_go_and_the_traces_of_orders_stay(tmp_path):
    store = Store(tmp_path / "ibkr.db")
    for makes_order in (True, False):
        with trace.run(tmp_path, f"job {makes_order}"):
            ai.call(cfg(tmp_path), "x", MODEL, f"system {makes_order}", "u", post=script(reply(text("{}"))))
            if makes_order:
                store.add(INTENT, [])
    with store.db:
        trace.prune(store.db, datetime.now(timezone.utc) + timedelta(days=trace.KEEP_DAYS + 1))
    assert [r["name"] for r in trace.recent(tmp_path)] == ["job True"]
    kept = [t for (t,) in store.db.execute("SELECT text FROM span_texts")]
    assert "system True" in kept and "system False" not in kept


def test_a_trace_that_cannot_be_saved_stops_nothing_and_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(trace, "RAISE", False)

    def broken(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(trace, "sqlite3", types.SimpleNamespace(connect=broken, Error=sqlite3.Error))
    r = ai.call(cfg(tmp_path), "x", MODEL, "s", "u", post=script(reply(text("answer"))))
    assert r["text"] == "answer"
    assert "locked" in json.loads((tmp_path / "ai" / "trace_error.json").read_text())["why"]
    assert "gap" in jobhealth.trace_check(tmp_path, datetime.now(timezone.utc))
    assert jobhealth.trace_check(tmp_path, datetime.now(timezone.utc) + timedelta(days=2)) is None


def test_a_picture_is_not_copied_into_the_trace(tmp_path):
    msgs = [{"role": "user", "content": [{"type": "image", "source": {"data": "A" * 999}}, text("look")]}]
    trace.chat(tmp_path, script(reply(text("ok"))), dict(model=MODEL, messages=msgs), None)
    s = json.dumps(the_only_trace(tmp_path)[0]["attributes"])
    assert "AAAA" not in s and "look" in s


def test_a_simulated_day_from_the_plan_to_the_fill(tmp_path):
    from ibkr_bridge.sim import run
    with run.Day(tmp_path) as day:
        run.play(day, run.Terminal(day, "stop", lambda lines: True), run.Story(day, lambda *a: None))
        (p,) = day.store.list()
        shown = "\n".join(trace.show_order(day.store, day.state, p["id"]))
    steps = ["PLANNED in trace", "swing desk", "chat claude-", f"planned order {p['id']}", "sending", "confirmed by Owner",
             "submitted", "fill  {", "IBKR order"]
    assert [shown.index(x) for x in steps] == sorted(shown.index(x) for x in steps)
