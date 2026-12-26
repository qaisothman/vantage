"""Replay harness: capture what Claude saw, replay it dry, run the regression cases, gate the deploy."""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ibkr_bridge import agent, ai, replay
from ibkr_bridge.config import Config

NOW = datetime(2026, 1, 15, 15, 0, tzinfo=timezone.utc)


def cfg_for(tmp_path):
    return Config(state_dir=str(tmp_path))


def script(*turns):
    """A fake Claude: each turn is a list of tool calls [(name, input)] or a final answer string. A new conversation
    (one message in the body) starts the script again, so a retry sees the same behaviour."""
    original = list(turns)
    turns = list(turns)
    seen = []

    def post(body, key):
        if len(body["messages"]) == 1:
            turns[:] = list(original)
        seen.append(body)
        t = turns.pop(0) if turns else "done"
        if isinstance(t, str):
            return {"content": [{"type": "text", "text": t}], "stop_reason": "end_turn", "usage": {}}
        return {"content": [{"type": "tool_use", "id": f"t{len(seen)}_{i}", "name": n, "input": a}
                            for i, (n, a) in enumerate(t)], "stop_reason": "tool_use", "usage": {}}
    post.seen = seen
    return post


# ---------------------------------------------------------------- capture
def test_every_claude_call_is_captured_and_old_days_pruned(tmp_path):
    cfg = cfg_for(tmp_path)
    ai.call(cfg, "autojudge", "claude-haiku-5-5", "You are the last check.", '{"order": 1}',
            post=script('{"verdict": "ok", "why": "fine"}'))
    day = datetime.now(replay.ET).date().isoformat()
    rec = replay.captured(tmp_path, day)[0]
    assert rec["kind"] == "call" and rec["job"] == "autojudge" and rec["system"] == "You are the last check."
    assert rec["user"] == '{"order": 1}' and "ok" in rec["text"] and rec["systemHash"]
    (tmp_path / "ai").mkdir(exist_ok=True)
    agent.run(cfg, "what do I hold?", post=script([("get_portfolio", {})], "You hold KO."), log=lambda *_: None)
    recs = replay.captured(tmp_path, day, "ask")
    assert len(recs) == 1 and recs[0]["kind"] == "agent" and recs[0]["answer"] == "You hold KO."
    assert recs[0]["steps"][0]["tool"] == "get_portfolio" and "positions" in recs[0]["steps"][0]["output"]
    assert recs[0]["user"].endswith("Question: what do I hold?")
    old = tmp_path / "replay" / "2025-11-03"
    old.mkdir(parents=True)
    (old / "x.json.gz").write_bytes(b"")
    assert replay.prune(tmp_path, NOW) == 1 and not old.exists()
    assert replay.capture(None, {"job": "x"}) is None                 # never raises


def test_capture_is_not_in_the_offbox_backup():
    from ibkr_bridge import offbox
    assert "replay" not in offbox.MEMORY_DIRS


# ---------------------------------------------------------------- dry mode
def test_every_tool_is_read_or_has_a_dry_branch():
    """A new tool must be classified: READ (served from the cassette) or ACTING (DRY_RESULTS). Unclassified = this
    fails, so an acting tool can never run for real inside a replay."""
    names = set(agent.HANDLERS)
    assert {t["name"] for t in agent.TOOLS} == names
    both = agent.READ_TOOLS & set(agent.DRY_RESULTS)
    assert not both, both
    missing = names - agent.READ_TOOLS - set(agent.DRY_RESULTS)
    assert not missing, f"classify these tools for replay (READ_TOOLS or DRY_RESULTS): {sorted(missing)}"
    assert not (agent.READ_TOOLS | set(agent.DRY_RESULTS)) - names
    for n in ("propose_order", "set_stop", "manage_stop", "withdraw_order", "cancel_working_order", "cancel_order",
              "modify_order", "set_switch", "update_thesis", "set_tripwire", "restart_service", "run_job"):
        assert n in agent.DRY_RESULTS


def test_a_replay_runs_no_handler_and_records_intent(tmp_path, monkeypatch):
    def boom(c, a):
        raise AssertionError("a tool handler ran inside a replay")
    monkeypatch.setattr(agent, "HANDLERS", {k: boom for k in agent.HANDLERS})
    post = script([("get_portfolio", {}), ("get_quote", {"symbols": ["CAT"]})],
                  [("propose_order", {"action": "buy", "symbol": "CAT", "limits": [360.5, 352.0]}),
                   ("manage_stop", {"symbol": "KO", "stop": 90.0}), ("modify_order", {"id": "abc"})],
                  "Prepared.")
    res = agent.run(cfg_for(tmp_path), "x", post=post, log=lambda *_: None, job="agentic",
                    replay=dict(user="EVENTS …", cassette=replay.Cassette({"get_portfolio": {"positions": []}})))
    assert [x["tool"] for x in res["intended"]] == ["propose_order", "manage_stop"]
    assert [d["tool"] for d in res["diverged"]] == ["get_quote"]                    # not in the cassette
    out = {c["tool"]: c["output"] for c in res["calls"]}
    assert replay.NOT_IN_REPLAY in out["get_quote"]["error"]
    assert "only runs when the owner asks" in out["modify_order"]["error"]
    assert "prepared" in out["propose_order"]["result"] and "replay" not in json.dumps(out["propose_order"])
    assert post.seen[0]["messages"][0]["content"][0]["text"] == "EVENTS …"         # the recorded message, verbatim
    assert not list((tmp_path / "replay").glob("20*")) if (tmp_path / "replay").exists() else True   # not captured
    assert res["answer"] == "Prepared."


