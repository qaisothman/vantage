"""Room for positions: when the system may raise a stop on its own.

Rules only move stops up, so several rules together can push a stop into the day's noise. An automatic raise follows:
  1. HOURS    regular hours only, and not before 10:00 New York: other prints are thin, the opening ones jump
  2. BREATHE  for the first BREATH_CLOSES regular closes after a buy a stop rises at most to cost - BREATH_RANGES daily
              ranges, unless a close was already WINNER_RANGES over cost
  3. ROOM     never closer than one daily range, or 2%, under the price
Not limited: the owner's own word (chat, app, command line), the first stop of a position without one, and sells (crash
protocol, night stop, gap guard). The owner's own buys of the last FRESH_HOURS are left alone by the shock and
overnight trims: their stops protect them.
"""
from __future__ import annotations

import json
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from .dailybars import range_pct
from .store import ET

BREATH_CLOSES = 2
BREATH_RANGES = 1.0
WINNER_RANGES = 2.0
ROOM_RANGES = 1.0
ROOM_PCT = 0.02
START = time(10, 0)
FRESH_HOURS = 20


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def exempt(by: str | None) -> bool:
    """The owner's own word."""
    from .owner import is_owner
    return is_owner(by)


def _fills(state: Path) -> list[dict]:
    j = _load(Path(state) / "journal" / "fills.json", {})
    return list(j.values()) if isinstance(j, dict) else (j or [])


def last_buy(fills: list[dict], sym: str) -> dict | None:
    """Newest real stock BUY fill of the symbol. (pure)"""
    rows = [f for f in fills if f.get("sym") == sym and f.get("book") == "real" and f.get("sec") == "STK"
            and f.get("side") == "BOT" and f.get("t")]
    return max(rows, key=lambda f: f["t"]) if rows else None


def closes_since(t_iso: str, now: datetime) -> int:
    """Regular-session closes between a fill and now (early closes and holidays from mcal). (pure-ish)"""
    from .mcal import close_time
    t0 = datetime.fromisoformat(t_iso)
    if t0.tzinfo is None:
        t0 = t0.replace(tzinfo=timezone.utc)
    d, end, n = t0.astimezone(ET).date(), now.astimezone(ET).date(), 0
    while d <= end and n < 10:
        c = close_time(d)
        if c is not None:
            cdt = datetime.combine(d, c, tzinfo=ET)
            if t0 < cdt <= now:
                n += 1
        d += timedelta(days=1)
    return n


