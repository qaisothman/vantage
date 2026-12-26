"""The morning pipeline runs once per trading day, and again after a failure (daily.py)."""
from datetime import datetime
from types import SimpleNamespace as NS

import pytest

from ibkr_bridge import daily
from ibkr_bridge.store import ET

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=ET)          # a Wednesday


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("VANTAGE_STATE", str(tmp_path))
    monkeypatch.delenv("VANTAGE_IBKR_CONFIG", raising=False)
    return tmp_path


def runner(ran, fail=None):
    def run(cmd, **k):
        ran.append(" ".join(cmd[3:]))
        return NS(returncode=int(ran[-1] == fail), stdout="", stderr="")
    return run


@pytest.mark.parametrize("now,due", [
    (NOW, True), (NOW.replace(hour=8, minute=29), False), (NOW.replace(hour=8, minute=30), True),
    (NOW.replace(hour=15, minute=30), False), (NOW.replace(day=19), False), (NOW.replace(day=25), False)])
def test_only_on_trading_days_in_the_morning_and_the_session(state, now, due):
    assert daily.due(state, now) is due


def test_it_runs_the_steps_in_order_once(state):
    ran = []
    assert daily.main(now=NOW, run=runner(ran)) == 0 and ran == ["sync", "scorecard", "exits"]
    assert daily.main(now=NOW.replace(hour=11), run=runner(ran)) == 0 and len(ran) == 3
    assert daily.main(now=NOW.replace(day=17), run=runner(ran)) == 0 and len(ran) == 6


def test_a_failed_step_stops_the_run_and_the_next_start_tries_again(state):
    ran = []
    assert daily.main(now=NOW, run=runner(ran, fail="scorecard")) == 1 and ran == ["sync", "scorecard"]
    ran.clear()
    assert daily.main(now=NOW, run=runner(ran)) == 0 and ran == ["sync", "scorecard", "exits"]


def test_a_step_that_crashes_leaves_no_marker(state):
    def run(*a, **k):
        raise TimeoutError
    assert daily.main(now=NOW, run=run) == 1 and daily.due(state, NOW)


def test_the_orders_go_to_the_app_when_a_phone_is_linked(state):
    (state / "remote.json").write_text("{}")
    ran = []
    daily.main(now=NOW, run=runner(ran))
    assert ran[-1] == "remote push"
