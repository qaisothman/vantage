"""An answer that was cut off, refused or stopped early decides nothing."""
import importlib
import json

import pytest

from ibkr_bridge import agent, ai, autojudge, decide
from ibkr_bridge.config import Config

EARLY = ["max_tokens", "refusal", "schema_enforcement_failed", "model_context_window_exceeded", None]


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(ai, "quotes", lambda symbols: {})
    importlib.reload(autojudge)                          # the real check, not the stub of conftest.py
    return Config(state_dir=str(tmp_path))


def says(text, stop="end_turn"):
    return lambda body, key: {"content": [{"type": "text", "text": text}], "stop_reason": stop,
                              "usage": {"input_tokens": 1000, "output_tokens": 100}}


def sale(rule=None):
    return {"id": "p1", "intent": dict(type="stock_sell", symbol="MSFT", qty=5, limit=100, account="live", rationale="x",
                                       meta=dict(rule=rule) if rule else {})}


@pytest.mark.parametrize("stop", EARLY)
def test_an_ok_that_was_cut_off_does_not_send_an_order(cfg, stop):
    half = '{"verdict": "ok", "why": "The price is right, but the quantity is'
    ok, why, by, _ = autojudge.judge(cfg, None, sale(), post=says(half, stop), log=lambda m: None)
    assert not ok and by == "none" and "waits for your tap" in why


def test_an_emergency_sale_does_not_wait_for_an_answer_that_was_refused(cfg):
    ok, _, by, _ = autojudge.judge(cfg, None, sale("crash"), post=says("", "refusal"), log=lambda m: None)
    assert ok and by == "rules (Claude unavailable)"


@pytest.mark.parametrize("stop", EARLY)
def test_the_one_decider_gives_no_verdict_and_the_call_is_still_paid(cfg, stop):
    with pytest.raises(ai.Unfinished):
        decide.one(cfg, "review", "MSFT", "facts", post=says('{"verdict": "take", "why": "', stop))
    assert ai.usage(cfg.state_path)["calls"] == 1


def test_a_list_that_only_informs_keeps_the_items_before_the_cut(cfg):
    items = '[{"i": 0, "material": true}, {"i": 1, "mate'
    r = ai.call(cfg, "triage", "claude-haiku-5-5", "s", "u", post=says(items, "max_tokens"), part_ok=True)
    assert r["text"] == items
    with pytest.raises(ai.Unfinished):
        ai.call(cfg, "triage", "claude-haiku-5-5", "s", "u", post=says(items, "refusal"), part_ok=True)


def test_the_chat_says_what_was_done_before_the_answer_was_cut_off(cfg):
    answers = [{"content": [{"type": "tool_use", "id": "t1", "name": "remember_rule", "input": {"text": "no oil stocks"}}],
                "stop_reason": "tool_use", "usage": {}},
               says("I saved the rule and", "max_tokens")(None, None)]
    with pytest.raises(ai.Unfinished) as e:
        agent.run(cfg, "never buy oil stocks", post=lambda body, key: answers.pop(0), log=lambda m: None)
    assert "ran out of room" in str(e.value) and "WAITS FOR YOUR OK" in str(e.value)


def test_a_tool_of_a_cut_off_answer_does_not_run(cfg):
    call = {"type": "tool_use", "id": "t1", "name": "remember_rule", "input": {"text": "buy"}}
    with pytest.raises(ai.Unfinished):
        agent.run(cfg, "x", post=lambda body, key: {"content": [call], "stop_reason": "max_tokens", "usage": {}},
                  log=lambda m: None)
    assert not json.loads((cfg.state_path / "rules.json").read_text() if (cfg.state_path / "rules.json").exists() else "[]")


def test_a_run_that_used_all_its_steps_gives_no_answer(cfg):
    look = {"content": [{"type": "text", "text": "I would buy"},
                        {"type": "tool_use", "id": "t1", "name": "get_orders", "input": {}}],
            "stop_reason": "tool_use", "usage": {}}
    with pytest.raises(ai.Unfinished, match="all its steps"):
        agent.run(cfg, "x", post=lambda body, key: look, log=lambda m: None)
