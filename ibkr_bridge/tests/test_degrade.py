"""Preflight, the second route, and one test per rung of the degrade ladder (degrade.LADDER):
what still acts, what waits for the owner's tap, what is skipped when Claude cannot be reached.
"""
import importlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest

from ibkr_bridge import ai, degrade
from ibkr_bridge.config import Config

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 10, 8, 0, tzinfo=ET)
LIMIT = "Anthropic API 400: You have reached your specified API usage limits. You will regain access on 2026-12-01"


def cfg_for(tmp_path):
    return Config(state_dir=str(tmp_path))


def down(*a, **k):
    raise RuntimeError(LIMIT)


def answer(text="OK"):
    return lambda body, key=None: {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                                   "usage": {"input_tokens": 20, "output_tokens": 2}}


TESTED = set()


def rung(rid):
    assert rid in {r["id"] for r in degrade.LADDER}
    TESTED.add(rid)


# ---------------------------------------------------------------- which failures mean "the route is down"
def test_route_down_vs_a_bad_request():
    import urllib.error
    assert ai.route_down(RuntimeError(LIMIT))                                   # the API spending limit
    assert ai.route_down(RuntimeError("Anthropic API 529: overloaded"))
    assert ai.route_down(RuntimeError("Anthropic API 500: internal"))
    assert ai.route_down(RuntimeError("Anthropic API 429: rate limited"))
    assert ai.route_down(ai.AIOff("Anthropic API refused the key (401)"))
    assert ai.route_down(urllib.error.URLError("timed out")) and ai.route_down(TimeoutError())
    assert not ai.route_down(RuntimeError("Anthropic API 400: messages: text content blocks must be non-empty"))
    assert not ai.route_down(RuntimeError("Anthropic API 400: cache_control.ttl: unknown field"))   # agent's ttl retry
    assert not ai.route_down(ValueError("bad json"))


def test_route_records_health_and_never_retries_a_bad_request_elsewhere(tmp_path):
    cfg = cfg_for(tmp_path)
    used = []
    send = ai.route(cfg, primary=answer(), second=lambda b: used.append("aws") or answer()(b))
    send({"model": "m"}, "k")
    h = ai.health(tmp_path)
    assert h["ok"] and h["route"] == "anthropic" and h["fails"] == 0 and not used

    def bad(body, key):
        raise RuntimeError("Anthropic API 400: max_tokens: must be positive")
    with pytest.raises(RuntimeError, match="max_tokens"):
        ai.route(cfg, primary=bad, second=lambda b: used.append("aws"))({"model": "m"}, "k")
    assert not used and ai.health(tmp_path)["ok"]                               # not an outage


def test_second_route_takes_over_when_the_first_is_down(tmp_path):
    cfg = cfg_for(tmp_path)
    bodies = []
    send = ai.route(cfg, primary=down, second=lambda b: bodies.append(b) or answer("via aws")(b))
    r = send({"model": "claude-sonnet-5-6", "max_tokens": 5, "messages": []}, "k")
    assert r["content"][0]["text"] == "via aws" and bodies[0]["model"] == "claude-sonnet-5-6"   # same body, bare id
    h = ai.health(tmp_path)
    assert h["ok"] and h["route"] == "aws" and "usage limits" in h["primaryError"]
    # both down: the caller gets the FIRST error (the one the rest of the code knows how to read)

    def aws_down(b):
        raise RuntimeError("Anthropic API 503 (AWS route): unavailable")
    with pytest.raises(RuntimeError, match="usage limits"):
        ai.route(cfg, primary=down, second=aws_down)({"model": "m"}, "k")
    h = ai.health(tmp_path)
    assert not h["ok"] and h["fails"] == 1 and "second route" in h["lastError"] and h["downSince"]


def test_fallback_is_off_until_it_is_set_up(tmp_path, monkeypatch):
    cfg = cfg_for(tmp_path)
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("ANTHROPIC_AWS_WORKSPACE_ID", raising=False)
    assert cfg.ai.fallback == "off" and "off" in ai.fallback_ready(cfg)
    with pytest.raises(RuntimeError, match="usage limits"):
        ai.route(cfg, primary=down)({"model": "m"}, "k")                        # no second route: fails as before
    assert ai.health(tmp_path)["fails"] == 1
    cfg.ai.fallback = "aws"
    assert "region" in ai.fallback_ready(cfg)
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    assert "workspace" in ai.fallback_ready(cfg)
    cfg.ai.fallback_workspace = "wrkspc_test"
    assert ai.fallback_ready(cfg) is None


