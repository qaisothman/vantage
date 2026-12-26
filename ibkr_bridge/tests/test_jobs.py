"""What the watcher starts, and when (jobs.py)."""
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from ibkr_bridge import ai, agentic, decide, desk, jobs, rounds
from ibkr_bridge.jobs import Jobs
from ibkr_bridge.store import ET

MONDAY, WEDNESDAY, SATURDAY, HOLIDAY = (2026, 12, 14), (2026, 12, 16), (2026, 12, 19), (2026, 12, 25)


def at(day, h, m=0):
    return datetime(*day, h, m, tzinfo=ET)


class Process:
    def __init__(self):
        self.code = None

    def poll(self):
        return self.code


class Watch:
    """The jobs with a clock of their own. Nothing is really started."""

    def __init__(self, state, live=True):
        cfg = NS(state_path=state, overnight=NS(enabled=False), ai=NS(enabled=False))
        self.started, self.lines, self.t = [], [], 0.0
        self.jobs = Jobs(cfg, None, live=live, log=self.lines.append, spawn=self.spawn, clock=lambda: self.t)

    def spawn(self, args, log):
        self.started.append((" ".join(args), Process()))
        return self.started[-1][1]

    def tick(self, now) -> list[str]:
        """-> what this pass started"""
        before, self.t = len(self.started), now.timestamp()
        self.jobs.tick(now)
        return [a for a, _ in self.started[before:]]

    def finish(self):
        for _, p in self.started:
            p.code = 0


@pytest.fixture
def watch(tmp_path, monkeypatch):
    monkeypatch.setattr(agentic, "ready", lambda state: False)
    monkeypatch.setattr(rounds, "due", lambda state, now: None)
    monkeypatch.setattr(desk, "ready", lambda *a: False)
    monkeypatch.setattr(decide, "ready", lambda *a: False)
    monkeypatch.setattr(ai, "can_run", lambda cfg: True)
    monkeypatch.setattr(ai, "preflight_due", lambda state, et: False)
    monkeypatch.setattr(ai, "review_todo", lambda *a: [])
    monkeypatch.setattr(ai, "resting", lambda state: False)
    return Watch(tmp_path)


def a_day(w, day, step=5) -> dict[str, list[str]]:
    """Runs a whole day. -> {job: the times it started}"""
    out, now = {}, at(day, 0)
    while now.date() == at(day, 0).date():
        for a in w.tick(now):
            out.setdefault(a, []).append(f"{now:%H:%M}")
        w.finish()
        now += timedelta(minutes=step)
    return out


def test_a_trading_day(watch):
    got = a_day(watch, WEDNESDAY)
    pulse, news, reads = got.pop("pulse"), got.pop("newsfeed"), got.pop("analysis")
    assert pulse[0] == "08:30" and pulse[1] == "08:35" and pulse[-1] == "16:20"
    assert news[0] == "07:00" and news[1] == "07:15" and news[-1] == "20:00"
    assert reads[:3] == ["08:45", "09:45", "10:00"] and reads[-2:] == ["15:30", "16:25"]
    assert got == {"events --alert": ["08:15"], "events": ["12:30", "16:30"], "caps": ["09:00", "16:30"],
                   "indicators": ["09:10", "16:50"], "stopaudit": ["09:50", "15:35"], "tradecheck grade": ["16:40"],
                   "nightly": ["16:55"]}


def test_the_drill_runs_on_monday_only(watch):
    assert a_day(watch, MONDAY)["drill"] == ["09:35"]


@pytest.mark.parametrize("day", [SATURDAY, HOLIDAY])
def test_nothing_runs_when_the_market_is_closed_all_day(watch, day):
    assert a_day(watch, day) == {}


def test_a_restart_does_not_repeat_a_daily_job(watch, tmp_path):
    assert "stopaudit" in watch.tick(at(WEDNESDAY, 9, 50))
    assert "stopaudit" not in Watch(tmp_path).tick(at(WEDNESDAY, 9, 55))
    assert "stopaudit" in Watch(tmp_path).tick(at(WEDNESDAY, 15, 40))                 # its second slot


def test_a_late_start_catches_up_inside_the_window(watch):
    got = watch.tick(at(WEDNESDAY, 11, 20))
    assert "stopaudit" in got and "indicators" not in got


def test_real_accounts_only(tmp_path, watch):
    assert "caps" not in Watch(tmp_path, live=False).tick(at(WEDNESDAY, 9, 0))


def test_a_job_that_still_runs_is_not_started_again(watch):
    assert "pulse" in watch.tick(at(WEDNESDAY, 10, 0))
    assert "pulse" not in watch.tick(at(WEDNESDAY, 10, 30))
    watch.finish()
    assert "pulse" in watch.tick(at(WEDNESDAY, 10, 31))