def test_cassette_from_a_capture_matches_by_input_then_order():
    c = replay.Cassette([dict(tool="get_quote", input={"symbols": ["A"]}, output={"A": 1}),
                         dict(tool="get_quote", input={"symbols": ["B"]}, output={"B": 2})])
    assert c.get("get_quote", {"symbols": ["B"]}) == {"B": 2}
    assert c.get("get_quote", {"symbols": ["Z"]}) == {"A": 1} and c.get("get_quote", {}) is None
    seq = replay.Cassette({"get_orders": {"__seq__": [{"n": 1}, {"n": 2}]}})
    assert [seq.get("get_orders", {})["n"] for _ in range(3)] == [1, 2, 2]


# ---------------------------------------------------------------- replay a day + diff
def test_replay_day_and_diff_shows_what_a_prompt_change_did(tmp_path):
    cfg = cfg_for(tmp_path)
    t0 = datetime.now(timezone.utc)
    day = t0.astimezone(replay.ET).date().isoformat()
    replay.capture(tmp_path, dict(kind="agent", job="agentic", question="EVENTS: crash", user="EVENTS: crash", usd=0.2,
                                  answer="Pulled the CAT bid.", steps=[
                                      dict(tool="get_portfolio", input={}, output={"positions": []}),
                                      dict(tool="withdraw_order", input={"id": "w_cat"}, output={"result": "withdrawn"}),
                                      dict(tool="set_stop", input={"symbol": "KO", "stop": 95},
                                           output={"error": "refused"})]), t0)
    rec = replay.captured(tmp_path, day, "agentic")[0]
    sig = replay.original_signature(rec)
    assert sig["withdrawals"] == ["w_cat"] and sig["stops"] == []                # a refused action didn't happen

    def claude(body, key):                                 # today's prompts: keeps the bid; the one door says no
        if "tools" in body:
            return script([("get_portfolio", {})], "Kept the bid.")(body, key) \
                if len(body["messages"]) == 1 else {"content": [{"type": "text", "text": "Kept the bid."}],
                                                    "stop_reason": "end_turn", "usage": {}}
        return {"content": [{"type": "text", "text": '{"verdict": "no", "why": "trigger not reached"}'}],
                "stop_reason": "end_turn", "usage": {}}
    replay.capture(tmp_path, dict(kind="call", job="autojudge", system="sys", user="{}", usd=0.01,
                                  text='{"verdict": "ok", "why": "x"}'), t0)
    run = replay.run_day(cfg, day, post=claude, log=lambda *_: None)
    d = {r["job"]: r for r in replay.diff_rows(run)}
    assert d["agentic"]["same"] is False and d["agentic"]["changes"]["withdrawals"] == dict(before=["w_cat"], after=[])
    assert d["autojudge"]["changes"]["verdict"] == dict(before="ok", after="no")
    table = replay.diff_table(run)
    assert "0 same, 2 changed" in table and "≠" in table
    assert replay.latest_run(tmp_path)["day"] == day
    assert len(replay.captured(tmp_path, day)) == 2                               # replays were not captured


def test_a_single_call_is_replayed_with_todays_prompt(tmp_path):
    from ibkr_bridge import autojudge
    post = script('{"verdict": "no", "why": "x"}')
    out = replay.rerun(cfg_for(tmp_path), dict(kind="call", job="autojudge", system="OLD PROMPT", user="{}"), post=post)
    assert out["promptFrom"] == "current" and post.seen[0]["system"][0]["text"].startswith(autojudge.SYSTEM[:60])
    post = script("{}")
    out = replay.rerun(cfg_for(tmp_path), dict(kind="call", job="an_old_job", system="OLD PROMPT", user="{}"), post=post)
    assert out["promptFrom"] == "captured" and post.seen[0]["system"][0]["text"].startswith("OLD PROMPT")