def test_aws_route_uses_the_sdk_client_with_the_same_body(tmp_path, monkeypatch):
    import sys
    import types
    made = {}

    class FakeAWS:
        def __init__(self, **kw):
            made["kw"] = kw
            self.messages = NS(create=self.create)

        def create(self, **body):
            made["body"] = body
            return NS(to_dict=lambda: {"content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn", "usage": {}})
    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(AnthropicAWS=FakeAWS))
    cfg = cfg_for(tmp_path)
    cfg.ai.fallback, cfg.ai.fallback_region, cfg.ai.fallback_workspace = "aws", "us-east-1", "wrkspc_x"
    body = {"model": "claude-haiku-5-5", "max_tokens": 16, "system": [{"type": "text", "text": "s"}],
            "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 2}], "messages": []}
    r = ai._post_aws(cfg, body)
    assert r["content"][0]["text"] == "hi" and made["body"] == body
    assert made["kw"]["aws_region"] == "us-east-1" and made["kw"]["workspace_id"] == "wrkspc_x"
    assert "api_key" not in made["kw"]                                          # credentials: the AWS chain, not us
    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace())
    with pytest.raises(ai.AIOff, match="anthropic\\[aws\\]"):
        ai._post_aws(cfg, body)


# ---------------------------------------------------------------- preflight + jobhealth
class Rem:
    def __init__(self):
        self.alerts = []

    def alert(self, *a, **k):
        self.alerts.append((a, k))


def test_preflight_pushes_once_when_down_and_once_when_back(tmp_path):
    cfg = cfg_for(tmp_path)
    rem = Rem()
    out = ai.preflight(cfg, rem, post=down, now=NOW, log=lambda *_: None)
    assert out["ok"] is False and "usage limits" in out["error"]
    (a, k), = rem.alerts
    assert a[0] == "Claude is unreachable" and a[3] == "high" and k["push"] is True and k["route"] is False
    assert "waits for your tap" in a[1] and "Still protected by rules" in a[1] and "Limits" in a[1]
    assert "usage limits" in ai.claude_down(tmp_path, NOW + timedelta(minutes=5))
    ai.preflight(cfg, rem, post=down, now=NOW + timedelta(minutes=15), log=lambda *_: None)
    assert len(rem.alerts) == 1                                                 # still down: no second ring
    out = ai.preflight(cfg, rem, post=answer(), now=NOW + timedelta(minutes=30), log=lambda *_: None)
    assert out["ok"] and rem.alerts[-1][0][0] == "Claude is back" and len(rem.alerts) == 2
    assert ai.claude_down(tmp_path, NOW + timedelta(minutes=31)) is None


def test_preflight_schedule(tmp_path):
    at = lambda h, m: datetime(2026, 11, 10, h, m, tzinfo=ET)
    assert not ai.preflight_due(tmp_path, at(7, 30)) and ai.preflight_due(tmp_path, at(8, 0))
    ai._save(tmp_path / "ai" / "preflight.json", dict(ok=True, at=at(8, 0).isoformat()))
    assert not ai.preflight_due(tmp_path, at(8, 5)) and not ai.preflight_due(tmp_path, at(12, 0))
    ai._save(tmp_path / "ai" / "preflight.json", dict(ok=False, at=at(8, 0).isoformat()))
    assert not ai.preflight_due(tmp_path, at(8, 10)) and ai.preflight_due(tmp_path, at(8, 16))   # every 15 min while down
    assert ai.preflight_due(tmp_path, at(14, 0)) and not ai.preflight_due(tmp_path, at(21, 0))
    ai._save(tmp_path / "ai" / "preflight.json", dict(ok=True, at=(at(8, 0) - timedelta(days=1)).isoformat()))
    assert ai.preflight_due(tmp_path, at(8, 1))                                                  # a new day


