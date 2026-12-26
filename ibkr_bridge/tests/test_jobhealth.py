"""Silent failures: stale jobs by schedule, a frozen watcher, data sanity, one push per new problem + all clear."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from ibkr_bridge import jobhealth
from ibkr_bridge.store import ET

# a Thursday, 11:00 New York
NOW = datetime(2026, 10, 29, 11, 0, tzinfo=ET).astimezone(timezone.utc)


def _iso(minutes_ago, at=None):
    return ((at or NOW) - timedelta(minutes=minutes_ago)).isoformat()


def _fresh(at=None):
    ages = {k: _iso(2, at) for k, *_ in jobhealth.CONTINUOUS}
    ages.update({k: _iso(5, at) for k, *_ in jobhealth.DAILY})
    ages["evaluation"] = _iso(60 * 24 * 5, at)
    return ages


def test_all_fresh_is_ok():
    rows, problems = jobhealth.jobs(_fresh(), NOW)
    assert problems == [] and any(r["kind"] == "pulse" for r in rows)


def test_stale_and_missed():
    ages = _fresh()
    ages["pulse"] = _iso(45)                                   # every 3 min normally
    ages["events"] = (NOW - timedelta(days=1)).isoformat()      # didn't run this morning
    ages.pop("news")
    keys = {p["key"] for p in jobhealth.jobs(ages, NOW)[1]}
    assert keys == {"stale:pulse", "missed:events", "missed:news"}


def test_outside_hours_not_checked():
    sat = datetime(2026, 10, 31, 11, 0, tzinfo=ET).astimezone(timezone.utc)
    rows, problems = jobhealth.jobs({"evaluation": sat.isoformat(), "scorecard": sat.isoformat()}, sat)
    assert problems == [] and {r["kind"] for r in rows} == {"evaluation"}


class _Remote:
    def __init__(self):
        self.alerts, self.docs = [], {}

    def alert(self, title, body, *a, **k):
        self.alerts.append(title)

    def publish(self, kind, doc):
        self.docs[kind] = doc


def test_frozen_watcher_restart_once_and_pushes(tmp_path):
    cfg = SimpleNamespace(state_path=tmp_path, ai=SimpleNamespace(monthly_usd=100))
    (tmp_path / "watch_heartbeat").write_text(_iso(40))
    rm = _Remote()
    out = jobhealth.run(cfg, rm, None, NOW, ages=_fresh(), log=lambda m: None)
    assert out["restart"] and rm.alerts and "watcher" in rm.alerts[0] and rm.docs["health"]["ok"] is False
    t2, t3 = NOW + timedelta(minutes=10), NOW + timedelta(minutes=20)
    out2 = jobhealth.run(cfg, rm, None, t2, ages=_fresh(t2), log=lambda m: None)
    assert not out2["restart"] and len(rm.alerts) == 1          # same problem: no second push, no second restart
    (tmp_path / "watch_heartbeat").write_text((NOW + timedelta(minutes=19)).isoformat())
    jobhealth.run(cfg, rm, None, t3, ages=_fresh(t3), log=lambda m: None)
    assert rm.alerts[-1] == "System check: all clear"


def test_scorecard_survives_unknown_strategy():
    from ibkr_bridge.scorecard import label_of
    assert label_of("reentry") and label_of("brand_new_thing") == "Brand new thing" and label_of(None) == "Other"


def test_a_resting_stop_is_never_lowered():
    from ibkr_bridge import stops
    # cost 95, price 100, resting stop 97, ATR 5: the one-range rule alone would move the stop down to 95
    r = stops.position_stop("CAT", 95.0, 100.0, 10, 50000, 5.0, current=97.0)
    assert r["action"] == "ok" and r["stop"] == 97.0
    r2 = stops.position_stop("CAT", 95.0, 100.0, 10, 50000, 5.0, current=None)
    assert r2["stop"] < 97.0                       # without a resting stop the room rule still applies


def at(d, h, m=0):
    return datetime(2026, *d, h, m, tzinfo=ET).astimezone(timezone.utc)


OLD = {k: "2026-11-20T12:00:00+00:00" for k, *_ in jobhealth.CONTINUOUS}


def stale(now):
    return {p["key"] for p in jobhealth.jobs(dict(OLD, evaluation=now.isoformat()), now)[1] if p["key"].startswith("stale:")}


import pytest  # noqa: E402


@pytest.mark.parametrize("h", [0, 8, 9, 11, 15, 17, 19])
def test_a_holiday_wakes_nobody(h):
    assert stale(at((11, 26), h, 20)) == set()        # Thanksgiving
    assert stale(at((12, 25), h, 20)) == set()        # Christmas


@pytest.mark.parametrize("hm,kinds", [((11, 0), {"pulse", "regime", "analysis", "account_live", "sleeves"}),
                                      ((13, 25), set()), ((15, 30), set())])
def test_a_half_day_ends_with_its_close(hm, kinds):
    got = stale(at((11, 27), *hm))
    assert {f"stale:{k}" for k in kinds} <= got
    if not kinds:
        assert got <= {"stale:headlines", "stale:global"}
    assert "stale:pulse" in stale(at((11, 27), 13, 10)) and "stale:sleeves" not in stale(at((11, 27), 13, 1))


@pytest.mark.parametrize("d,hm,on", [((11, 27), (16, 30), True), ((11, 27), (17, 30), False), ((11, 26), (19, 0), False),
                                     ((11, 26), (20, 10), False), ((11, 26), (20, 40), True), ((11, 29), (18, 10), False),
                                     ((11, 29), (18, 40), True), ((11, 28), (12, 0), False), ((12, 2), (3, 0), True),
                                     ((12, 4), (20, 5), False)])
def test_around_the_clock_is_checked_when_it_runs(d, hm, on):
    assert ("stale:global" in stale(at(d, *hm))) is on


def test_after_the_close_only_the_longer_jobs_are_checked():
    now = at((12, 2), 16, 10)
    assert {"stale:pulse", "stale:regime", "stale:headlines"} <= stale(now) and "stale:sleeves" not in stale(now)


def _checks(tmp_path, now):
    import os
    (tmp_path / "stream").mkdir(exist_ok=True)
    (tmp_path / "stream" / "quotes.json").write_text(json.dumps({"ts": 0}))
    (tmp_path / "stopaudit").mkdir(exist_ok=True)
    (tmp_path / "x.json").write_text("{}")
    made = at((11, 25), 18).timestamp()
    os.utime(tmp_path / "x.json", (made, made))
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({"all_positions": [
        dict(symbol=s, sec_type="STK", qty=1, market_price=0) for s in ("KO", "PG")]}))
    ps = [dict(id=f"p{k}", intent=dict(account="live", type="stock_buy", symbol=f"S{k}", meta={}),
               created_at=(now - timedelta(hours=2)).isoformat()) for k in range(2)]
    store = SimpleNamespace(list=lambda **k: ps)
    return dict(stream=jobhealth.stream_check(tmp_path, now),
                prices=jobhealth.live_prices(tmp_path, now), slots=jobhealth.protection_slots(tmp_path, now),
                reviews=jobhealth.unreviewed(tmp_path, store, now), eod=jobhealth.stale_file(tmp_path, "x.json", "x", now))


def test_the_single_checks_know_holidays_too(tmp_path):
    assert {k for k, v in _checks(tmp_path, at((11, 26), 12)).items() if v} == set()
    day = _checks(tmp_path, at((12, 2), 12))
    assert all(day.values()), day
    half = _checks(tmp_path, at((11, 27), 14))                                   # after the 13:00 close
    assert not half["stream"] and not half["prices"] and half["slots"]
    assert not half["eod"]                                                       # the last close was Wednesday's


def test_orders_only_the_owner_decides_are_not_waiting_for_a_review(tmp_path):
    now = at((12, 2), 12)
    ps = lambda m: SimpleNamespace(list=lambda **k: [dict(id=f"p{i}", intent=dict(account="live", type="stock_buy",
         symbol=f"S{i}", meta=m), created_at=(now - timedelta(hours=2)).isoformat()) for i in range(2)])
    assert jobhealth.unreviewed(tmp_path, ps({}), now) and not jobhealth.unreviewed(tmp_path, ps({"needs_tap": True}), now)


def test_a_look_that_never_reached_claude_is_no_review(tmp_path):
    now = at((12, 2), 12)
    store = SimpleNamespace(list=lambda **k: [dict(id=f"p{i}", intent=dict(account="live", type="stock_buy", symbol=f"S{i}",
                            meta={}), created_at=(now - timedelta(hours=2)).isoformat()) for i in range(2)])
    (tmp_path / "ai").mkdir()
    w = lambda **k: (tmp_path / "ai" / "reviews.json").write_text(json.dumps(
        {f"p{i}": dict(symbol=f"S{i}", at=now.isoformat(), **k) for i in range(2)}))
    w(verdict=None, unreached=True)
    assert jobhealth.unreviewed(tmp_path, store, now)
    w(verdict="ok")
    assert not jobhealth.unreviewed(tmp_path, store, now)


# ---- the weekly Supabase database copy (deploy/dbcopy.sh writes .state/dbcopy/last.json)
def _dbcopy(tmp_path, **d):
    p = tmp_path / "dbcopy"
    p.mkdir(parents=True, exist_ok=True)
    (p / "last.json").write_text(json.dumps(d))


def test_dbcopy_never_run_says_nothing(tmp_path):
    assert jobhealth.dbcopy_check(tmp_path, NOW) is None


def test_dbcopy_recent_good_copy_is_quiet(tmp_path):
    _dbcopy(tmp_path, ok=True, okAt=(NOW - timedelta(days=6)).isoformat(), why="copy made and test-restored")
    assert jobhealth.dbcopy_check(tmp_path, NOW) is None


def test_dbcopy_failure_is_reported_with_its_reason(tmp_path):
    _dbcopy(tmp_path, ok=False, why="roles dump didn't work (wrong password?)",
            okAt=(NOW - timedelta(days=1)).isoformat())
    msg = jobhealth.dbcopy_check(tmp_path, NOW)
    assert msg and "failed" in msg and "wrong password" in msg and "dbcopy.log" in msg


def test_dbcopy_not_set_up_is_reported(tmp_path):
    _dbcopy(tmp_path, ok=False, why="not set up yet: run ~/vantage/set-db-url.sh on the server", okAt=None)
    assert "set-db-url.sh" in jobhealth.dbcopy_check(tmp_path, NOW)


def test_dbcopy_late_copy_is_reported(tmp_path):
    _dbcopy(tmp_path, ok=True, okAt=(NOW - timedelta(days=9)).isoformat())
    msg = jobhealth.dbcopy_check(tmp_path, NOW)
    assert msg and "hasn't made a copy" in msg
    _dbcopy(tmp_path, ok=True, okAt=(NOW - timedelta(days=8, hours=11)).isoformat())
    assert jobhealth.dbcopy_check(tmp_path, NOW) is None        # within the half day of slack


def test_dbcopy_naive_time_and_bad_file(tmp_path):
    _dbcopy(tmp_path, ok=True, okAt=(NOW - timedelta(days=10)).replace(tzinfo=None).isoformat())
    assert "hasn't made a copy" in jobhealth.dbcopy_check(tmp_path, NOW)
    _dbcopy(tmp_path, ok=True, okAt="not a time")
    assert "no good copy" in jobhealth.dbcopy_check(tmp_path, NOW)
    (tmp_path / "dbcopy" / "last.json").write_text("{torn")
    assert "can't be read" in jobhealth.dbcopy_check(tmp_path, NOW)


def test_dbcopy_problem_reaches_the_system_check(tmp_path):
    _dbcopy(tmp_path, ok=False, why="schema dump didn't work", okAt=None)
    cfg = SimpleNamespace(state_path=str(tmp_path))
    out = jobhealth.run(cfg, ages=_fresh(), now=NOW, log=lambda *a: None, quiet=True)
    keys = [p["key"] for p in out.get("problems", [])]
    assert "backup:db" in keys
