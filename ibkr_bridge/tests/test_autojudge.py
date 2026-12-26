"""Every automatic real-money order is judged by Claude; 'no' waits for the owner, emergencies survive an API outage."""
import importlib
import json
from types import SimpleNamespace

import pytest

from ibkr_bridge import autojudge


def _real():
    import ibkr_bridge.autojudge as aj
    return importlib.reload(aj)          # undo the conftest stub


def _cfg(tmp_path, enabled=True):
    return SimpleNamespace(state_path=tmp_path, ai=SimpleNamespace(
        enabled=enabled, monthly_usd=100, fast_model="h", review_model="s"))


def _post(verdict):
    def post(body, key):
        return {"content": [{"type": "text", "text": json.dumps({"verdict": verdict, "why": "it lowers the stop"})}],
                "stop_reason": "end_turn", "usage": {"input_tokens": 10, "output_tokens": 10}}
    return post


P = {"id": "p1", "intent": {"type": "stock_stop", "symbol": "MSFT", "qty": 1, "stop": 90.0, "account": "live",
                            "meta": {"strategy": "protect", "rule": "stop_check"}}}


def test_claude_no_blocks_and_is_cached(tmp_path):
    aj = _real()
    ok, why, by, fresh = aj.judge(_cfg(tmp_path), None, P, post=_post("no"), log=lambda m: None)
    assert not ok and "lowers" in why and by == "Claude" and fresh
    ok2, _, _, fresh2 = aj.judge(_cfg(tmp_path), None, P, post=_post("ok"), log=lambda m: None)
    assert not ok2 and not fresh2                       # cached: same order, same answer


def test_unreachable_claude(tmp_path):
    aj = _real()
    ok, why, _, _ = aj.judge(_cfg(tmp_path, enabled=False), None, P, log=lambda m: None)
    assert not ok and "waits for your tap" in why       # normal action: waits
    crash = {"id": "p2", "intent": {"type": "stock_sell", "symbol": "CAT", "qty": 5, "limit": 50, "account": "live",
                                    "meta": {"rule": "crash"}}}
    ok, why, by, _ = aj.judge(_cfg(tmp_path, enabled=False), None, crash, log=lambda m: None)
    assert ok and by.startswith("rules")                 # emergency: protecting capital can't wait on an API


@pytest.mark.parametrize("rule", sorted(autojudge.EMERGENCY_RULES))
def test_the_prompt_explains_every_emergency_rule(rule):
    assert rule in autojudge.SYSTEM


def test_an_ordinary_stop_move_or_sale_is_no_emergency():
    for meta in ({"rule": "stop_check"}, {"rule": "plan_desk"}, {"rule": "guard"}, {}):
        assert not autojudge.is_emergency({"meta": meta}), meta
    assert autojudge.is_emergency({"meta": {"hedge": True}})


def test_a_crash_sale_is_checked_against_the_real_market(tmp_path, monkeypatch):
    monkeypatch.setattr("ibkr_bridge.ai.quotes", lambda syms: {s: {"last": 1.0} for s in syms})
    sale = lambda rule: {"id": "p", "intent": {"type": "stock_sell", "symbol": "CAT", "qty": 5, "meta": {"rule": rule}}}
    assert set(autojudge.context(tmp_path, None, sale("crash"))["marketCheck"]["indexes"]) == {"SPY", "QQQ", "^VIX"}
    assert "marketCheck" not in autojudge.context(tmp_path, None, sale("stop_gap"))