def test_system_check_says_claude_is_down_mid_session(tmp_path):
    from ibkr_bridge import jobhealth
    cfg = cfg_for(tmp_path)
    t = datetime(2026, 11, 10, 11, 0, tzinfo=ET)
    assert jobhealth.claude_down_check(tmp_path, t) is None
    send = ai.route(cfg, primary=down)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            send({"model": "m"}, "k")
    why = jobhealth.claude_down_check(tmp_path, datetime.now(ET))
    assert "failed 3 calls in a row" in why and "wait for your tap" in why
    ai.route(cfg, primary=answer())({"model": "m"}, "k")
    assert jobhealth.claude_down_check(tmp_path, datetime.now(ET)) is None


# ---------------------------------------------------------------- the ladder: one test per rung
def _real_judge():
    """conftest stubs autojudge.judge everywhere; the ladder needs the real one."""
    from ibkr_bridge import autojudge
    return importlib.reload(autojudge)


def _order(pid, type_, rule=None, **kw):
    it = dict(type=type_, symbol="KO", qty=12, limit=90.0, account="live", rationale="x", meta={})
    if rule:
        it["meta"]["rule"] = rule
    it.update(kw)
    return dict(id=pid, intent=it)


def test_rung_ibkr_stops_need_no_claude(tmp_path):
    """A stop resting at IBKR is the broker's order: placing a buy with its stop makes no Claude call at all."""
    rung("ibkr_stops")
    from ibkr_bridge import autojudge
    from ibkr_bridge.tests.test_accounts import ACT, NOW as T, PLAN, setup
    b, real = setup(tmp_path)
    p = b.propose(PLAN, now=T)
    r = b.approve(p["id"], lambda *_: True, now=T, by="Owner")                    # the owner's tap: no judge involved
    assert r["status"] == "submitted" and p["intent"]["stop"] == 95.0
    sent = real[ACT].orders[p["id"]]                                             # the buy AND its stop are at the broker
    assert len(sent) >= 2 and any("ST" in str(o.get("type", "")).upper() or o.get("parent_id") for o in sent), sent
    assert not (tmp_path / "ai" / "health.json").exists()                        # Claude was never asked


@pytest.mark.parametrize("rule", ["crash", "night_stop", "earnings_exit", "overnight_trim", "stop_gap", "plan_wrong"])
def test_rung_emergency_exits_act_on_rules(tmp_path, rule):
    rung("emergency_exits")
    aj = _real_judge()
    ok, why, by, _ = aj.judge(cfg_for(tmp_path), None, _order("e1", "stock_sell", rule), post=down, log=lambda *_: None)
    assert ok is True and by == "rules (Claude unavailable)" and "emergency rule acted" in why
    importlib.reload(aj)


def test_rung_a_missing_stop_is_put_back_on_rules(tmp_path):
    rung("restore_stop")
    aj = _real_judge()
    o = _order("r1", "stock_stop", "executor_restore", stop=84.0)
    ok, why, by, _ = aj.judge(cfg_for(tmp_path), None, o, post=down, log=lambda *_: None)
    assert ok is True and by == "rules (Claude unavailable)"
    ok, why, by, _ = aj.judge(cfg_for(tmp_path), None, _order("r2", "stock_stop", "stop_check", stop=84.0), post=down,
                              log=lambda *_: None)
    assert ok is False and by == "none"                                          # an ordinary stop move still waits
    importlib.reload(aj)


def test_rung_crash_plan_falls_back_to_the_rules(tmp_path, monkeypatch):
    rung("crash_plan")
    from ibkr_bridge.tests import test_crashmind
    test_crashmind.test_claude_down_rules_act(tmp_path, monkeypatch)             # "Claude unavailable — rules acted"


def test_rung_a_plan_still_raises_its_stop(tmp_path, monkeypatch):
    rung("raise_stop")
    aj = _real_judge()
    real = aj.judge
    monkeypatch.setattr(aj, "judge", lambda cfg, store, p, now=None, post=None,
                        log=print: real(cfg, store, p, now, post=down, log=log))
    ok, why = aj.judge_adjust(cfg_for(tmp_path), None, "x1", "KO", 12, 92.0, old_stop=90.0, why="the exit line rose",
                              log=lambda *_: None, rule="plan_trail")
    assert ok is True and "Claude unavailable" in why
    importlib.reload(aj)


@pytest.mark.parametrize("type_,rule", [("stock_buy", None), ("put_spread_open", None), ("stock_sell", "target"),
                                        ("stock_stop", "stop_move"), ("option_buy", None)])
