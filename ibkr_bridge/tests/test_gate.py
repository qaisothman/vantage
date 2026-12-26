"""Orchestration: Haiku gatekeeper in front of the dispatcher, tool subsets per job, 1-hour prompt cache."""
import json
from datetime import datetime
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

from ibkr_bridge import agent, agentic, ai, gate
from ibkr_bridge.config import AIConfig

ET = ZoneInfo("America/New_York")


def ev(title, kind="market", priority="normal", body="..."):
    return dict(title=title, body=body, kind=kind, priority=priority)


def test_bypass_never_gates_protection():
    assert gate.bypass(ev("Tripwire: CAT below 340"))
    assert gate.bypass(ev("Guard: HD down 9.7%", kind="guard"))
    assert gate.bypass(ev("System check: no stop on CAT", kind="system"))
    assert gate.bypass(ev("Stopped out of KO", kind="reentry"))
    assert gate.bypass(ev("News: Caterpillar cuts its outlook", priority="high"))
    assert gate.bypass(ev("Futures shock -2.4%"))
    assert not gate.bypass(ev("News: Apple falls after a report on its sales"))
    assert not gate.bypass(ev("Check-in (tempo ACTIVE)"))


def _verdicts(*decide):
    return json.dumps({"events": [{"i": i, "decide": d, "why": "x"} for i, d in enumerate(decide, 1)]})


def fake_post(text):
    return lambda body, key: {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                              "usage": {"input_tokens": 1200, "output_tokens": 60}}


def test_screen_reads_haiku_and_fails_open(tmp_path, monkeypatch):
    monkeypatch.setattr(ai, "api_key", lambda cfg: "k")
    cfg = NS(state_path=tmp_path, ai=AIConfig())
    v, usd = gate.screen(cfg, [ev("a"), ev("b")], post=fake_post(_verdicts(False, True)))
    assert [x["decide"] for x in v] == [False, True] and usd > 0 and not gate.all_skip(v)
    v, _ = gate.screen(cfg, [ev("a")], post=fake_post("not json"))
    assert v is None                                            # fail open: Sonnet runs


def test_mode_shadow_then_on_unless_a_miss(tmp_path):
    cfg = NS(ai=AIConfig(gate_live_from="2026-11-11"))
    assert gate.mode(cfg, tmp_path, datetime(2026, 11, 10, 10, tzinfo=ET)) == "shadow"
    assert gate.mode(cfg, tmp_path, datetime(2026, 11, 11, 10, tzinfo=ET)) == "on"
    gate.record(tmp_path, dict(mode="shadow", events=["x"], skip=True, sonnetUsd=0.2, made=["p1"], realActions=[]))
    assert gate.report(tmp_path)["misses"] == 1
    assert gate.mode(cfg, tmp_path, datetime(2026, 11, 11, 10, tzinfo=ET)) == "shadow"   # a miss keeps it watching
    assert gate.mode(NS(ai=AIConfig(gate_mode="off")), tmp_path) == "off"


class Store:
    def __init__(self):
        self.ps = []

    def list(self, statuses=None, limit=100):
        return [p for p in self.ps if not statuses or p["status"] in statuses]


def _bridge(tmp_path, **kw):
    return NS(cfg=NS(state_path=tmp_path, ai=AIConfig(**kw)), store=Store())


def test_on_mode_skips_sonnet_when_nothing_to_decide(tmp_path, monkeypatch):
    agentic.enqueue(tmp_path, ev("KO hit 72"))
    monkeypatch.setattr(agentic, "quiet_now", lambda cfg, now=None: None)
    monkeypatch.setattr(gate, "screen", lambda cfg, batch, post=None: ([dict(i=1, decide=False, why="repeat")], 0.001))
    called = []
    monkeypatch.setattr("ibkr_bridge.agent.run", lambda *a, **k: called.append(1))
    d = agentic.dispatch(_bridge(tmp_path, gate_mode="on"), NS(alert=lambda *a, **k: None), log=lambda *a: None)
    assert d.get("gated") and not called
    assert json.loads((tmp_path / "agentic" / "gate.json").read_text())[-1]["skip"] is True


