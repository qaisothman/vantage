"""trial_gate.py: only a version that passed every case three times may be installed."""
import json
import re
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from ibkr_bridge import ai, trial, trial_cases, trial_gate
from ibkr_bridge.config import AIConfig

CASES = [dict(id=f"c{i}", title=f"case {i}") for i in range(3)]


class Inline:
    """Runs a try at once, in this process."""

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def submit(self, fn, *a):
        from concurrent.futures import Future
        f = Future()
        try:
            f.set_result(fn(*a))
        except Exception as e:  # noqa: BLE001
            f.set_exception(e)
        return f


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(trial_gate, "ProcessPoolExecutor", Inline)
    monkeypatch.setattr(trial_cases, "load", lambda which="release",
                        only=None: [c for c in CASES if not only or only in c["id"]])
    return NS(ai=AIConfig(), state_path=tmp_path)


def answers(**special):
    """A stand-in for the real try. special: case -> its verdicts in order; every other try passes. Counts the tries."""
    asked = []

    def ask(cid, settings):
        asked.append(cid)
        v = special[cid].pop(0) if special.get(cid) else "passed"
        if v == "crash":
            raise MemoryError("killed")
        return dict(verdict=v, why=[] if v == "passed" else [f"{v}!"], usd=0.01, answer="", tools=[], models=[])
    ask.asked = asked
    return ask


def test_three_passes_of_every_case_install(cfg):
    ask = answers()
    assert trial_gate.gate(cfg, log=lambda *_: None, ask=ask) == 0
    assert sorted(ask.asked) == sorted(["c0", "c1", "c2"] * 3)


def test_one_failed_try_of_three_blocks(cfg):
    ask = answers(c1=["passed", "failed"])
    said = []
    assert trial_gate.gate(cfg, log=said.append, ask=ask) == 1
    assert len(ask.asked) == 6                                       # the third round is not paid for
    assert any(s.startswith("FAIL  c1  1 of 2") and "failed!" in s for s in said)
    assert trial_gate.gate(cfg, log=said.append, ask=answers(c0=["failed"])) == 1      # a failure is not kept as a pass


def test_a_try_without_a_valid_result_is_repeated_once_then_blocks(cfg):
    assert trial_gate.gate(cfg, log=lambda *_: None, ask=answers(c2=["invalid"])) == 0
    (cfg.state_path / "replay" / "passed.json").unlink()
    assert trial_gate.gate(cfg, log=lambda *_: None, ask=answers(c2=["invalid", "invalid"])) == 3
    assert trial_gate.gate(cfg, log=lambda *_: None, ask=answers(c2=["crash", "crash"])) == 3
    assert trial_gate.gate(cfg, log=lambda *_: None, ask=answers(c2=["invalid", "failed"])) == 1


def test_a_failed_case_is_never_hidden_by_an_invalid_one(cfg):
    assert trial_gate.gate(cfg, log=lambda *_: None, ask=answers(c0=["invalid", "invalid"], c1=["failed"])) == 1


