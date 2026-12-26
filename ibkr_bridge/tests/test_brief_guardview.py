"""Daily brief and the app's protection doc build from local state without IBKR."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from ibkr_bridge import brake, brief, control, guardview
from ibkr_bridge.broker import FakeBroker
from ibkr_bridge.config import Config
from ibkr_bridge.models import AccountState
from ibkr_bridge.service import Bridge
from ibkr_bridge.store import Store

NOW = datetime(2026, 10, 14, 16, 20, tzinfo=ZoneInfo("America/New_York"))


def _bridge(tmp_path):
    fb = FakeBroker(AccountState("DU1", 100_000, 100_000, 100_000, []))
    return Bridge(Config(state_dir=str(tmp_path)), Store(tmp_path / "t.db"), lambda ro: fb)


def test_guard_doc(tmp_path):
    b = _bridge(tmp_path)
    (tmp_path / "guard.json").write_text(json.dumps({"day": "2026-10-14", "sent": {}, "reentry": [],
                                                      "log": [{"at": "2026-10-14T11:00", "title": "Guard: X", "body": ""}]}))
    control.set_pause(tmp_path, "live", True, NOW)
    d = guardview.build(b, NOW)
    assert set(d) == {"asOf", "control", "brake", "guard"} and d["brake"]["on"] is False
    assert d["control"]["live"]["paused"] and d["guard"]["alerts"][0]["title"] == "Guard: X"


def test_guard_doc_shows_the_loss_brake(tmp_path):
    b = _bridge(tmp_path)
    brake.update(tmp_path, 100_000, 0.20, NOW)
    brake.update(tmp_path, 79_000, 0.20, NOW)
    d = guardview.build(b, NOW)["brake"]
    assert d["on"] is True and d["peak"] == 100_000 and d["last"] == 79_000 and "-21%" in d["why"]


def test_brief(tmp_path):
    b = _bridge(tmp_path)
    graded = [dict(status="open", label="Swing desk plans", pnl=40.0),
              dict(status="closed", label="Your asks in the chat", pnl=-25.0, exit_date="2026-10-14")]
    d = brief.build(b, graded, None, NOW)
    assert d["sides"]["paper"]["open"] == 1 and d["sides"]["paper"]["realisedToday"] == -25.0
    assert d["headline"].startswith("Day close: paper") and d["tomorrow"] == []
    # next day: change vs yesterday
    graded2 = graded + [dict(status="closed", label="Your asks in the chat", pnl=100.0, exit_date="2026-10-15")]
    d2 = brief.build(b, graded2, None, NOW.replace(day=15))
    assert d2["sides"]["paper"]["change"] == 100.0


def test_the_brief_says_what_holds_new_trades_back(tmp_path):
    b = _bridge(tmp_path)
    control.set_pause(tmp_path, "live", True, NOW)
    brake.update(tmp_path, 100_000, 0.20, NOW)
    brake.update(tmp_path, 80_000, 0.20, NOW)
    said = " ".join(brief.build(b, [], None, NOW)["tomorrow"])
    assert "LIVE new trades PAUSED" in said and "brake is ON" in said


def test_the_brief_rings_once_a_day(tmp_path):
    rings = []
    remote = type("R", (), {"alert": lambda self, *a: rings.append(a)})()
    d = brief.build(_bridge(tmp_path), [], None, NOW)
    brief.send(remote, d, tmp_path)
    brief.send(remote, d, tmp_path)
    assert len(rings) == 1
