"""Scan now: one full run of the swing desk on demand, at most every GAP_MIN minutes."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

from ibkr_bridge import scan

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 17, 10, 0, tzinfo=ET)


def cfg(tmp_path):
    return NS(state_path=tmp_path)


def test_a_scan_starts_once_and_the_next_waits_twenty_minutes(tmp_path):
    started = []
    st, msg = scan.start(cfg(tmp_path), "r1", now=NOW, spawn=lambda s, rid: started.append(rid))
    assert st == "pending" and started == ["r1"] and "a few minutes" in msg
    st, msg = scan.start(cfg(tmp_path), "r2", now=NOW + timedelta(minutes=5), spawn=lambda s, rid: started.append(rid))
    assert st == "done" and started == ["r1"] and "Next scan in 15 min" in msg
    st, _ = scan.start(cfg(tmp_path), "r3", now=NOW + timedelta(minutes=21), spawn=lambda s, rid: started.append(rid))
    assert st == "pending" and started == ["r1", "r3"]


def test_a_scheduled_desk_run_counts_and_a_one_name_look_does_not(tmp_path):
    (tmp_path / "swingdesk").mkdir()
    at = (NOW - timedelta(minutes=8)).astimezone(timezone.utc).isoformat()
    (tmp_path / "swingdesk" / "plans.json").write_text(json.dumps(dict(plans={}, runs=[
        dict(at=at, slot="am", only=None), dict(at=(NOW - timedelta(minutes=1)).isoformat(), slot="quick", only="MSFT")])))
    assert round(scan.last_full_run_min(tmp_path, NOW)) == 8
    assert scan.start(cfg(tmp_path), "r", now=NOW, spawn=lambda *a: None)[0] == "done"


def test_a_switched_off_desk_does_not_scan(tmp_path):
    from ibkr_bridge import sysctl
    sysctl.set_switch(tmp_path, "swingdesk", False, by="Owner (test)")
    st, msg = scan.start(cfg(tmp_path), "r", now=NOW, spawn=lambda *a: (_ for _ in ()).throw(AssertionError("no")))
    assert st == "done" and "switched off" in msg


def test_the_scan_answers_the_request_and_says_when_it_found_nothing(tmp_path):
    done, alerts = [], []
    rem = NS(request_done=lambda rid, st, msg, pid: done.append((rid, st, msg)),
             alert=lambda *a, **k: alerts.append((a, k)))

    def scan_with(result, rid):
        return scan.run(cfg(tmp_path), rem, rid=rid, run_job=lambda *a, **k: result)
    msg = scan_with("2 new (MSFT B, JPM B), 1 updates", "r1")
    assert done == [("r1", "done", msg)] and "2 new plans: MSFT B, JPM B" in msg and not alerts
    msg = scan_with("0 new (none), 0 updates", "r2")
    assert "no new setup" in msg and len(alerts) == 1 and alerts[0][1]["push"] is False
    msg = scan_with("the market filter allows no new buys", "r3")
    assert done[-1][1] == "done" and "allows no new buys" in msg and len(alerts) == 2
    for result in ("Claude failed: timeout", "no history for the market filter", "a desk run is going already"):
        msg = scan_with(result, "r4")
        assert done[-1][1] == "error" and "didn't finish" in msg and len(alerts) == 2


def test_the_scan_calls_the_desk_with_arguments_it_takes(tmp_path):
    """No stand-in for run_job here: a switched-off desk returns before it reads any price."""
    from ibkr_bridge import sysctl
    sysctl.set_switch(tmp_path, "swingdesk", False, by="Owner (test)")
    assert "switched off" in scan.run(cfg(tmp_path), None, log=lambda *_: None)


def test_the_app_request_starts_one_scan_and_waits_for_its_answer(tmp_path, monkeypatch):
    from ibkr_bridge import live
    started, done = [], []
    monkeypatch.setattr(scan, "_spawn", lambda s, rid: started.append(rid))
    rem = NS(requests_pending=lambda: [dict(id="q1", kind="scan")], request_done=lambda *a: done.append(a))
    br = NS(cfg=NS(state_path=tmp_path))
    live.process_requests(br, rem)
    live.process_requests(br, rem)                               # the next loop: still pending, not started again
    assert started == ["q1"] and done == []                      # the scan process answers it itself
    rem.requests_pending = lambda: [dict(id="q2", kind="scan")]
    live.process_requests(br, rem)                               # a second tap within 20 min: answered at once
    assert started == ["q1"] and done and done[0][0] == "q2" and "Next scan in" in done[0][2]


def test_a_tap_while_the_desk_runs_starts_nothing(tmp_path):
    import fcntl
    (tmp_path / "swingdesk").mkdir()
    lk = open(tmp_path / "swingdesk" / "run.lock", "w")
    fcntl.flock(lk, fcntl.LOCK_EX)
    try:
        st, msg = scan.start(cfg(tmp_path), "r", now=NOW, spawn=lambda *a: (_ for _ in ()).throw(AssertionError()))
        assert st == "done" and "busy right now" in msg
    finally:
        lk.close()


def test_a_scan_that_died_is_answered_after_25_minutes(tmp_path, monkeypatch):
    import os
    import time as _t
    from ibkr_bridge import live
    done = []
    monkeypatch.setattr(scan, "_spawn", lambda s, rid: None)
    rem = NS(requests_pending=lambda: [dict(id="q1", kind="scan")], request_done=lambda *a: done.append(a))
    br = NS(cfg=NS(state_path=tmp_path))
    live.process_requests(br, rem)
    mark = tmp_path / "swingdesk" / "scanning" / "q1"
    assert mark.exists() and not done
    old = _t.time() - 26 * 60
    os.utime(mark, (old, old))
    live.process_requests(br, rem)
    assert done and done[0][1] == "error" and "tap Scan now again" in done[0][2] and not mark.exists()


def test_the_command_line_knows_scannow_and_every_command_name_is_unique():
    """Two sub-commands with one name would break every CLI call."""
    import argparse
    import inspect
    from ibkr_bridge import cli
    names = []
    real = argparse._SubParsersAction.add_parser

    def spy(self, name, **kw):
        names.append(name)
        return real(self, name, **kw)
    argparse._SubParsersAction.add_parser = spy
    try:
        try:
            cli.main(["scannow", "--help"])
        except SystemExit as e:
            assert e.code == 0
    finally:
        argparse._SubParsersAction.add_parser = real
    assert "scannow" in names and len(names) == len(set(names)), [n for n in names if names.count(n) > 1]
    assert '"scannow", "--rid"' in inspect.getsource(scan._spawn)