def test_without_a_key_the_cases_give_no_result_and_no_budget_or_no_case_blocks(cfg, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert trial_gate.run(cfg, "release", log=lambda *_: None)["status"] == "invalid"
    out = trial_gate.run(cfg, max_usd=0.02, log=lambda *_: None, ask=answers())
    assert out["status"] == "invalid" and "budget" in json.dumps(out["rows"])
    assert trial_gate.run(cfg, only="nothing", log=lambda *_: None, ask=answers())["status"] == "invalid"


def test_a_version_that_passed_is_not_paid_for_twice(cfg, monkeypatch):
    none = answers()
    assert trial_gate.gate(cfg, log=lambda *_: None, ask=answers()) == 0
    assert trial_gate.gate(cfg, log=lambda *_: None, ask=none) == 0 and none.asked == []
    cfg.ai.chat_model = "claude-sonnet-5-6"                          # another model is another version
    assert trial_gate.gate(cfg, log=lambda *_: None, ask=none) == 0 and len(none.asked) == 9


@pytest.mark.parametrize("how", [dict(which="change"), dict(which="release", only="c1")])
def test_only_a_full_release_run_counts(cfg, how):
    assert trial_gate.run(cfg, log=lambda *_: None, ask=answers(), **how)["status"] == "passed"
    assert trial_gate.passed(cfg) == []


def test_two_models_are_compared_on_every_try(cfg):
    """No early stop here, and neither run counts as a pass of the installed version unless every try passed."""
    def ask(cid, settings):
        bad = settings["chat_model"] == "claude-sonnet-5-6" and cid == "c1"
        return dict(verdict="failed" if bad else "passed", why=["x"] if bad else [], usd=0.01, answer="", tools=[],
                    models=[])
    table = "\n".join(trial_gate.compare(cfg, "claude-sonnet-5-6", log=lambda *_: None, ask=ask))
    assert [ln.split() for ln in table.splitlines()][2] == ["c1", "3", "of", "3", "0", "of", "3"], table
    assert table.splitlines()[-2].split()[-2:] == ["3", "2"] and "$0.09" in table
    assert [r["settings"]["chat_model"] for r in trial_gate.passed(cfg)] == ["claude-opus-5-6"]


def test_the_code_may_not_change_during_the_run(cfg, monkeypatch):
    versions = iter(["before", "after"])
    monkeypatch.setattr(trial_gate, "fingerprint", lambda *a: next(versions))
    assert trial_gate.run(cfg, "release", log=lambda *_: None, ask=answers())["status"] == "invalid"
    assert trial_gate.passed(cfg) == []


def test_the_cost_is_booked_but_does_not_slow_the_server(cfg):
    trial_gate.run(cfg, "release", log=lambda *_: None, ask=answers())
    assert ai.usage(cfg.state_path)["jobs"]["replay"]["usd"] == pytest.approx(0.09)
    assert ai.usage(cfg.state_path)["usd"] == pytest.approx(0.09) and ai.day_spend(cfg.state_path) == 0


def test_the_suite_reads_no_settings_of_the_owner(tmp_path, monkeypatch, capsys):
    """Run by hand on a computer that has real settings: they are not opened, and nothing is written next to them."""
    from ibkr_bridge import cli
    (tmp_path / "own").mkdir()
    (tmp_path / "own" / "ibkr.json").write_text("not JSON")
    monkeypatch.setenv("VANTAGE_STATE", str(tmp_path / "own"))
    monkeypatch.delenv("VANTAGE_IBKR_CONFIG", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["vantage", "replay", "suite"])
    with pytest.raises(SystemExit) as end:
        cli.main()
    assert end.value.code == 3 and "no API key" in capsys.readouterr().out
    assert [p.name for p in (tmp_path / "own").iterdir()] == ["ibkr.json"]


# ------------------------------------------------------------ the version
def test_the_version_follows_what_claude_reads(tmp_path):
    root, st = tmp_path / "pkg", {"chat_model": "a"}
    (root / "replay_cases").mkdir(parents=True)
    (root / "sim").mkdir()
    (root / "strategy").mkdir()
    for name in trial_gate.ALSO:
        (root / name).write_text("x")
    (root / "newswire.py").write_text("def read(): pass")
    seen = [trial_gate.fingerprint(st, root)]
    (root / "newswire.py").write_text("def read(): return 1")
    assert trial_gate.fingerprint(st,
                                  root) == seen[0]                # a fix that doesn't touch Claude ships without the cases
    for change in (lambda: (root / "agent.py").write_text("SYSTEM = 'new'"),
                   lambda: (root / "newswire.py").write_text("ai.call(cfg, 'read', 'm', 'a new prompt', '')"),
                   lambda: (root / "strategy" / "text.py").write_text("JUDGE = 'another rule'"),
                   lambda: (root / "replay_cases" / "20_new.json").write_text("{}"),
                   lambda: st.update(chat_model="b")):
        change()
        seen.append(trial_gate.fingerprint(st, root))
    assert len(set(seen)) == 6


def test_every_file_that_asks_claude_is_part_of_the_version():
    """Each job name in a request to Claude is found in a file of the version. New modules are found by their request."""
    root = Path(trial_gate.__file__).parent
    names = {p.name for p in trial_gate.inputs(root)}
    asks = {p.name for p in root.glob("*.py") if "max_tokens=" in p.read_text()}
    assert asks and asks <= names, asks - names
    assert {"team.py", "swingdesk.py", "agentic.py", "rounds.py", "text.py", "cases.py"} <= names
    assert all(p.exists() for p in trial_gate.inputs(root))


# ------------------------------------------------------------ the real processes
def written(cid: str, settings: dict) -> dict:
    """A real try in its own process, with the written careful answer in Claude's place."""
    from ibkr_bridge.tests.trial_answers import ANSWERS
    case = next(c for c in trial_cases.load("all") if c["id"] == cid)
    r = trial.attempt(case, trial.scripted(ANSWERS[cid][0]), ai=settings)
    return {k: r[k] for k in ("verdict", "why", "usd", "models")}


def test_the_tries_run_in_their_own_processes(tmp_path):
    cfg = NS(ai=AIConfig(chat_model="claude-sonnet-5-6"), state_path=tmp_path)
    out = trial_gate.run(cfg, only="s14_a_crash", log=lambda *_: None, ask=written)
    assert out["status"] == "passed" and len(out["rows"][0]["tries"]) == 3, out


# ------------------------------------------------------------ Claude is off until the installed version has passed
@pytest.fixture
def on_server(monkeypatch):
    monkeypatch.setenv("VANTAGE_SERVER", "1")
    monkeypatch.setattr(ai, "_VERSION", {})


def test_a_key_alone_does_not_start_claude_on_the_server(cfg, on_server, monkeypatch):
    from ibkr_bridge import agent, serverstatus
    sent = []
    monkeypatch.setattr(ai, "_post", lambda *a, **k: sent.append(a))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert "no key" in ai.why_off(cfg) and not ai.can_run(cfg)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert "test-claude.sh" in ai.why_off(cfg) and ai.api_key(cfg) is None and serverstatus.claude(cfg)[0] == "off"
    for ask in (lambda: ai.call(cfg, "ask", cfg.ai.fast_model, "s", "u"),
                lambda: agent.run(cfg, "hello", log=lambda m: None)):
        with pytest.raises(ai.AIOff, match="has not passed its cases"):
            ask()
    assert not sent
    assert ai.preflight(cfg, log=lambda m: None)["ok"] is False and not sent
    trial_gate.run(cfg, "release", log=lambda *_: None, ask=answers())
    assert ai.why_off(cfg) is None and ai.api_key(cfg) == "k" and serverstatus.claude(cfg)[0] == "ok"
    cfg.ai.chat_model = "claude-sonnet-5-6"                    # another model is another version
    assert "test-claude.sh" in ai.why_off(cfg)


def test_an_update_installs_without_a_key_and_claude_stays_off_with_it(cfg, on_server, monkeypatch):
    said = []
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert trial_gate.gate(cfg, log=said.append) == 0 and "Claude is off" in said[0]
    assert trial_gate.passed(cfg) == []
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert not ai.can_run(cfg)
    cfg.ai.enabled = False
    assert trial_gate.gate(cfg, log=said.append) == 0 and "switched off" in said[1]


def test_nothing_else_reads_the_key():
    """Only ai.py hands out the key, and only the gate asks for it before the cases have passed."""
    root = Path(trial_gate.__file__).parent
    assert {p.name for p in root.glob("*.py") if re.search(r"environ.*ANTHROPIC_API_KEY", p.read_text())} == {"ai.py"}
    assert {p.name for p in root.glob("*.py") if "saved_key(" in p.read_text()} == {"ai.py", "trial_gate.py"}
