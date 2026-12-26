"""Market calendar: holidays, early closes, IBKR's own hours, position events."""
import json
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from ibkr_bridge import mcal

ET = ZoneInfo("America/New_York")


def at(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=ET)


def test_holidays_and_early_closes():
    mcal.use_state(None)
    assert not mcal.is_trading_day(date(2026, 11, 26))                    # Thanksgiving
    assert mcal.is_trading_day(date(2026, 11, 27)) and mcal.early_close(date(2026, 11, 27))
    assert mcal.close_time(date(2026, 12, 24)).hour == 13
    assert not mcal.is_trading_day(date(2027, 3, 26))                     # Good Friday 2027
    assert not mcal.is_trading_day(date(2026, 11, 28))                    # Saturday
    assert mcal.trading_days_after(date(2026, 11, 25), 1) == date(2026, 11, 27)
    assert mcal.regular(at(2026, 11, 27, 12, 30)) and not mcal.regular(at(2026, 11, 27, 13, 30))
    assert not mcal.regular(at(2026, 11, 26, 11))


def test_ibkr_hours_override_the_table(tmp_path):
    mcal.use_state(tmp_path)
    days = mcal.parse_liquid_hours("20261109:0930-20261109:1600;20261110:CLOSED;20261111:0930-20261111:1300")
    assert days == {"2026-11-09": "16:00", "2026-11-10": "closed", "2026-11-11": "13:00"}
    (tmp_path / "calendar").mkdir()
    (tmp_path / "calendar" / "ibkr.json").write_text(json.dumps({"days": days}))
    assert not mcal.is_trading_day(date(2026, 11, 10))                     # an unscheduled closure
    assert mcal.close_time(date(2026, 11, 11)).hour == 13
    mcal.use_state(None)


def test_sessions_on_holidays():
    from ibkr_bridge.overnight import session
    mcal.use_state(None)
    assert session(at(2026, 11, 26, 11)) == "closed"                      # Thanksgiving, regular hours
    assert session(at(2026, 11, 25, 21)) == "closed"                      # the night before it
    assert session(at(2026, 11, 25, 17)) == "after"                       # Wednesday after hours is normal
    assert session(at(2026, 11, 27, 12)) == "regular"
    assert session(at(2026, 11, 27, 14)) == "after"                       # early close at 13:00
    assert session(at(2026, 11, 27, 18)) == "closed"                      # after hours end at 17:00 that day
    assert session(at(2027, 1, 17, 19)) == "closed"                       # Sunday before MLK day
    from ibkr_bridge.remote import market_hours
    assert not market_hours(at(2026, 11, 26, 11).astimezone(timezone.utc))
    assert market_hours(at(2026, 11, 27, 12).astimezone(timezone.utc))
    assert not market_hours(at(2026, 11, 27, 14).astimezone(timezone.utc))


def test_position_events_only_count_real_changes(tmp_path):
    from ibkr_bridge.stream import position_changed
    known = {}
    assert not position_changed(tmp_path, known, "U1", "SPY 20261204 600C", 1.0, 500.0)   # first snapshot
    assert not position_changed(tmp_path, known, "U1", "SPY 20261204 600C", 1.0, 500.0)
    assert position_changed(tmp_path, known, "U1", "SPY 20261204 600C", 0.0, 0.0)          # sold
    ev = json.loads((tmp_path / "stream" / "positions_changed.json").read_text())
    assert ev["events"][-1]["qty"] == 0.0 and ev["events"][-1]["was"] == 1.0


def test_deploy_freeze_follows_the_calendar():
    from datetime import datetime, time, timezone
    from ibkr_bridge.mcal import freeze
    u = lambda d, h, m: datetime(2026, 11, d, h, m, tzinfo=timezone.utc)   # winter time: ET = UTC-5
    assert freeze(u(25, 14, 25)) and freeze(u(25, 21, 5))                 # Wed 09:25 .. 16:05
    assert not freeze(u(25, 14, 24)) and not freeze(u(25, 21, 6))
    assert not freeze(u(26, 16, 0))                                       # Thanksgiving: closed, no freeze
    assert freeze(u(27, 18, 5)) and not freeze(u(27, 18, 6))              # half day: frozen to 13:05 only
    assert not freeze(u(28, 16, 0))                                       # Saturday
    assert freeze(u(25, 14, 15), start=time(9, 15))                       # apply-staged starts at 09:15


def test_deploy_freeze_cli():
    import subprocess, sys
    r = subprocess.run([sys.executable, "-m", "ibkr_bridge.mcal", "freeze", "0925"], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip() in ("0", "1")
    assert subprocess.run([sys.executable, "-m", "ibkr_bridge.mcal"], capture_output=True).returncode == 2
