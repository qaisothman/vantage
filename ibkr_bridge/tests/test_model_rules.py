"""The rules of the Claude 5.6 models, held by a stand-in API that refuses what the real one refuses with a 400."""
import copy
import json

import pytest

from ibkr_bridge import agent, ai
from ibkr_bridge.config import Config

THINKING = {"type": "thinking", "thinking": "", "signature": "sig"}


def _plain(x):
    """A request as the API compares it: cache markers and text as a string or as one block make no difference."""
    if isinstance(x, dict):
        return {k: _plain(v) for k, v in x.items() if k != "cache_control"}
    if isinstance(x, list):
        return [_plain(v) for v in x]
    return x


class Strict:
    def __init__(self, *turns):
        self.turns, self.bodies, self.sent, self.paused = list(turns), [], None, False

    def __call__(self, body, key):
        def refuse(why):
            raise RuntimeError(f"Anthropic API 400: {why}")
        body = copy.deepcopy(body)
        for field in ("temperature", "top_p", "top_k", "tool_choice"):
            if field in body:
                refuse(f"{field} is not supported")
        if body.get("thinking", {}).get("type", "adaptive") != "adaptive":
            refuse("thinking can't be turned off")
        if body["messages"][-1]["role"] == "assistant" and not self.paused:
            refuse("no prefill")
        fixed = _plain({"system": body["system"], "tools": body.get("tools"), "messages": [
            {**m, "content": [{"type": "text", "text": m["content"]}] if isinstance(m["content"], str) else m["content"]}
            for m in body["messages"]]})
        if self.sent:
            old = self.sent
            if (fixed["system"], fixed["tools"]) != (old["system"], old["tools"]) or \
                    fixed["messages"][:len(old["messages"])] != old["messages"]:
                refuse("the conversation before a thinking block was edited")
        last = body["messages"][-1]["content"]
        kinds = {b["type"] for b in last} if isinstance(last, list) else set()
        if "tool_result" in kinds and len(kinds) > 1:
            refuse("only tool_result blocks may answer a tool call")
        self.bodies.append(body)
        content = [THINKING, *self.turns.pop(0)]
        stop = "tool_use" if content[-1]["type"] == "tool_use" else content[-1].pop("stop", "end_turn")
        self.paused = stop == "pause_turn"                  # only a paused turn may be sent back as the last message
        self.sent = {**fixed, "messages": [*fixed["messages"], {"role": "assistant", "content": copy.deepcopy(content)}]}
        return {"model": body["model"], "content": content, "stop_reason": stop,
                "usage": {"input_tokens": 10, "output_tokens": 10}}


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(ai, "quotes", lambda symbols: {})
    return Config(state_dir=str(tmp_path))


def use(name, **args):
    return {"type": "tool_use", "id": f"toolu_{name}_{len(json.dumps(args))}", "name": name, "input": args}


SEARCH = {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "CAT"}}


def test_the_agent_loop_never_edits_what_it_sent(cfg):
    api = Strict([use("get_quote", symbols=["CAT"])], [SEARCH, use("get_portfolio")],
                 [{"type": "text", "text": "", "stop": "pause_turn"}],
                 [use("get_quote", symbols=["SPY"])], [{"type": "text", "text": "Nothing to do."}])
    out = agent.run(cfg, "How is CAT?", post=api, log=lambda *_: None)
    assert out["answer"] == "Nothing to do." and len(api.bodies) == 5


def test_the_stand_in_notices_an_edit(cfg, monkeypatch):
    """The same loop with an earlier tool answer shortened, as code that saves tokens would do it."""
    keep = agent._cache_tail

    def shorten(messages):
        keep(messages)
        if len(messages) > 3:
            messages[2]["content"][0]["content"] = "(shortened)"
    monkeypatch.setattr(agent, "_cache_tail", shorten)
    api = Strict([use("get_quote", symbols=["CAT"])], [use("get_portfolio")], [{"type": "text", "text": "Done."}])
    with pytest.raises(RuntimeError, match="was edited"):
        agent.run(cfg, "How is CAT?", post=api, log=lambda *_: None)


@pytest.mark.parametrize("model, effort", [("claude-opus-5-6", "medium"), ("claude-sonnet-5-6", "medium"),
                                           ("claude-haiku-5-5", "low")])
def test_every_request_says_how_much_to_think_and_has_room_for_it(cfg, model, effort):
    one, two = Strict([{"type": "text", "text": "HARD"}]), Strict([{"type": "text", "text": "ok"}])
    ai.call(cfg, "style_news", model, "s", "u", max_tokens=20, post=one)
    agent.run(cfg, "hi", post=two, log=lambda *_: None, model=model, max_tokens=4000)
    for api, answer in ((one, 20), (two, 4000)):
        body = api.bodies[0]
        assert body["output_config"] == {"effort": effort}
        assert body["max_tokens"] == answer + ai.THINKING_ROOM[effort] and "thinking" not in body


def test_the_owner_can_change_the_effort(cfg):
    cfg.ai.effort = "high"
    assert ai.depth(cfg, "claude-opus-5-6", 1000) == {"max_tokens": 17_000, "output_config": {"effort": "high"}}
    assert ai.depth(cfg, cfg.ai.fast_model, 1000)["output_config"] == {"effort": "low"}
