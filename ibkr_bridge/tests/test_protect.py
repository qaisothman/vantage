"""Protection in its own process (protect.py), the shared-client lock and one approval at a time."""
import json
import subprocess
import sys
import textwrap
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ibkr_bridge import locks, protect
from ibkr_bridge.broker import FakeBroker
from ibkr_bridge.config import Config
from ibkr_bridge.models import AccountState, Position
from ibkr_bridge.service import Bridge
from ibkr_bridge.store import Store

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 10, 12, 10, 0, tzinfo=ET)
BUY = dict(type="stock_buy", symbol="MSFT", qty=5, limit=100, stop=95, rationale="a close above the 20-day high")
ROOT = Path(__file__).resolve().parents[2]


def _hold(path: Path, seconds: float = 3.0):
    """Another process holds the lock for a while (as the protect process does)."""
    code = textwrap.dedent(f"""
        import fcntl, os, sys, time
        fd = os.open({str(path)!r}, os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX)
        print("held", flush=True)
        time.sleep({seconds})
    """)
    path.parent.mkdir(parents=True, exist_ok=True)
    pr = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert pr.stdout.readline().strip() == "held"
    return pr


def test_locks_are_reentrant_and_exclusive_across_processes(tmp_path):
    p = locks.protect_lock(tmp_path)
    a = locks.acquire(p)
    b = locks.acquire(p)                    # same process: counts
    assert a and b
    locks.release(b)
    locks.release(a)
    pr = _hold(p, 2.0)
    try:
        assert locks.acquire(p, wait=0) is None
        assert locks.held_elsewhere(p)
        t = locks.acquire(p, wait=5)        # waits until the other process lets go
        assert t is not None
        locks.release(t)
    finally:
        pr.wait()


def test_watcher_takes_protection_only_when_protect_is_down(tmp_path):
    tok = protect.claim(tmp_path)            # nobody else: the watcher runs protection itself
    assert tok is not None
    protect.release(tok)
    pr = _hold(locks.protect_lock(tmp_path), 2.5)
    try:
        assert protect.claim(tmp_path) is None   # protect alive -> the watcher skips taps, stops, guard
    finally:
        pr.wait()
    tok = protect.claim(tmp_path)            # protect died -> the kernel freed the lock -> watcher takes over
    assert tok is not None
    protect.release(tok)


def test_one_approval_at_a_time(tmp_path, monkeypatch):
    fake = FakeBroker(AccountState("DU1", 50_000, 50_000, 50_000, [Position("AAPL", "STK", 10, 90, 100)]))
    b = Bridge(Config(state_dir=str(tmp_path)), Store(tmp_path / "t.db"), lambda ro: fake)
    p = b.propose(BUY, now=NOW)
    pr = _hold(locks.approve_lock(tmp_path, p["id"]), 2.0)
    real = locks.acquire
    monkeypatch.setattr(locks, "acquire", lambda path, wait=0.0, **k: real(path, wait=min(wait, 0.3), **k))
    try:
        with pytest.raises(ValueError, match="another Vantage process"):
            b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")
        assert p["id"] not in fake.orders
    finally:
        pr.wait()
    r = b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")
    assert r["status"] == "submitted"
    with pytest.raises(ValueError, match="only 'proposed'"):    # the second sender sees it's gone already
        b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")


def test_client_id_shared_by_watcher_and_protect(monkeypatch):
    from ibkr_bridge.broker import _client_id
    monkeypatch.setattr(sys, "argv", ["x", "remote", "watch"])
    assert _client_id(10) == 10
    monkeypatch.setattr(sys, "argv", ["x", "protectd"])
    assert _client_id(10) == 10
    monkeypatch.setattr(sys, "argv", ["x", "protect", "--dry"])    # any other command: its own id
    assert _client_id(10) != 10


