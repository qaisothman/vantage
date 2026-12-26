"""Claude's control room: switches, limits, jobs, restarts, health."""
import json
from types import SimpleNamespace as NS

import pytest

from ibkr_bridge import sysctl
from ibkr_bridge.config import LiveConfig
from ibkr_bridge.owner import NeedsOwner


def buy(strategy="swingdesk", **meta):
    return {"type": "stock_buy", "symbol": "MSFT", "qty": 10, "limit": 100.0, "stop": 90.0, "account": "live",
            "purpose": "sleeve", "meta": {"strategy": strategy, **meta}}


def test_switch_off_blocks_only_new_openings_of_that_part(tmp_path):
    sysctl.set_switch(tmp_path, "swingdesk", False, "claude (agentic)", "3 bad fills today", hours=24)
    why = sysctl.violation(tmp_path, buy())
    assert why and "swingdesk is switched OFF by Claude" in why
    assert sysctl.violation(tmp_path, buy("claude")) is None                                # other parts untouched
    assert sysctl.violation(tmp_path, {**buy(), "type": "stock_sell"}) is None           # exits never blocked
    assert sysctl.violation(tmp_path, buy(asked=True)) is None                           # the owner's asks pass
    assert sysctl.violation(tmp_path, {**buy(), "account": "paper"}) is None
    sysctl.set_switch(tmp_path, "swingdesk", True, "claude (ask)", "fills look normal again")
    assert sysctl.violation(tmp_path, buy()) is None


def test_features_and_who_may_turn_things_back_on(tmp_path):
    sysctl.set_switch(tmp_path, "claude", False, "Owner (chat)", "no new names this week")
    assert "claude" in sysctl.violation(tmp_path, buy("claude"))
    with pytest.raises(ValueError, match="only their tap"):
        sysctl.set_switch(tmp_path, "claude", True, "claude (agentic)")                  # the owner's OFF stays OFF
    with pytest.raises(NeedsOwner):
        sysctl.set_switch(tmp_path, "claude", True, "Owner (chat)")                     # words in the chat are not a tap
    sysctl.set_switch(tmp_path, "claude", True, "Owner (app)")
    with pytest.raises(ValueError, match="protection"):
        sysctl.set_switch(tmp_path, "hedge", False, "claude (agentic)")              # can't drop protection
    (tmp_path / "evidence").mkdir()
    (tmp_path / "evidence" / "cut.json").write_text(json.dumps({"swingdesk": {"why": "losing", "label": "Swing desk"}}))
    with pytest.raises(ValueError, match="report card"):
        sysctl.set_switch(tmp_path, "swingdesk", True, "claude (ask)")


def test_limits_lower_on_its_own_raise_on_the_owners_tap(tmp_path):
    with pytest.raises(ValueError, match="unknown limit"):                 # no total-risk budget
        sysctl.set_limit(tmp_path, "totalRisk", 0.04, "claude (agentic)", "storm tempo")
    assert list(sysctl.LIMITS) == ["newNames"]
    lc = LiveConfig(enabled=True, account="U1", max_new_week=3)
    sysctl.set_limit(tmp_path, "newNames", 1, "claude (agentic)", "too many open swings")
    assert sysctl.live_cfg(tmp_path, lc).max_new_week == 1
    with pytest.raises(ValueError, match="adds risk"):
        sysctl.set_limit(tmp_path, "newNames", 3, "claude (agentic)")
    sysctl.set_limit(tmp_path, "newNames", 3, "Owner (app)")
    with pytest.raises(ValueError, match="hard cap"):
        sysctl.set_limit(tmp_path, "newNames", 11, "Owner (app)")


def test_jobs_restarts_and_errors(tmp_path):
    seen = []
    res = sysctl.run_job(tmp_path, "events", runner=lambda cmd: (seen.append(cmd), (0, "9 events saved"))[1])
    assert res["ok"] and seen[0][-1] == "events" and "saved" in res["tail"]
    sysctl.run_job(tmp_path, "analysis", "ko", runner=lambda cmd: (seen.append(cmd), (0, ""))[1])
    assert seen[-1][-1] == "KO"
    with pytest.raises(ValueError):
        sysctl.run_job(tmp_path, "approve")                                             # not a job
    with pytest.raises(ValueError):
        sysctl.run_job(tmp_path, "analysis")                                            # needs a ticker
    sysctl.request_restart(tmp_path, "stream", "quotes 12 min old", "claude (agentic)")
    assert "stream" in json.loads((tmp_path / "restart_request.json").read_text())
    with pytest.raises(ValueError, match="hour"):
        sysctl.request_restart(tmp_path, "stream", "again", "claude (agentic)")
    with pytest.raises(ValueError, match="phone"):
        sysctl.request_restart(tmp_path, "ib-gateway", "x", "claude")
    sysctl.note_error(tmp_path, "10:01:02 desk skipped: RuntimeError('x')")
    sysctl.note_error(tmp_path, "10:01:03 paper autopilot DU1 -> filled")                # not trouble
    snap = sysctl.snapshot(tmp_path)
    assert len(snap["recentErrors"]) == 1 and "events" in snap["jobsYouCanRun"]


def test_agent_tools_and_the_owners_word(tmp_path):
    from ibkr_bridge import agent
    c = NS(state=tmp_path, job="agentic", actions=[], cfg=None)
    out = agent.execute(c, "set_switch", {"part": "swingdesk", "on": False, "why": "bad fills", "owner_word": True})
    assert "OFF" in out["result"]
    assert "Claude" in sysctl.violation(tmp_path, buy())                    # dispatcher != the owner's word
    c.job = "ask"
    out = agent.execute(c, "set_limit", {"name": "newNames", "value": 1, "why": "weak market"})
    assert "newNames" in out["result"] and sysctl.limit(tmp_path, "newNames") == 1       # lowering is Claude's to do
    out = agent.execute(c, "set_limit", {"name": "newNames", "value": 8, "why": "the owner asked", "owner_word": True})
    assert out["waits"] and sysctl.limit(tmp_path, "newNames") == 1                      # raising waits for the tap
    assert "systemCheck" in agent.execute(c, "get_system", {})


def test_the_hedge_switch_stops_hedges_only(tmp_path):
    put = {"type": "option_buy", "symbol": "SPY", "qty": 1, "limit": 2.0, "right": "P", "strike": 600,
           "expiry": "20261204", "account": "live", "purpose": "sleeve", "meta": {"strategy": "hedge", "hedge": True}}
    sysctl.set_switch(tmp_path, "hedge", False, "Owner (app)", "swing desk only")
    assert "hedge is switched OFF" in (sysctl.violation(tmp_path, put) or "")
    assert sysctl.violation(tmp_path, buy()) is None
