"""US market calendar: holidays and early closes. A weekday() < 5 check alone would run the desk, reviews, stop
checks and the price stream against a closed market on a holiday.

Sources, in order:
  1. IBKR's own trading hours for SPY (contract details liquidHours, refreshed once a NY day by the stream
     service -> .state/calendar/ibkr.json): catches unscheduled closures (national days of mourning,
     emergencies).
  2. The NYSE's published calendar for 2026–2028 below.
Early closes: 13:00 ET (1:15 for eligible options); extended sessions end 17:00 on those days.
"""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from pathlib import Path

from .store import ET

HOLIDAYS = {
    # 2026
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19", "2026-07-03", "2026-09-07",
    "2026-11-26", "2026-12-25",
    # 2027
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18", "2027-07-05", "2027-09-06",
    "2027-11-25", "2027-12-24",
    # 2028 (no New Year's Day holiday: it falls on a Saturday)
    "2028-01-17", "2028-02-21", "2028-04-14", "2028-05-29", "2028-06-19", "2028-07-04", "2028-09-04", "2028-11-23",
    "2028-12-25",
}
EARLY_CLOSE = {"2026-11-27": time(13, 0), "2026-12-24": time(13, 0), "2027-11-26": time(13, 0),
               "2028-07-03": time(13, 0), "2028-11-24": time(13, 0)}
NORMAL_CLOSE = time(16, 0)
OPEN = time(9, 30)

_cache: dict = {"mtime": None, "data": {}}
_STATE: Path | None = None


def use_state(state) -> None:
    """Point the calendar at a state dir so IBKR's own hours (ibkr.json) are honoured."""
    global _STATE
    _STATE = Path(state) if state else None


def _ibkr() -> dict:
    if _STATE is None:
        return {}
    p = _STATE / "calendar" / "ibkr.json"
    try:
        m = p.stat().st_mtime
    except OSError:
        return {}
    if _cache["mtime"] != m:
        try:
            _cache["data"] = json.loads(p.read_text()).get("days") or {}
        except Exception:  # noqa: BLE001
            _cache["data"] = {}
        _cache["mtime"] = m
    return _cache["data"]


def _d(x) -> date:
    if isinstance(x, datetime):
        return x.astimezone(ET).date()
    if isinstance(x, date):
        return x
    return date.fromisoformat(str(x)[:10])


def is_trading_day(d) -> bool:
    d = _d(d)
    if d.weekday() >= 5:
        return False
    k = d.isoformat()
    ib = _ibkr().get(k)
    if ib == "closed":
        return False
    if ib:                                   # IBKR lists hours for it: open (even if our table says holiday)
        return True
    return k not in HOLIDAYS


def close_time(d) -> time | None:
    """Regular-session close on a trading day (16:00, or 13:00 on early-close days); None when closed."""
    d = _d(d)
    if not is_trading_day(d):
        return None
    ib = _ibkr().get(d.isoformat())
    if ib and ib != "closed":
        try:
            hh, mm = str(ib).split(":")
            return time(int(hh), int(mm))
        except ValueError:
            pass
    return EARLY_CLOSE.get(d.isoformat(), NORMAL_CLOSE)


def early_close(d) -> bool:
    c = close_time(d)
    return c is not None and c < NORMAL_CLOSE


def regular(now: datetime, open_: time = OPEN, close_pad_min: int = 0) -> bool:
    """Inside today's regular session (09:30 to the real close)."""
    et = now.astimezone(ET)
    c = close_time(et.date())
    if c is None:
        return False
    end = (datetime.combine(et.date(), c) + timedelta(minutes=close_pad_min)).time()
    return open_ <= et.time() < end


def ext_end(d) -> time:
    """When the after-hours session ends (20:00, 17:00 on early-close days)."""
    return time(17, 0) if early_close(d) else time(20, 0)


def trading_days_after(d, n: int) -> date:
    x = _d(d)
    while n > 0:
        x += timedelta(days=1)
        if is_trading_day(x):
            n -= 1
    return x


def next_trading_day(d) -> date:
    return trading_days_after(d, 1)


def session_day(now: datetime) -> date:
    """Which trading day an overnight / pre-market moment belongs to (20:00 onwards = the next day's session)."""
    et = now.astimezone(ET)
    return et.date() + timedelta(days=1) if et.time() >= time(20, 0) else et.date()


def parse_liquid_hours(text: str) -> dict:
    """IBKR liquidHours 'YYYYMMDD:0930-YYYYMMDD:1600;YYYYMMDD:CLOSED;…' -> {iso: 'closed' | 'HH:MM' close}."""
    out = {}
    for part in str(text or "").split(";"):
        part = part.strip()
        if not part or ":" not in part:
            continue
        day = part[:8]
        try:
            iso = date(int(day[:4]), int(day[4:6]), int(day[6:8])).isoformat()
        except ValueError:
            continue
        if part.endswith("CLOSED"):
            out[iso] = "closed"
            continue
        try:
            end = part.split("-")[1]                    # 'YYYYMMDD:1600'
            hhmm = end.split(":")[1]
            out[iso] = f"{hhmm[:2]}:{hhmm[2:4]}"
        except (IndexError, ValueError):
            continue
    return out


def refresh_from_ibkr(ib, state) -> dict:
    """Stream service, once a NY day: SPY's liquidHours from IBKR -> .state/calendar/ibkr.json (merged)."""
    from ib_async import Stock
    det = ib.reqContractDetails(Stock("SPY", "SMART", "USD"))
    if not det:
        return {}
    days = parse_liquid_hours(det[0].liquidHours)
    p = Path(state) / "calendar" / "ibkr.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    old = {}
    try:
        old = json.loads(p.read_text()).get("days") or {}
    except Exception:  # noqa: BLE001
        pass
    old.update(days)
    keep = {k: v for k, v in old.items() if k >= (date.today() - timedelta(days=30)).isoformat()}
    p.write_text(json.dumps(dict(at=datetime.now(ET).isoformat(timespec="minutes"), days=keep), indent=1))
    return days


def freeze(now: datetime | None = None, start: time = time(9, 25), pad_min: int = 5) -> bool:
    """Deploy freeze: from `start` until the real close + pad_min on a TRADING day only. A holiday is not frozen and a
    half day ends at 13:05. (pure)"""
    from datetime import timezone as _tz
    et = (now or datetime.now(_tz.utc)).astimezone(ET)
    c = close_time(et.date())
    if c is None:
        return False
    end = (datetime.combine(et.date(), c) + timedelta(minutes=pad_min)).time()
    return start <= et.time().replace(second=0, microsecond=0) <= end


if __name__ == "__main__":                       # deploy scripts: python3 -m ibkr_bridge.mcal freeze [HHMM]
    import sys
    if len(sys.argv) >= 2 and sys.argv[1] == "freeze":
        s = sys.argv[2] if len(sys.argv) > 2 else "0925"
        print(1 if freeze(start=time(int(s[:2]), int(s[2:]))) else 0)
    else:
        print("usage: python3 -m ibkr_bridge.mcal freeze [HHMM]", file=sys.stderr)
        sys.exit(2)
