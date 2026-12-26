"""The chat Claude can read and run the swing desk."""
from ibkr_bridge import agent
from ibkr_bridge.strategy import text as strategy


def test_chat_can_read_and_run_the_swing_desk(tmp_path, monkeypatch):
    names = {t["name"] for t in agent.tools_for("ask")}
    assert "get_swing_plans" in names and "get_swing_plans" in agent.READ_TOOLS
    assert "get_swing_plans" in {t["name"] for t in agent.tools_for("round")}
    run = next(t for t in agent.TOOLS if t["name"] == "run_now")
    assert "swingdesk" in run["input_schema"]["properties"]["what"]["enum"]
    assert strategy.SUMMARY in agent.SYSTEM                      # how to trade comes from the strategy only
    got = []
    from ibkr_bridge import swingdesk
    monkeypatch.setattr(swingdesk, "_spawn", lambda state, args, log=print: got.append(args) or True)
    c = agent.Ctx.__new__(agent.Ctx)
    c.state, c.actions, c.bridge, c.job = tmp_path, [], None, "agentic"
    assert "only the owner's chat" in agent.t_run_now(c, {"what": "swingdesk"})["error"]   # background jobs can't
    assert got == []
    c.job = "ask"
    assert "started" in agent.t_run_now(c, {"what": "swingdesk"})["result"]
    assert "min ago" in agent.t_run_now(c, {"what": "swingdesk"})["result"]   # still running, no runs entry yet
    assert "started" in agent.t_run_now(c, {"what": "swingdesk", "symbol": "aapl"})["result"]
    assert got == [["run", "--slot", "ask"], ["quick", "--symbol", "AAPL"]]
    (swingdesk._dir(tmp_path) / "chat_runs.json").unlink()
    import json
    from datetime import datetime, timezone
    swingdesk._dir(tmp_path)
    (swingdesk._dir(tmp_path) / "plans.json").write_text(json.dumps(
        {"plans": {}, "runs": [{"at": datetime.now(timezone.utc).isoformat(), "slot": "ask", "only": None}]}))
    assert "min ago" in agent.t_run_now(c, {"what": "swingdesk"})["result"]           # no second run in 20 min
    assert len(got) == 2
    from datetime import timedelta
    # a slot run 25 min ago (UTC log) + a chat run 2 min ago in New York time -> refused
    et_ = datetime.now(timezone.utc).astimezone(agent.ET)
    (swingdesk._dir(tmp_path) / "plans.json").write_text(json.dumps(
        {"plans": {}, "runs": [{"at": (datetime.now(timezone.utc) - timedelta(minutes=25)).isoformat(), "only": None}]}))
    (swingdesk._dir(tmp_path) / "chat_runs.json").write_text(json.dumps(
        [{"at": (et_ - timedelta(minutes=2)).isoformat(), "only": None}, "junk"]))
    assert "2 min ago" in agent.t_run_now(c, {"what": "swingdesk"})["result"]
    assert len(got) == 2
    out = agent.t_get_swing_plans(c, {})
    assert out["active"] == [] and "run_now('swingdesk')" in out["note"]
