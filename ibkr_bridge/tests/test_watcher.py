"""One pass of the watcher (remote.Watcher): what it does, how often, and what a failure may not stop."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

from ibkr_bridge import live, protect, remote as rm
from ibkr_bridge.broker import FakeBroker
from ibkr_bridge.config import Config
from ibkr_bridge.models import AccountState
from ibkr_bridge.service import Bridge
from ibkr_bridge.store import ET, Store

OPEN = datetime(2026, 12, 16, 11, 0, tzinfo=ET)          # a Wednesday
NIGHT = datetime(2026, 12, 16, 2, 0, tzinfo=ET)


class App:
    def __init__(self):
        self.synced, self.split = [], None

    def sync(self, rows):
        self.synced.append(rows)

    def sleeve_targets(self):
        return self.split

    def requests_pending(self):
        return []


@pytest.fixture
def w(tmp_path, monkeypatch):
    """A watcher whose slow parts only write down that they ran, with a clock the test moves."""
    paper = FakeBroker(AccountState("DU1", 100_000, 100_000, 100_000, []))
    bridge = Bridge(Config(state_dir=str(tmp_path)), Store(tmp_path / "t.db"), lambda ro: paper)
    w = rm.Watcher(bridge, App(), log=lambda *a, **k: None)
    w.ran, w.clock = [], 1_000_000.0
    monkeypatch.setattr(rm, "_time", NS(time=lambda: w.clock, sleep=lambda s: None))
    note = lambda name: lambda *a, **k: w.ran.append(name)  # noqa: E731
    monkeypatch.setattr(bridge, "refresh", note("read"))
    monkeypatch.setattr(rm, "live_holdings", note("holdings"))
    monkeypatch.setattr(rm, "_publish_sleeves", note("split"))
    monkeypatch.setattr(rm, "publish_docs", lambda *a, do_sync, **k: w.ran.append(f"pages sync={do_sync}"))
    monkeypatch.setattr(protect, "taps_pass", note("taps"))
    monkeypatch.setattr(protect, "guard_pass", note("guard"))
    monkeypatch.setattr(protect, "fast_pass", note("fast"))
    for part in ("digest", "ship", "quotes", "close_of_day", "earnings_tonight"):
        monkeypatch.setattr(w, part, note(part))
    w.jobs = NS(tick=note("jobs"))
    return w


def test_the_accounts_are_read_every_five_minutes_in_a_session_and_rarely_outside(w):
    for now, every in ((OPEN, rm.REFRESH_S), (NIGHT.replace(day=19), rm.REFRESH_IDLE_S)):
        w.refreshed = 0.0
        w.refresh(now)
        assert w.ran.count("read") == 1
        w.clock += every
        w.refresh(now)
        assert w.ran.count("read") == 1
        w.clock += 1
        w.refresh(now)
        assert w.ran.count("read") == 2
        w.ran.clear()


def test_a_fill_at_ibkr_is_read_at_once(w, monkeypatch):
    w.refresh(OPEN)
    monkeypatch.setattr(rm, "_positions_event", lambda state: w.clock)
    w.refresh(OPEN)
    w.refresh(OPEN)
    assert w.ran.count("read") == 2


def test_the_pages_are_written_from_the_last_snapshot_when_the_gateway_is_down(w, monkeypatch):
    monkeypatch.setattr(w.bridge, "refresh", lambda now: 1 / 0)
    w.refresh(OPEN)
    assert w.ran == ["pages sync=False"]


def test_the_watcher_protects_only_while_the_protect_process_is_down(w, monkeypatch):
    w.tick(OPEN)
    assert [x for x in w.ran if x in ("taps", "guard", "fast")] == ["taps", "guard", "fast"]
    w.ran.clear()
    monkeypatch.setattr(protect, "claim", lambda state, wait=0: None)
    w.tick(OPEN)
    assert not {"taps", "guard", "fast"} & set(w.ran) and "jobs" in w.ran


def test_the_lock_is_free_again_after_a_pass(w, tmp_path):
    w.tick(OPEN)
    token = protect.claim(tmp_path, wait=0)
    assert token is not None
    protect.release(token)


def test_one_part_that_fails_does_not_stop_the_others(w, monkeypatch, tmp_path):
    monkeypatch.setattr(w, "digest", lambda now: 1 / 0)
    monkeypatch.setattr(protect, "taps_pass", lambda *a: 1 / 0)
    w.tick(OPEN)
    assert {"jobs", "ship", "read", "earnings_tonight"} <= set(w.ran)
    assert (tmp_path / "watch_heartbeat").read_text() == OPEN.isoformat(timespec="seconds")
    assert "digest" not in w.ran and "summary" in (tmp_path / "watch_errors.json").read_text()


def test_a_new_split_from_the_app_reaches_the_page_within_a_minute(w):
    w.account_split(OPEN)
    w.remote.split = dict(long=0.6, cash=0.4)
    w.account_split(OPEN)
    assert w.ran == []
    w.clock += rm.SPLIT_S + 1
    w.account_split(OPEN)
    w.clock += rm.SPLIT_S + 1
    w.account_split(OPEN)
    assert w.ran == ["split"]


def test_orders_go_to_the_app_only_when_something_changed(w):
    now = datetime.now(timezone.utc)
    w.orders(now)
    w.orders(now)
    assert len(w.remote.synced) == 1
    w.bridge.store.add(dict(type="stock_buy", symbol="MSFT", qty=1, limit=480, stop=470), [])
    w.orders(now)
    assert len(w.remote.synced) == 2


def test_the_watcher_leaves_the_urgent_requests_to_protect(w, monkeypatch):
    seen = []
    monkeypatch.setattr(live, "process_requests", lambda *a, now, skip: seen.append(skip) or [])
    w.requests(OPEN)
    assert seen == [live.URGENT_KINDS]


def test_a_changed_setting_ends_the_process(w, tmp_path):
    assert w.fingerprint() == w.started
    (tmp_path / "overrides.json").write_text(json.dumps({}))
    assert w.fingerprint() != w.started
    w.run()                                              # returns: the container starts it again on the new code
    assert w.ran == []
