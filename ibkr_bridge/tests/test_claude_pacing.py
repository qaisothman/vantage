"""Claude pacing: one Claude look per story, background events skip Claude when the day's cost target is used
or the market is closed, and check-ins are slower outside regular hours and when paced.
"""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

from ibkr_bridge import agentic, ai, newsmind, tempo
from ibkr_bridge.config import AIConfig

ET = ZoneInfo("America/New_York")


def _news(key, title, direction="bearish", tickers=("AAPL",)):
    return dict(key=key, title=title, tickers=list(tickers), source="x",
                ai=dict(material=True, direction=direction, scope="stock", urgency="now", why="a probe"))


def test_one_claude_look_per_story(tmp_path):
    store = NS(list=lambda **k: [])
    t0 = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)
    out = newsmind.process(tmp_path, [_news("a", "Apple faces a probe")], {"AAPL"}, store, t0, log=lambda *a: None)
    assert out["toClaude"] == 1
    for i, k in enumerate("bcde"):
        o = newsmind.process(tmp_path, [_news(k, f"Apple falls on the probe {k}")], {"AAPL"}, store,
                             t0 + timedelta(minutes=15 * (i + 1)), log=lambda *a: None)
        assert o["toClaude"] == 0                                  # same story, same direction: inbox only
    o = newsmind.process(tmp_path, [_news("f", "Apple cleared in the probe", "bullish")], {"AAPL"}, store,
                         t0 + timedelta(hours=2), log=lambda *a: None)
    assert o["toClaude"] == 1                                      # the story turned: Claude looks again
    o = newsmind.process(tmp_path, [_news("g", "Apple probe widens")], {"AAPL"}, store,
                         t0 + timedelta(hours=9), log=lambda *a: None)
    assert o["toClaude"] == 1                                      # window over
    q = json.loads((tmp_path / "agentic" / "queue.json").read_text())
    assert len(q) == 3 and all("story" not in x and "dir" not in x for x in q)


def test_background_events_skip_claude_when_paced(tmp_path, monkeypatch):
    cfg = NS(state_path=str(tmp_path), ai=AIConfig())
    agentic.enqueue(tmp_path, dict(title="News: Apple boosts commitments", body="...", kind="market"))
    agentic.enqueue(tmp_path, dict(title="Headlines: AAPL (3)", body="...", kind="market"))
    agentic.enqueue(tmp_path, dict(title="Tripwire: CAT below 400", body="...", kind="market", priority="high"))
    monday = datetime(2026, 11, 9, 11, 0, tzinfo=ET)
    clock = type("D", (datetime,), {"now": staticmethod(lambda tz=None: monday)})
    monkeypatch.setattr("ibkr_bridge.agentic.datetime", clock)
    assert agentic.quiet_now(cfg, monday) is None
    ai.record(tmp_path, "agentic", 15.0)
    monkeypatch.setattr(ai, "day_spend", lambda s, now=None: 15.0)
    assert "target" in agentic.quiet_now(cfg, monday)
    batch, dropped = agentic._take(tmp_path, True)
    assert [b["title"] for b in batch] == ["Tripwire: CAT below 400"]          # protection still gets Claude
    assert len(dropped) == 2
    sunday = datetime(2026, 11, 8, 13, 0, tzinfo=ET)
    monkeypatch.setattr(ai, "day_spend", lambda s, now=None: 0.0)
    assert "closed" in agentic.quiet_now(cfg, sunday)


def test_day_target_weekday_and_weekend():
    cfg = NS(ai=AIConfig())
    assert ai.day_target(cfg, datetime(2026, 11, 9, 10, tzinfo=ET)) == 5.0   # the default weekday target
    assert ai.day_target(cfg, datetime(2026, 11, 8, 10, tzinfo=ET)) == 2.0


def test_check_in_cadence(tmp_path, monkeypatch):
    assert tempo.cadence_min("active", "regular") == 45
    assert tempo.cadence_min("active", "pre") is None            # pre-market = one look at 08:50
    assert tempo.cadence_min("active", "after") == 90
    assert tempo.cadence_min("stressed", "after") == 30
    assert tempo.cadence_min("storm", "regular") == 5
    assert tempo.cadence_min("active", "regular", paced=True) == 90
    pre = datetime(2026, 11, 9, 16, 30, tzinfo=ET)
    tempo._save(tmp_path, {"key": tempo.session_key(pre), "level": "active", "phase": "after"})
    tempo.mark_checkin(tmp_path, pre)
    assert tempo.checkin_due(tmp_path, pre + timedelta(minutes=35)) is None
    assert tempo.checkin_due(tmp_path, pre + timedelta(minutes=91))
