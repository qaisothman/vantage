"""The results chart reads the P&L book and gets SPY's latest day right."""
import json
import os
import time
from datetime import datetime, timezone

from ibkr_bridge import pnlbook as pb
from ibkr_bridge import resultscurve as rc

from .test_pnlbook import F

FRI_EVENING = datetime(2026, 11, 21, 1, 10, tzinfo=timezone.utc)      # Friday 20:10 New York
FRI_MIDDAY = datetime(2026, 11, 20, 17, 0, tzinfo=timezone.utc)       # Friday 12:00 New York


def _owner(ref):
    return ("app", None) if not ref else ("system", "swingdesk")


def test_daily_rows_split_realized_and_trades_by_who_bought():
    fills = [F(1, "2026-11-16T15:00:00+00:00", "BOT", 10, 100, ref="sys1"),
             F(2, "2026-11-18T15:00:00+00:00", "SLD", 10, 95, ref="sys1"),     # system -50 on Wed
             F(3, "2026-11-18T16:00:00+00:00", "BOT", 10, 96),                  # the owner's rebuy
             F(4, "2026-11-20T15:00:00+00:00", "SLD", 10, 98)]                  # the owner's +20 on Fri
    d = pb.build(fills, _owner, now=FRI_EVENING)
    by = {r["d"]: r for r in d["daily"]}
    assert by["2026-11-18"]["system"] == -50 and by["2026-11-18"]["app"] == 0
    assert by["2026-11-20"]["app"] == 20 and by["2026-11-20"]["system"] == 0
    assert by["2026-11-18"]["n"]["system"] == 1 and by["2026-11-20"]["wins"]["app"] == 1
    assert by["2026-11-19"]["system"] == 0                       # quiet weekdays are rows too
    assert d["daily"][0]["d"] == "2026-11-16"


def test_curve_uses_the_books_open_pnl_by_owner():
    daily = [dict(d="2026-11-19", system=-10, asked=0, app=0), dict(d="2026-11-20", system=0, asked=-5, app=-20)]
    c = rc.curve(daily, dict(system=7, asked=3, app=30), {"2026-11-19": 100.0, "2026-11-20": 98.0}, 10000.0,
                 datetime(2026, 11, 20).date())
    last = c["points"][-1]
    assert c["open"] == dict(system=7, yours=33)
    assert last["system"] == -3 and last["yours"] == 8 and last["total"] == 5 and last["spy"] == -200.0


def _corr(tmp_path, today, series, written_at):
    p = tmp_path / "corr" / f"closes-{today}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"SPY": series}))
    os.utime(p, (written_at.timestamp(), written_at.timestamp()))


def test_spy_after_the_close_replaces_the_morning_bar_with_the_close(tmp_path):
    morning = datetime(2026, 11, 20, 13, 0, tzinfo=timezone.utc)                 # 08:00 New York
    _corr(tmp_path, "2026-11-20", {"2026-11-19": 600.0, "2026-11-20": 606.0}, morning)
    calls = []

    def fetch(syms):
        calls.append(syms)
        return {"SPY": {"2026-11-19": 600.0, "2026-11-20": 594.0}}
    s = rc.spy_closes(tmp_path, FRI_EVENING, fetch=fetch)
    assert s["2026-11-20"] == 594.0 and s["2026-11-19"] == 600.0
    s2 = rc.spy_closes(tmp_path, FRI_EVENING, fetch=lambda syms: calls.append(syms) or {})
    assert s2["2026-11-20"] == 594.0 and len(calls) == 1                         # cached, fetched once


def test_spy_during_the_session_uses_a_fresh_live_price_only(tmp_path):
    morning = datetime(2026, 11, 20, 13, 0, tzinfo=timezone.utc)
    _corr(tmp_path, "2026-11-20", {"2026-11-19": 600.0, "2026-11-20": 606.0}, morning)
    q = tmp_path / "stream" / "quotes.json"
    q.parent.mkdir(parents=True)
    q.write_text(json.dumps({"quotes": {"SPY": {"last": 597.0}}}))
    s = rc.spy_closes(tmp_path, FRI_MIDDAY, fetch=lambda syms: {})
    assert s["2026-11-20"] == 597.0
    old = time.time() - 3600
    os.utime(q, (old, old))
    s = rc.spy_closes(tmp_path, FRI_MIDDAY, fetch=lambda syms: {})
    assert "2026-11-20" not in s and s["2026-11-19"] == 600.0                    # no stale morning bar either


def test_spy_never_trusts_the_shared_cache_for_today(tmp_path):
    """The corrisk file is rewritten when ANY symbol is fetched after the close — its time says nothing about SPY."""
    after = datetime(2026, 11, 20, 21, 30, tzinfo=timezone.utc)                  # 16:30 New York
    _corr(tmp_path, "2026-11-20", {"2026-11-19": 600.0, "2026-11-20": 606.0}, after)   # SPY bar from the morning
    s = rc.spy_closes(tmp_path, FRI_EVENING, fetch=lambda syms: {"SPY": {"2026-11-20": 594.0}})
    assert s["2026-11-20"] == 594.0


def test_spy_close_fetch_waits_for_the_final_close_and_retries_slowly(tmp_path):
    _corr(tmp_path, "2026-11-20", {"2026-11-19": 600.0}, datetime(2026, 11, 20, 13, 0, tzinfo=timezone.utc))
    calls = []

    def fetch(syms):
        calls.append(1)
        return {"SPY": {}}                                                       # Yahoo hasn't posted it yet
    just_after = datetime(2026, 11, 20, 21, 5, tzinfo=timezone.utc)              # 16:05 New York
    assert "2026-11-20" not in rc.spy_closes(tmp_path, just_after, fetch=fetch) and calls == []
    t1 = datetime(2026, 11, 20, 21, 25, tzinfo=timezone.utc)
    rc.spy_closes(tmp_path, t1, fetch=fetch)
    rc.spy_closes(tmp_path, t1.replace(minute=40), fetch=fetch)                  # 15 min later: no second try
    assert len(calls) == 1
    s = rc.spy_closes(tmp_path, t1.replace(hour=22), fetch=lambda syms: {"SPY": {"2026-11-20": 594.0}})
    assert s["2026-11-20"] == 594.0


def test_stream_widget_build_never_downloads(tmp_path):
    _corr(tmp_path, "2026-11-20", {"2026-11-19": 600.0}, datetime(2026, 11, 20, 13, 0, tzinfo=timezone.utc))
    calls = []
    from ibkr_bridge import corrisk
    old = corrisk._fetch
    corrisk._fetch = lambda syms: calls.append(syms) or {}
    try:
        s = rc.spy_closes(tmp_path / "empty", FRI_EVENING, allow_fetch=False,        # no cache at all for today
                          fetch=lambda syms: calls.append(syms) or {"SPY": {"2026-11-20": 594.0}})
        s2 = rc.spy_closes(tmp_path, FRI_EVENING, allow_fetch=False, fetch=lambda syms: calls.append(syms) or {})
    finally:
        corrisk._fetch = old
    assert s == {} and s2.get("2026-11-19") == 600.0 and "2026-11-20" not in s2 and calls == []
