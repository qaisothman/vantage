"""Every prompt takes "who sends an order" from one text, and that text says what the code does."""
from dataclasses import replace

import pytest

from ibkr_bridge import agent, agentic, ai, autojudge, crashmind, decide, desk, rounds, ruleset, standing, sysctl, yourcall
from ibkr_bridge.config import Config, StandingConfig

ALL_ON = StandingConfig(exits=True, ladders=True, claude=True)


def cfg(tmp_path, **kw):
    return replace(Config(), state_dir=str(tmp_path), standing=StandingConfig(**kw))


def said(tmp_path, c):
    return "\n".join(ruleset.who_decides(tmp_path, c))


def test_with_every_standing_rule_off_nothing_goes_out_alone(tmp_path):
    c = cfg(tmp_path)
    assert not ruleset.alone(tmp_path, c, ruleset.HEDGE) and not ruleset.alone(tmp_path, c, ruleset.SALE)
    t = said(tmp_path, c)
    assert "holds wait for the tap too now" in t and "wait for their tap (the standing rule for exits is off)" in t


def test_the_rule_for_exits_lets_out_hedges_and_sales(tmp_path):
    c = cfg(tmp_path, exits=True)
    assert ruleset.alone(tmp_path, c, ruleset.HEDGE) and ruleset.alone(tmp_path, c, ruleset.SALE)
    t = said(tmp_path, c)
    assert "Put hedges on what the owner holds go out by themselves" in t and "go out under the standing rule for exits" in t


def test_a_switched_off_hedge_is_not_promised(tmp_path):
    c = replace(cfg(tmp_path), standing=ALL_ON)
    sysctl.set_switch(tmp_path, "hedge", False, by="Owner (app)")
    assert "holds wait for the tap too now" in said(tmp_path, c)


@pytest.mark.parametrize("intent", [
    {"type": "stock_buy", "symbol": "AAPL", "meta": {"strategy": "swingdesk"}},
    {"type": "stock_buy", "symbol": "AAPL", "meta": {"strategy": "claude", "claude_decided": True}},
    {"type": "stock_buy", "symbol": "AAPL", "meta": {"strategy": "reentry", "crash_buyback": True, "claude_decided": True}},
    {"type": "option_buy", "symbol": "AAPL", "right": "C", "meta": {}},
    {"type": "debit_spread_open", "symbol": "AAPL", "meta": {}},
    {"type": "put_spread_open", "symbol": "SPY", "meta": {"strategy": "put_spread"}},
    {"type": "csp_open", "symbol": "KO", "meta": {"strategy": "csp"}},
])
def test_every_other_new_position_needs_the_tap_even_with_all_rules_on(tmp_path, intent):
    c = replace(cfg(tmp_path), standing=ALL_ON)
    assert not ruleset.alone(tmp_path, c, intent)
    it = {**intent, "account": "live"}
    if yourcall.is_buy(it):                                    # the same answer from the code that marks and sends it
        assert standing.risk_tier(yourcall.tap_only(it)) == "approve"


PROMPTS = {"chat": agent.SYSTEM, "alerts": agentic.DISPATCH, "review": ai.REVIEW_SYSTEM,
           "desk": desk.DESK, "order check": autojudge.SYSTEM, "crash": crashmind.SYSTEM, "round": rounds.ROUND,
           "decider": decide.system("review")}


@pytest.mark.parametrize("name", PROMPTS)
def test_no_prompt_promises_an_order_by_itself(name):
    p = " ".join(PROMPTS[name].split())
    for old in ("go out automatically", "without asking the owner", "YOU ARE THE DECIDER", "places a long-term",
                "placed by the autopilot", "goes out on Claude's ok", "Withdraw only buys"):
        assert old not in p, old
    assert "SURVIVE FIRST" in p                                # what makes ai.call add the rules to it


def test_the_rule_reaches_the_request(tmp_path):
    sent = {}

    def post(body, key):
        sent.update(body)
        return {"model": body["model"], "stop_reason": "end_turn", "usage": {},
                "content": [{"type": "text", "text": '{"verdict": "ok", "why": "x"}'}]}
    ai.call(cfg(tmp_path), "review", "claude-opus-5-6", ai.REVIEW_SYSTEM, "one order", post=post)
    assert sent["system"][0]["text"].count("WHO DECIDES (the code enforces this") == 1
