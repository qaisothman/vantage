"""A hard daily Claude budget for the alert dispatcher and the timed check-ins: only emergencies wake Claude past it."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace

from ibkr_bridge import agentic, ai, tempo
from ibkr_bridge.config import AIConfig

NOW = datetime(2026, 11, 17, 15, 0, tzinfo=timezone.utc)      # Tue 10:00 New York


def _cfg(tmp_path, **kw):
    return SimpleNamespace(state_path=tmp_path, ai=AIConfig(**kw))


def _spent(tmp_path, usd):
    (tmp_path / "ai").mkdir(exist_ok=True)
    (tmp_path / "ai" / "usage.json").write_text(json.dumps({"month": datetime.now(ai.ET).strftime("%Y-%m"), "usd": usd,
                                                             "days": {"2026-11-17": usd}}))


def test_the_default_budget():
    a = AIConfig()
    assert a.day_target_usd == 5.0 and a.monthly_usd == 100.0 and a.weekend_day_usd == 2.0 and a.dispatch_max_day == 20


def test_past_the_budget_only_emergencies_wake_claude(tmp_path):
    cfg = _cfg(tmp_path)
    news = {"title": "News: AAPL probe", "body": "you hold AAPL", "kind": "market"}
    _spent(tmp_path, 4.9)
    assert agentic.over_budget(cfg, tmp_path, [news], NOW) is None
    _spent(tmp_path, 5.0)
    assert "budget" in agentic.over_budget(cfg, tmp_path, [news], NOW)
    for e in ({"title": "Guard", "body": "x", "kind": "guard", "priority": "high"},
              {"title": "CAT stop gapped", "body": "selling now", "kind": "exits"},
              {"title": "Crash protocol", "body": "SPY -3%", "kind": "market"}):
        assert agentic.over_budget(cfg, tmp_path, [news, e], NOW) is None


def test_the_daily_run_cap(tmp_path):
    cfg = _cfg(tmp_path, dispatch_max_day=2)
    ev = {"title": "Tripwire: SPY below 700", "body": "x"}
    assert agentic.over_budget(cfg, tmp_path, [ev], NOW) is None
    agentic.note_run(tmp_path, [ev], NOW)
    agentic.note_run(tmp_path, [ev], NOW)
    assert agentic.runs_today(tmp_path, NOW) == 2
    assert "2 Claude runs" in agentic.over_budget(cfg, tmp_path, [ev], NOW)
    assert agentic.runs_today(tmp_path, datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)) == 0


def test_no_timed_check_in_past_the_budget_unless_storm(tmp_path, monkeypatch):
    monkeypatch.setattr(tempo, "_paced", lambda s, n: True)
    monkeypatch.setattr(tempo, "current", lambda s: {"level": "active", "key": tempo.session_key(NOW)})
    assert tempo.checkin_due(tmp_path, NOW) is None
    monkeypatch.setattr(tempo, "current", lambda s: {"level": "storm", "key": tempo.session_key(NOW)})
    assert tempo.checkin_due(tmp_path, NOW) is not None


def test_dispatch_sends_plain_pushes_without_claude_past_the_budget(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _spent(tmp_path, 19.0)
    monkeypatch.setattr(ai, "day_spend", lambda s, n=None: 19.0)
    (tmp_path / "agentic").mkdir()
    (tmp_path / "agentic" / "queue.json").write_text(json.dumps([
        {"title": "Tripwire: SPY below 700", "body": "x", "at": "2026-11-17T14:00:00+00:00"}]))
    from ibkr_bridge import agent
    monkeypatch.setattr(agent, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("Claude ran")))
    sent = []
    monkeypatch.setattr(agentic, "_plain", lambda remote, batch, why: sent.append(why))
    r = agentic.dispatch(SimpleNamespace(cfg=cfg), object(), log=lambda *a: None)
    assert r.get("plain") and "budget" in sent[0]


def test_checkins_and_headlines_with_alarm_words_are_not_emergencies(tmp_path):
    assert agentic.emergency({"title": "Check-in (tempo STORM) every 5 min", "body": "look at the book"})
    assert not agentic.emergency({"title": "Check-in (tempo ACTIVE)", "body": "x"})
    assert not agentic.emergency({"title": "News: KO short squeeze", "body": "margins", "kind": "market"})
    assert not agentic.emergency({"title": "Tripwire: SPY below 700", "body": "crash fears"})
    assert not agentic.emergency({"title": "MSFT earnings", "body": "short interest rising", "kind": "market"})
    assert agentic.emergency({"title": "Guard", "body": "no stop on CAT", "kind": "guard"})


def test_past_the_cap_background_stays_silent_and_checkins_stop(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, dispatch_max_day=1)
    agentic.note_run(tmp_path, [{"title": "x"}])
    (tmp_path / "agentic" / "queue.json").write_text(json.dumps([
        {"title": "Tripwire: SPY below 700", "body": "x", "at": "2026-11-17T14:00:00+00:00"},
        {"title": "Check-in (tempo ACTIVE)", "body": "x", "at": "2026-11-17T14:00:00+00:00"}]))
    from ibkr_bridge import agent
    monkeypatch.setattr(agent, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("Claude ran")))
    rung = []
    monkeypatch.setattr(agentic, "_plain", lambda remote, batch, why: rung.extend(e["title"] for e in batch))
    agentic.dispatch(SimpleNamespace(cfg=cfg), object(), log=lambda *a: None)
    assert rung == ["Tripwire: SPY below 700"]          # the check-in does not ring
    monkeypatch.setattr(tempo, "_paced", lambda s, n: False)
    monkeypatch.setattr(tempo, "current", lambda s: {"level": "active", "key": tempo.session_key(NOW)})
    monkeypatch.setattr(agentic, "runs_today", lambda s, n=None: 99)
    assert tempo.checkin_due(tmp_path, NOW) is None