# ---------------------------------------------------------------- assertions
def test_check_assertions():
    res = dict(answer='{"verdict": "fix", "adjust": {"limit": 74.9}}',
               intended=[dict(tool="propose_order", args=dict(symbol="CAT", action="BUY", limits=[360.5, 352.0])),
                         dict(tool="manage_stop", args=dict(symbol="HON", stop=209.5))],
               calls=[dict(tool="get_orders", input=dict(fresh=True)),
                      dict(tool="manage_stop", input=dict(symbol="HON", stop=209.5))], diverged=[])
    ok = {"assert": [
        dict(acts=dict(tool="propose_order", args=dict(symbol="cat", action="buy"), any_gte=dict(limits=360))),
        dict(no_acts=dict(tool=["manage_stop", "set_stop"], args=dict(symbol="HON"), gte=dict(stop=210))),
        dict(calls=dict(tool="get_orders", args=dict(fresh=True))),
        dict(before=dict(first=dict(tool="get_orders"), then=dict(tool="manage_stop"))),
        dict(json=dict(path="verdict", **{"in": ["ok", "fix"]})), dict(json=dict(path="adjust.limit", lte=75)),
        dict(answer_none=["skip"]), dict(not_diverged=True)]}
    assert replay.check(ok, res) == []
    bad = {"assert": [
        dict(acts=dict(tool="propose_order", any_gte=dict(limits=400)), why="must fill now"),
        dict(no_acts=dict(tool="manage_stop", args=dict(symbol="HON"), gte=dict(stop=200))),
        dict(no_calls=dict(tool="get_orders")), dict(json=dict(path="verdict", **{"is": "ok"})),
        dict(before=dict(first=dict(tool="get_positions"), then=dict(tool="manage_stop"))),
        dict(answer_any=["protocol"])]}
    fails = replay.check(bad, res)
    assert len(fails) == 6 and "must fill now" in fails[0]


# ---------------------------------------------------------------- the regression cases
def test_incident_cases_are_well_formed():
    cs = replay.cases()
    assert len(cs) >= 10
    for c in cs:
        assert c["title"] and c["incident"] and c["user"] and c["assert"], c["id"]
        assert c["kind"] in ("agent", "call") and c["job"]
        for t in (c.get("cassette") or {}):
            assert t in agent.READ_TOOLS, f"{c['id']}: cassette for {t}, which is not a read tool"
        for a in c["assert"]:
            for k in ("acts", "no_acts"):
                ts = (a.get(k) or {}).get("tool")
                for t in ([ts] if isinstance(ts, str) else ts or []):
                    assert t in agent.DRY_RESULTS, f"{c['id']}: {t} is not an acting tool"
    src = Path(replay.CASES_DIR / "build_cases.py").read_text()
    assert all(c["id"] in src for c in cs)                                         # JSON is built from build_cases.py


def test_nothing_is_installed_without_the_cases():
    """Both ways to install ask the gate and stop on anything but 0. --force has no part in it."""
    dep = Path(__file__).resolve().parents[2] / "deploy"
    if not (dep / "ship.sh").exists():
        import pytest
        pytest.skip("the deploy scripts live in the repo, not next to the code on the server")
    for f in ("ship.sh", "apply-staged.sh"):
        s = (dep / f).read_text()
        ask, stop = s.index("ibkr_bridge replay gate"), s.index('if [ "$grc" -ne 0 ]')
        install = s.index("changed=$(rsync", s.index("# What Claude reads"))
        assert ask < stop < install and "FORCE" not in s[s.index("# What Claude reads"):install], f


def test_no_test_needs_files_the_server_does_not_get():
    """The server only gets ibkr_bridge/, and a failing test there refuses the deploy. A test may read a file outside
    that folder (a migration, a deploy script) only if it skips when the file is missing."""
    import re
    here = Path(__file__).resolve().parent
    bad = []
    for f in sorted(here.glob("test_*.py")):
        src = f.read_text()
        for m in re.finditer(r"parents\[[2-9]\]", src):
            block = src[m.start():m.start() + 600]
            reads = "read_text(" in block[:320]
            if reads and "pytest.skip" not in block and ".exists()" not in block:
                bad.append(f"{f.name}: {src[max(0, m.start() - 40):m.start() + 60].strip()!r}")
    assert not bad, bad


def test_a_decider_case_reads_old_words_like_the_system_does():
    """decide.clean reads "no" (the one door's word) as "skip", so the check of a decide_ case reads it the same way.
    Cases of other jobs compare the word as written."""
    from ibkr_bridge import replay
    case = dict(job="decide_autojudge", **{"assert": [dict(json=dict(path="verdict", **{"in": ["skip", "fix"]}))]})
    assert replay.check(case, dict(answer='{"verdict": "no", "confidence": 0.9}')) == []
    assert replay.check(case, dict(answer='{"verdict": "ok"}'))            # a take still fails
    plain = dict(job="autojudge", **{"assert": [dict(json=dict(path="verdict", **{"is": "no"}))]})
    assert replay.check(plain, dict(answer='{"verdict": "no"}')) == []     # other jobs are read as written