def limit(state, sym: str, now: datetime | None = None, last: float | None = None, cost: float | None = None,
          atr_pct: float | None = None, fills: list[dict] | None = None, closes: dict | None = None) -> dict:
    """{max, why}: the highest stop an AUTOMATIC raise may set for this holding right now (max None = no raise now)."""
    from .mcal import regular
    now = now or datetime.now(timezone.utc)
    state = Path(state)
    sym = str(sym).upper()
    et = now.astimezone(ET)
    if not regular(now):
        return dict(max=None, why="stops are only raised in regular hours (pre/after-hours prints are thin)")
    if et.time() < START:
        return dict(max=None, why="no stop raises before 10:00 ET (opening spikes)")
    snap = _load(state / "ibkr_live_snapshot.json", {})
    if cost is None:
        rows = [p for p in snap.get("all_positions") or [] if str(p.get("symbol", "")).upper() == sym
                and str(p.get("sec_type") or "STK") == "STK" and float(p.get("qty") or 0) > 0]
        q = sum(float(p["qty"]) for p in rows)
        cost = (sum(float(p.get("avg_cost") or 0) * float(p["qty"]) for p in rows) / q) if q else None
    if last is None:
        qq = (_load(state / "stream" / "quotes.json", {}).get("quotes") or {}).get(sym) or {}
        last = float(qq.get("last") or 0) or None
    if atr_pct is None:
        try:
            from .heat import atrs
            atr_pct = atrs(state).get(sym)
        except Exception:  # noqa: BLE001
            atr_pct = None
    if atr_pct is None:                    # a new holding the stop check hasn't read yet: estimate from daily closes
        try:
            if closes is None:
                from .dailybars import closes as _cl
                closes = _cl(state, [sym], et.date()).get(sym) or {}
            atr_pct = range_pct([v for _, v in sorted(closes.items())])
        except Exception:  # noqa: BLE001
            atr_pct = None
    a = float(atr_pct or 0.03)
    ref = last or cost
    if not ref:
        return dict(max=None, why=f"{sym}: no price to judge the room")
    atr = a * ref
    caps = []
    if last:
        room = max(ROOM_RANGES * atr, ROOM_PCT * last)
        caps.append((last - room, f"room: a stop stays at least {room / last:.1%} (one daily range, min 2%) under the "
                                  f"price {last:.2f}"))
    if cost:
        lb = last_buy(fills if fills is not None else _fills(state), sym)
        if lb:
            n = closes_since(lb["t"], now)
            if n < BREATH_CLOSES:
                won = False
                try:
                    if closes is None:
                        from .dailybars import closes as _cl
                        closes = _cl(state, [sym], et.date()).get(sym) or {}
                    day0 = datetime.fromisoformat(lb["t"]).astimezone(ET).date().isoformat()
                    after = [v for d, v in (closes or {}).items() if d >= day0 and d < et.date().isoformat()]
                    won = bool(after) and max(after) >= cost * (1 + WINNER_RANGES * a)
                except Exception:  # noqa: BLE001
                    won = False
                if not won:
                    caps.append((cost - BREATH_RANGES * atr,
                                 f"room: bought {datetime.fromisoformat(lb['t']).astimezone(ET):%a %H:%M} — new "
                                 f"positions get {BREATH_CLOSES} sessions to breathe ({n} so far): the stop may only "
                                 f"rise to cost − {BREATH_RANGES:g} daily range ({cost - BREATH_RANGES * atr:.2f}), not to "
                                 f"break-even"))
    if not caps:
        return dict(max=None, why=f"{sym}: no price")
    mx, why = min(caps, key=lambda c: c[0])
    return dict(max=round(mx, 2), why=why)


def check_raise(state, sym: str, new_stop: float, current: float | None, by: str | None = None,
                now: datetime | None = None, last: float | None = None) -> tuple[float | None, str]:
    """Clamp an automatic raise to the room. -> (stop to use or None = refuse, note)."""
    if exempt(by):
        return new_stop, ""
    r = limit(state, sym, now=now, last=last)
    if r["max"] is None:
        return None, r["why"]
    if new_stop <= r["max"]:
        return new_stop, ""
    if current is not None and r["max"] <= float(current) + 0.01:
        return None, r["why"]
    return r["max"], f"capped at {r['max']:.2f} — {r['why']}"


def fresh_manual(state, now: datetime | None = None, hours: int = FRESH_HOURS) -> set[str]:
    """Stocks the owner bought directly (IBKR fills with no order ref of the system) in the last `hours`."""
    now = now or datetime.now(timezone.utc)
    cut = (now - timedelta(hours=hours)).astimezone(timezone.utc).isoformat()
    out = set()
    for f in _fills(Path(state)):
        if f.get("book") == "real" and f.get("sec") == "STK" and f.get("side") == "BOT" and not f.get("ref") \
                and str(f.get("t") or "") >= cut[:19]:
            out.add(str(f.get("sym") or "").upper())
    return out


# ---------------------------------------------------------------- what a holding was bought with
def entry_intents(store) -> dict:
    """{SYM: the newest filled real-money stock buy}. A holding that is not here was not bought by the system."""
    out: dict = {}
    if store is None:
        return out
    try:
        for p in store.list(statuses=("filled",), limit=3000):
            it = p["intent"]
            if it.get("account") == "live" and it.get("type") == "stock_buy":
                out.setdefault(str(it.get("symbol", "")).upper(), it)
    except Exception:  # noqa: BLE001
        pass
    return out


def entry_intent(store, sym: str) -> dict | None:
    return entry_intents(store).get(str(sym).upper())