def test_status_and_jobhealth(tmp_path):
    from ibkr_bridge.jobhealth import protect_check
    assert protect_check(tmp_path, NOW) is None                  # never deployed: nothing to say
    now = datetime(2026, 11, 7, 12, 0, tzinfo=ET)               # a Saturday: no market guard expected
    (tmp_path / protect.HEARTBEAT).write_text(json.dumps(dict(ts=now.timestamp(), at="x", tick=5)))
    assert protect_check(tmp_path, now) is None
    (tmp_path / protect.HEARTBEAT).write_text(json.dumps(dict(ts=now.timestamp() - 600, at="x", tick=5)))
    assert "protect process" in protect_check(tmp_path, now)
    (tmp_path / protect.HEARTBEAT).write_text(json.dumps(dict(ts=time.time() - 600, at="x", tick=5)))
    st = protect.status(tmp_path)
    assert st["running"] is False and st["heartbeatAgeS"] >= 590


def test_guard_pass_runs_without_the_watcher(tmp_path, monkeypatch):
    """A guard watch that dies takes down neither the crash protocol nor the price alerts."""
    from ibkr_bridge import agent, crash, guard
    calls = []
    monkeypatch.setattr(guard, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bad row")))
    monkeypatch.setattr(crash, "run", lambda *a, **k: calls.append("crash") or {})
    monkeypatch.setattr(guard, "fetch_quotes", lambda syms, state=None: {})
    monkeypatch.setattr(agent, "check_alerts", lambda *a, **k: calls.append("alerts"))

    class R:
        def alert(self, *a, **k):
            calls.append("alert")

        def publish(self, *a, **k):
            calls.append("publish")
    fake = FakeBroker(AccountState("DU1", 50_000, 50_000, 50_000, []))
    b = Bridge(Config(state_dir=str(tmp_path)), Store(tmp_path / "t.db"), lambda ro: fake)
    protect.guard_pass(b, R(), NOW, log=lambda m: None)
    assert "crash" in calls and "alerts" in calls and "alert" in calls    # one "Guard failing" push


def test_jobhealth_sees_a_guard_that_stopped(tmp_path):
    from ibkr_bridge.jobhealth import protect_check
    now = datetime(2026, 11, 6, 10, 30, tzinfo=ET)            # a Friday, regular hours
    hb = dict(ts=now.timestamp(), at=now.isoformat(), tick=5,
              guardAt=datetime(2026, 11, 6, 10, 28, tzinfo=ET).isoformat(), errors=[])
    (tmp_path / protect.HEARTBEAT).write_text(json.dumps(hb))
    assert protect_check(tmp_path, now) is None
    hb["guardAt"] = datetime(2026, 11, 6, 10, 5, tzinfo=ET).isoformat()
    (tmp_path / protect.HEARTBEAT).write_text(json.dumps(hb))
    assert "market guard" in protect_check(tmp_path, now)
    hb["guardAt"] = datetime(2026, 11, 6, 10, 29, tzinfo=ET).isoformat()
    hb["errors"] = ["09:50 10:27:00 guard skipped: boom", "10:27 10:27:00 crash protocol skipped: boom"]
    (tmp_path / protect.HEARTBEAT).write_text(json.dumps(hb))
    assert "crash protocol skipped" in protect_check(tmp_path, now)


def test_urgent_requests_split_between_protect_and_watcher(tmp_path, monkeypatch):
    from ibkr_bridge import live

    class R:
        def __init__(self):
            self.done = []

        def requests_pending(self):
            return [dict(id="a", kind="pause", symbol="ALL", amount_usd=None),
                    dict(id="b", kind="analyze", symbol="MSFT")]          # not urgent: the watcher's job

        def request_done(self, rid, status, msg, pid):
            self.done.append(rid)

    fake = FakeBroker(AccountState("DU1", 50_000, 50_000, 50_000, []))
    b = Bridge(Config(state_dir=str(tmp_path)), Store(tmp_path / "t.db"), lambda ro: fake)
    r = R()
    live.process_requests(b, r, now=NOW, only=live.URGENT_KINDS)
    assert r.done == ["a"]                       # protect: the kill switch only
    r2 = R()
    monkeypatch.setattr("ibkr_bridge.analysis_run.request", lambda cfg, remote, sym: f"{sym}: ready")
    live.process_requests(b, r2, now=NOW, skip=live.URGENT_KINDS)
    assert r2.done == ["b"]                      # watcher leaves the urgent ones to protect