def test_shadow_mode_still_runs_sonnet_and_logs(tmp_path, monkeypatch):
    agentic.enqueue(tmp_path, ev("KO hit 72"))
    monkeypatch.setattr(agentic, "quiet_now", lambda cfg, now=None: None)
    monkeypatch.setattr(gate, "screen", lambda cfg, batch, post=None: ([dict(i=1, decide=False, why="repeat")], 0.001))
    monkeypatch.setattr("ibkr_bridge.agent.run", lambda cfg, q, **kw: dict(
        answer=json.dumps({"events": [{"i": [1], "title": "x", "body": "held", "push": False}]}),
        actions=["TRIPWIRE [a] CAT below 340"], usd=0.2, steps=3, tools=[]))
    agentic.dispatch(_bridge(tmp_path, gate_mode="shadow"), NS(alert=lambda *a, **k: None), log=lambda *a: None)
    row = json.loads((tmp_path / "agentic" / "gate.json").read_text())[-1]
    assert row["mode"] == "shadow" and row["skip"] and row["realActions"] == [] and row["sonnetUsd"] == 0.2
    r = gate.report(tmp_path)
    assert r["wouldSkip"] == 1 and r["misses"] == 0 and r["shadowSavedUsd"] == 0.2


def test_bypass_batches_skip_the_haiku_call(tmp_path, monkeypatch):
    agentic.enqueue(tmp_path, ev("Tripwire: CAT below 340", priority="high"))
    monkeypatch.setattr(agentic, "quiet_now", lambda cfg, now=None: None)
    asked = []
    monkeypatch.setattr(gate, "screen", lambda *a, **k: asked.append(1) or (None, 0))
    monkeypatch.setattr("ibkr_bridge.agent.run", lambda cfg, q, **kw: dict(
        answer="{}", actions=[], usd=0.1, steps=1, tools=[]))
    agentic.dispatch(_bridge(tmp_path, gate_mode="on"), NS(alert=lambda *a, **k: None), log=lambda *a: None)
    assert not asked


def test_background_jobs_load_fewer_tools_and_cache_moves():
    full, bg = agent.tools_for("ask"), agent.tools_for("agentic")
    names = {t["name"] for t in bg}
    assert len(bg) < len(full) and "propose_order" in names and "manage_stop" in names and "set_tripwire" in names
    assert "modify_order" not in names
    msgs = [{"role": "user", "content": "q"}]
    agent._cache_tail(msgs)
    assert msgs[0]["content"][-1]["cache_control"]
    msgs += [{"role": "assistant", "content": [{"type": "text", "text": "a"}]},
             {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "r"}]}]
    agent._cache_tail(msgs)
    marked = [b for m in msgs if isinstance(m["content"], list) for b in m["content"] if b.get("cache_control")]
    assert len(marked) == 1 and marked[0]["type"] == "tool_result"


def test_usage_cost_prices_1h_writes():
    base = ai.usage_cost("claude-sonnet-5-6", {"input_tokens": 0, "output_tokens": 0,
                                               "cache_creation_input_tokens": 1_000_000})
    one_h = ai.usage_cost("claude-sonnet-5-6", {"input_tokens": 0, "output_tokens": 0,
                                                "cache_creation_input_tokens": 1_000_000,
                                                "cache_creation": {"ephemeral_1h_input_tokens": 1_000_000}})
    assert abs(base - 2.5) < 1e-9 and abs(one_h - 4.0) < 1e-9


def test_agent_falls_back_when_1h_cache_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(ai, "api_key", lambda cfg: "k")
    monkeypatch.setattr(agent, "_TTL_OK", True)
    seen = []

    def post(body, key):
        ttl = body["system"][0]["cache_control"].get("ttl")
        seen.append(ttl)
        if ttl == "1h":
            raise RuntimeError("Anthropic API 400: cache_control.ttl not supported")
        return {"content": [{"type": "text", "text": "fine"}], "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 5}}
    cfg = NS(state_path=tmp_path, ai=AIConfig())
    out = agent.run(cfg, "hi", post=post, log=lambda *a: None)
    assert out["answer"] == "fine" and seen == ["1h", None] and agent._TTL_OK is False