def test_one_job_that_cannot_start_does_not_stop_the_others(watch, monkeypatch):
    monkeypatch.setattr(agentic, "ready", lambda state: 1 / 0)
    assert "pulse" in watch.tick(at(WEDNESDAY, 10, 0)) and any("agentic skipped" in x for x in watch.lines)


def test_waiting_work_starts_at_any_hour(watch, monkeypatch):
    monkeypatch.setattr(agentic, "ready", lambda state: True)
    monkeypatch.setattr(desk, "ready", lambda *a: True)
    assert watch.tick(at(SATURDAY, 3)) == ["agentic", "desk"]
    assert watch.tick(at(SATURDAY, 3, 1)) == []                                       # both still run


def test_a_round_is_counted_before_it_starts(watch, monkeypatch):
    order = []
    monkeypatch.setattr(rounds, "due", lambda state, now: "open")
    monkeypatch.setattr(rounds, "start", lambda state, slot, now: order.append(slot))
    spawn = watch.jobs._spawn
    watch.jobs._spawn = lambda args, log: (order.append(args[0]), spawn(args, log))[1]
    watch.tick(at(SATURDAY, 10))
    assert order == ["open", "round"] and watch.started[0][0] == "round --slot open"


def test_the_overnight_watch_rests_from_friday_evening_to_sunday_evening(watch):
    watch.jobs.cfg.overnight.enabled = True
    friday, sunday = (2026, 12, 18), (2026, 12, 20)
    assert "overnight" in watch.tick(at(WEDNESDAY, 3))
    watch.finish()
    assert "overnight" not in watch.tick(at(WEDNESDAY, 3, 4)) and "overnight" in watch.tick(at(WEDNESDAY, 3, 5))
    watch.finish()
    assert "overnight" not in watch.tick(at(friday, 21)) and "overnight" not in watch.tick(at(sunday, 12))
    assert "overnight" in watch.tick(at(sunday, 19))


# ---------------------------------------------------------------- Claude's own jobs
@pytest.fixture
def claude(watch, monkeypatch):
    watch.jobs.cfg.ai.enabled = True
    monkeypatch.setattr(ai, "pm_brief_needed", lambda cfg, day: True)
    return watch


def asked(w, now) -> list[str]:
    out = [a for a in w.tick(now) if a.startswith("ai ")]
    w.finish()
    return out


def test_the_briefs_and_the_weekly_evaluation(claude):
    assert asked(claude, at(WEDNESDAY, 7, 0)) == [] and asked(claude, at(WEDNESDAY, 7, 15)) == ["ai brief am"]
    assert asked(claude, at(WEDNESDAY, 8, 0)) == [] and asked(claude, at(WEDNESDAY, 16, 45)) == ["ai brief pm"]
    assert asked(claude, at(SATURDAY, 10, 0)) == ["ai weekly"] and asked(claude, at(SATURDAY, 11, 0)) == []


def test_a_quiet_day_has_no_evening_brief(claude, monkeypatch, tmp_path):
    monkeypatch.setattr(ai, "pm_brief_needed", lambda cfg, day: False)
    assert asked(claude, at(WEDNESDAY, 16, 45)) == []
    assert (tmp_path / "ai" / "brief-2026-12-16-pm").read_text() == "skipped: quiet day"


def test_waiting_orders_are_reviewed_unless_claude_rests(claude, monkeypatch):
    monkeypatch.setattr(ai, "review_todo", lambda *a: ["p1"])
    assert asked(claude, at(WEDNESDAY, 11)) == ["ai review"]
    monkeypatch.setattr(ai, "resting", lambda state: True)
    assert asked(claude, at(WEDNESDAY, 11, 2)) == []


def test_no_call_when_claude_may_not_run(claude, monkeypatch):
    monkeypatch.setattr(ai, "can_run", lambda cfg: False)
    assert asked(claude, at(WEDNESDAY, 7, 15)) == []
    monkeypatch.setattr(ai, "can_run", lambda cfg: True)
    assert asked(claude, at(WEDNESDAY, 7, 20)) == ["ai brief am"]                     # the brief is not lost


def test_every_marker_of_a_checked_job_has_the_name_jobhealth_looks_for():
    from ibkr_bridge import jobhealth
    made = {(j.folder, slot) for j in jobs.ONCE if j.mark == "done" for slot in j.slots}
    assert {(folder, slot) for folder, slot, *_ in jobhealth.PROTECTION_SLOTS} <= made