def test_rung_other_automatic_orders_wait_for_the_owners_tap(tmp_path, type_, rule):
    rung("auto_orders")
    aj = _real_judge()
    cfg = cfg_for(tmp_path)
    p = _order("a1", type_, rule)
    ok, why, by, _ = aj.judge(cfg, None, p, post=down, log=lambda *_: None)
    assert ok is False and by == "none" and "waits for your tap" in why
    assert aj.gate(cfg, None, p, "Owner")[0] is True                              # the owner's tap is its own decision
    importlib.reload(aj)


def test_rung_reviews_give_no_ok_so_nothing_new_is_placed(tmp_path, monkeypatch):
    rung("reviews")
    from ibkr_bridge import standing
    from ibkr_bridge.tests.test_ai import Rem as R2
    from ibkr_bridge.tests.test_decide import _Store, _order as buy
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    p = buy("r1")
    b = NS(cfg=cfg_for(tmp_path), store=_Store([p]))
    out = ai.review_pending(b, R2(), post=down, log=lambda *_: None)
    assert out == []                                                             # no verdict was invented
    assert standing.sure_gate(tmp_path, p, datetime.now(timezone.utc)) == "waiting for Claude's review"
    assert p["status"] == "proposed"                                             # still in Orders for the owner's tap


def test_rung_desk_releases_every_idea(tmp_path):
    rung("desk")
    from ibkr_bridge.tests import test_desk
    test_desk.test_claude_down_releases_ideas_never_hides_them(tmp_path)


def test_rung_alerts_become_plain_pushes(tmp_path, monkeypatch):
    rung("alerts")
    from ibkr_bridge import agentic
    from ibkr_bridge.config import AIConfig
    agentic.enqueue(tmp_path, dict(title="SELLOFF: SPY -2.6% today", body="SPY 760", ticker="SPY",
                                   kind="market", priority="high"))
    monkeypatch.setattr("ibkr_bridge.agent.run", down)
    monkeypatch.setattr("ibkr_bridge.gate.judge", lambda *a, **k: None, raising=False)
    pushes = []
    rem = NS(alert=lambda *a, **k: pushes.append((a, k)), review_save=lambda *a: None, sync=lambda rows: {},
             publish=lambda *a: None)
    store = NS(list=lambda statuses=None, limit=0: [])
    agentic.dispatch(NS(cfg=NS(state_path=tmp_path, ai=AIConfig()), store=store), rem, log=lambda *a: None)
    (a, k), = pushes
    assert a[0].startswith("SELLOFF: SPY") and k["push"] is True and k["route"] is False and "(" in a[1]   # labelled why
    assert json.loads((tmp_path / "agentic" / "queue.json").read_text()) == []    # not lost, not looped


def test_rung_chat_fails_with_a_plain_error(tmp_path, monkeypatch):
    rung("chat")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    with pytest.raises(RuntimeError, match="usage limits"):
        ai.ask(cfg_for(tmp_path), "GENERAL", "what do I hold?", post=down)


def test_rung_products_are_skipped_and_headlines_use_keywords(tmp_path, monkeypatch):
    rung("products")
    from ibkr_bridge import newsfeed
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    cfg = cfg_for(tmp_path)
    with pytest.raises(RuntimeError):
        ai.call(cfg, "brief", cfg.ai.brief_model, ai.BRIEF_SYSTEM, "x", post=down)
    with pytest.raises(RuntimeError):
        ai.triage(cfg, [dict(title="Trading halted on NYSE", tickers=["SPY"])], post=down)
    impact, direction, alarm = newsfeed.classify("Trading halted on NYSE after circuit breaker")
    assert alarm is True and impact == "high"                                    # the rules still catch an alarm


def test_every_rung_has_a_test_and_the_ladder_reads_plainly():
    """Runs last in this file: a rung added to degrade.LADDER without a test here fails."""
    assert {r["id"] for r in degrade.LADDER} == TESTED
    t = degrade.text()
    assert "Still acts (rules)" in t and "Waits for your tap" in t and "Skipped until it is back" in t
    assert {r["level"] for r in degrade.LADDER} == {degrade.ACTS, degrade.WAITS, degrade.SKIPPED}
