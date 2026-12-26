"""Tempo meter: how abnormal is this session, measured by rules, no AI.

Every input is scored against what is NORMAL TODAY (the day's normal move = yesterday's VIX / sqrt(252)):
  - SPY / QQQ: the day's range and the move from yesterday's close, in normal moves (QQQ normal =
    QQQ_SCALE x SPY's)
  - VIX change on the day (and VIX at VIX_HIGH or more = at least stressed)
  - the real account's move today (live day P&L / net liq)
  - how many tripwires fired in the last hour (tripwires.py)
  - alarms: market status SELLOFF / CRASH, an overnight shock / severe night before 10:00 ET
The WORST input sets the level: calm < active < stressed < storm. It goes UP at once and comes DOWN one
step only after DOWN_AFTER_MIN minutes under the line (no flapping on a zigzag day). Claude can RAISE the floor ("watch
closely until 14:00" -> raise_floor) but never take the level under what the numbers say.

The level sets the cadence of Claude's check-ins (calm: CALM_CHECKS only; active, stressed and storm: the minutes in
CADENCE_MIN) and how close tripwires that are written in normal moves sit.

Around the clock: the meter runs in every session in which US futures or stocks trade: Sunday 18:00
futures open, after hours 16:00–20:00, the overnight session 20:00–04:00, pre-market 04:00–09:30. Off hours
it reads S&P / Nasdaq FUTURES (ES=F / NQ=F, IBKR real-time in the stream), SPY / QQQ in pre-market and
after hours, the account's change, all measured from the 16:00 close (recorded by the meter at the last
regular-hours reading, 'lastRegular') with the session's own high / low, plus the overnight board (Asia /
Europe / BTC / yen via overnight.py: watch -> active, shock -> stressed, severe -> storm) and a high VIX at
the close (= at least active). The night is its own session (16:00 -> next 09:30, key
N:<open day>): it starts calm, the day's level doesn't carry into it, and the open starts fresh again.
Pre-market gets one look (08:50 before the open, unless a storm; Sunday 18:10 at the futures open). Timed
check-ins overnight run only when the 'overnight_checkins' setting is on.
State .state/tempo.json; doc 'tempo'.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
LEVELS = ["calm", "active", "stressed", "storm"]
# minutes between timed check-ins; each one is a paid Claude call, so the cadence limits the daily cost
CADENCE_MIN = {"calm": None, "active": 45, "stressed": 15, "storm": 5}
# After hours (a storm keeps its 5 minutes). Pre-market has ONE look, to limit cost; only a STORM keeps a cadence there.
# Shocks, holdings' moves, tripwires and news still wake Claude as events.
EXT_CADENCE_MIN = {"active": 90, "stressed": 30}
PRE_STORM_MIN = 30
FOLD_MIN = 15                                  # a time tripwire this close to the next check-in rides with it


def cadence_min(level: str | None, ph: str | None = None, paced: bool = False) -> int | None:
    """Minutes between timed check-ins. paced = today's Claude target is used up -> twice as far apart."""
    c = CADENCE_MIN.get(level or "calm")
    if ph == "pre":
        c = PRE_STORM_MIN if level == "storm" else None
    elif c and ph == "after":
        c = EXT_CADENCE_MIN.get(level, c)
    if c and paced:
        c *= 2
    return c


# While the decision rounds are on (rounds.py), regular-hours check-ins are only for a stressed or storm session
ROUND_CADENCE_MIN = {"stressed": 30, "storm": 15}


def _rounds(state, ph: str | None) -> bool:
    if ph != "regular":
        return False
    try:
        from .rounds import on
        return on(state)
    except Exception:  # noqa: BLE001
        return False


def _cadence(state, level: str | None, ph: str | None, paced: bool = False) -> int | None:
    if _rounds(state, ph):
        return ROUND_CADENCE_MIN.get(level or "calm")
    return cadence_min(level, ph, paced)


def _paced(state, now: datetime) -> bool:
    try:
        from . import ai
        from .config import AIConfig
        from .mcal import is_trading_day
        a = AIConfig()
        target = a.day_target_usd if is_trading_day(now.astimezone(ET)) else a.weekend_day_usd
        return ai.day_spend(state, now) >= target
    except Exception:  # noqa: BLE001
        return False


CALM_CHECKS = [(9, 45), (12, 30), (15, 30)]
OFF_CALM_CHECKS = [(8, 50)]                    # weekdays: one look before the open
SUNDAY_OPEN_CHECK = (18, 10)                   # futures open after the weekend
DOWN_AFTER_MIN = 30
FUTS = ("ES=F", "NQ=F")
QQQ_SCALE = 1.25                               # the Nasdaq 100 normally moves this much more than the S&P 500
NIGHT_SYMS = (("ES=F", 1.0, "S&P futures"), ("NQ=F", QQQ_SCALE, "Nasdaq futures"), ("SPY", 1.0, "SPY"),
              ("QQQ", QQQ_SCALE, "QQQ"))
VIX_HIGH = 30
PHASE_TXT = {
    "overnight": "overnight session (20:00–04:00 ET): only stock SELLS go out (IBKR overnight venue, limit, routed for "
                 "you); buys rest until 04:00; options and hedges wait for 09:30",
    "pre": "pre-market (04:00–09:30 ET): stock orders work as limits (extended hours); options and hedges wait for 09:30",
    "after": "after hours (16:00–20:00 ET): stock orders work as limits until 20:00; options and hedges wait for 09:30",
    "regular": "regular hours",
}
# thresholds where each input reaches active / stressed / storm
CUTS = {
    "range": (1.0, 1.5, 2.5),         # SPY / QQQ range or move, in normal moves
    "vix": (0.05, 0.10, 0.25),        # VIX change on the day
    "book": (0.01, 0.02, 0.05),       # |day P&L| / net liq
    "wires": (2, 5, 10),              # tripwires fired in the last 60 min
}


def _p(state) -> Path:
    return Path(state) / "tempo.json"


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return d


def _save(state, d):
    p = _p(state)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1, default=str))
    tmp.replace(p)


def _lvl(x: float | None, cuts) -> int:
    if x is None:
        return 0
    return sum(1 for c in cuts if x >= c)


def phase(now: datetime) -> str:
    """closed | overnight | pre | regular | after (overnight.session)."""
    from .overnight import session
    return session(now)


def session_key(now: datetime) -> str:
    """D:<date> for the regular session, N:<the open it leads into> for the night (16:00 -> next 09:30)."""
    if phase(now) == "regular":
        return "D:" + now.astimezone(ET).date().isoformat()
    from .overnight import night_key
    return "N:" + night_key(now)


def night_move(quotes: dict) -> float:
    """Off hours the yardstick is the LATEST VIX close (after a storm day the night is judged by today's VIX)."""
    v = quotes.get("VIX") or quotes.get("^VIX") or {}
    try:
        return max(0.004, float(v.get("last") or v.get("prevClose")) / 100 / math.sqrt(252))
    except (TypeError, ValueError):
        return 0.01


def normal_move(quotes: dict) -> float:
    v = quotes.get("VIX") or quotes.get("^VIX") or {}
    pv = v.get("prevClose") or v.get("last")
    try:
        return max(0.004, float(pv) / 100 / math.sqrt(252))
    except (TypeError, ValueError):
        return 0.01


def _book_lvl(x: float, pnl: float) -> int:
    """A loss is stress; a gain is worth a look (active) and no more: a higher level means more paid check-ins."""
    return min(_lvl(x, CUTS["book"]), 1) if pnl > 0 else _lvl(x, CUTS["book"])


def measure(quotes: dict, book: dict | None = None, wires_hour: int = 0, regime_state: str | None = None,
            overnight: dict | None = None, now: datetime | None = None, ref: dict | None = None,
            hl: dict | None = None) -> dict:
    """-> {level, score (0-3), em, inputs: [{name, value, text, level}]}"""
    now = now or datetime.now(timezone.utc)
    ph = phase(now)
    rows = []

    def add(name, value, lv, text):
        rows.append(dict(name=name, value=None if value is None else round(float(value), 4), level=LEVELS[lv], text=text))

    if ph != "regular":
        return _measure_off(quotes, book, wires_hour, overnight, ph, ref or {}, hl or {}, add, rows)
    em = normal_move(quotes)
    for sym, scale in (("SPY", 1.0), ("QQQ", QQQ_SCALE)):
        q = quotes.get(sym) or {}
        pc, last, hi, lo = q.get("prevClose"), q.get("last"), q.get("high"), q.get("low")
        if not (pc and last):
            continue
        mv = abs(last / pc - 1)
        rg = (max(hi or last, pc, last) - min(lo or last, pc, last)) / pc if (hi and lo) else mv
        x = max(mv, rg) / (em * scale)
        add(f"{sym} range", x, _lvl(x, CUTS["range"]),
            f"{sym} {last / pc - 1:+.2%} today, range {rg:.2%} = {x:.1f}x a normal day ({em * scale:.2%})")
    v = quotes.get("VIX") or quotes.get("^VIX") or {}
    if v.get("last") and v.get("prevClose"):
        ch = v["last"] / v["prevClose"] - 1
        lv = _lvl(ch, CUTS["vix"])
        if v["last"] >= VIX_HIGH:
            lv = max(lv, 2)
        add("VIX", ch, lv, f"VIX {v['last']:.1f} ({ch:+.0%} on the day)")
    if book and book.get("netLiq") and book.get("dayPnl") is not None:
        x = abs(float(book["dayPnl"])) / float(book["netLiq"])
        add("Your account", x, _book_lvl(x, float(book["dayPnl"])),
            f"account {float(book['dayPnl']):+,.0f} today ({x:.1%} of it)")
    if wires_hour:
        # Claude's own tripwires can fire in a calm rally; a high level would mean more check-ins and then more
        # wires. Wires can lift the session to ACTIVE at most; stress must come from the market.
        add("Tripwires", wires_hour, min(_lvl(wires_hour, CUTS["wires"]), 1),
            f"{wires_hour} tripwire(s) fired in the last hour")
    et = now.astimezone(ET)
    if regime_state in ("SELLOFF", "CRASH"):
        add("Market status", None, 3 if regime_state == "CRASH" else 2, f"market status {regime_state}")
    ov = (overnight or {}).get("level")
    if ov in ("shock", "severe") and et.time() < time(10, 0):
        add("Overnight", None, 3 if ov == "severe" else 2, f"overnight {ov}")
    score = max([LEVELS.index(r["level"]) for r in rows] or [0])
    return dict(level=LEVELS[score], score=score, em=round(em, 5), inputs=rows, phase=ph)


def _measure_off(quotes, book, wires_hour, overnight, ph, ref, hl, add, rows) -> dict:
    """Off hours: futures (+ SPY/QQQ in pre/after) from the 16:00 close, account since the close, overnight board."""
    em = night_move(quotes)
    fut_seen = False
    for sym, scale, name in NIGHT_SYMS:
        if sym not in FUTS and ph not in ("pre", "after"):
            continue                                   # SPY/QQQ don't trade 20:00–04:00 on SMART
        q = quotes.get(sym) or {}
        last = q.get("last")
        r = ref.get(sym) or (q.get("prevClose") if sym in FUTS else None)   # SPY's IBKR 'close' is yesterday's
        if not (last and r):
            continue
        hi, lo = (hl.get(sym) or [last, last])[:2]
        mv = last / r - 1
        rg = (max(hi, r, last) - min(lo, r, last)) / r
        x = max(abs(mv), rg) / (em * scale)
        fut_seen = fut_seen or sym in FUTS
        add(f"{name}", x, _lvl(x, CUTS["range"]),
            f"{name} {mv:+.2%} since the close, range {rg:.2%} = {x:.1f}x a normal day ({em * scale:.2%})")
    fut = (overnight or {}).get("futures")
    if not fut_seen and fut is not None:               # stream down: overnight.py's Yahoo futures (5-min)
        try:
            x = abs(float(fut)) / em
            add("US futures", x, _lvl(x, CUTS["range"]), f"US futures {float(fut):+.2%} (Yahoo) = {x:.1f}x a normal day")
        except (TypeError, ValueError):
            pass
    v = quotes.get("VIX") or quotes.get("^VIX") or {}
    if (v.get("last") or 0) >= VIX_HIGH:
        add("VIX", v["last"], 1, f"VIX closed at {v['last']:.1f}, a high level")
    nl0 = ref.get("netLiq")
    if nl0 and book and book.get("netLiq"):
        x = abs(float(book["netLiq"]) / float(nl0) - 1)
        add("Your account", x, _book_lvl(x, float(book["netLiq"]) - float(nl0)),
            f"account {float(book['netLiq']) - float(nl0):+,.0f} since the close ({x:.1%})")
    if wires_hour:
        # Claude's own tripwires can fire in a calm rally; a high level would mean more check-ins and then more
        # wires. Wires can lift the session to ACTIVE at most; stress must come from the market.
        add("Tripwires", wires_hour, min(_lvl(wires_hour, CUTS["wires"]), 1),
            f"{wires_hour} tripwire(s) fired in the last hour")
    ov = (overnight or {}).get("level")
    if ov in ("watch", "shock", "severe"):
        why = "; ".join((overnight or {}).get("why") or [])[:160]
        add("Overnight board", None, {"watch": 1, "shock": 2, "severe": 3}[ov],
            f"overnight {ov}" + (f": {why}" if why else ""))
    score = max([LEVELS.index(r["level"]) for r in rows] or [0])
    return dict(level=LEVELS[score], score=score, em=round(em, 5), inputs=rows, phase=ph)


def raise_floor(state, level: str, until: str, why: str, by: str = "claude") -> dict:
    """Claude (or the owner) asks for MORE attention until a time (HH:MM ET today or ISO). Never lowers anything."""
    if level not in LEVELS:
        raise ValueError(f"level must be one of {LEVELS}")
    st = _load(_p(state), {})
    now = datetime.now(ET)
    if len(until) <= 5 and ":" in until:
        h, m = (int(x) for x in until.split(":"))
        until_dt = now.replace(hour=h, minute=m, second=0, microsecond=0)
    else:
        until_dt = datetime.fromisoformat(until)
        until_dt = until_dt if until_dt.tzinfo else until_dt.replace(tzinfo=ET)
    if until_dt <= now:
        raise ValueError("'until' is already past")
    st["floor"] = dict(level=level, until=until_dt.isoformat(timespec="minutes"), why=why[:200], by=by)
    _save(state, st)
    return st["floor"]


def _floor(st: dict, now: datetime) -> int:
    f = st.get("floor") or {}
    try:
        if f and datetime.fromisoformat(f["until"]) > now:
            return LEVELS.index(f["level"])
    except (KeyError, ValueError, TypeError):
        pass
    return 0


def update(state, quotes: dict, now: datetime | None = None, book: dict | None = None, wires_hour: int = 0,
           regime_state: str | None = None, overnight: dict | None = None) -> dict:
    """One reading -> new state. Up at once, down one step after DOWN_AFTER_MIN under the line. -> state + 'changed'."""
    now = now or datetime.now(timezone.utc)
    st = _load(_p(state), {})
    key = session_key(now)
    if st.get("key") != key:
        keep = {k: st.get(k) for k in ("floor", "lastRegular", "pubAt") if st.get(k)}
        st = dict(key=key, day=key[2:], level="calm", since=now.isoformat(timespec="seconds"), history=[], hl={}, **keep)
        if key.startswith("N:"):                       # the night is measured from the last regular-hours reading
            lr = dict(st.get("lastRegular") or {})
            try:
                fresh = bool(lr.get("at")) and now - datetime.fromisoformat(lr["at"]) < timedelta(days=4)
            except (TypeError, ValueError):
                fresh = False
            st["ref"] = {k: v for k, v in lr.items() if v} if fresh else {}
    ph = phase(now)
    hl = st.setdefault("hl", {})
    for s_, *_ in NIGHT_SYMS:
        last = (quotes.get(s_) or {}).get("last")
        if last:
            hi, lo = (hl.get(s_) or [last, last])[:2]
            hl[s_] = [max(hi, last), min(lo, last)]
    if ph == "regular":
        lr = {s_: (quotes.get(s_) or {}).get("last") for s_, *_ in NIGHT_SYMS}
        lr.update(netLiq=(book or {}).get("netLiq"), at=now.isoformat(timespec="seconds"))
        st["lastRegular"] = lr
    m = measure(quotes, book, wires_hour, regime_state, overnight, now, ref=st.get("ref"), hl=hl)
    measured = max(m["score"], _floor(st, now))
    cur = LEVELS.index(st.get("level") or "calm")
    new = cur
    if measured > cur:
        new = measured
        st.pop("belowSince", None)
    elif measured < cur:
        bs = st.get("belowSince")
        if not bs:
            st["belowSince"] = now.isoformat(timespec="seconds")
        elif now - datetime.fromisoformat(bs) >= timedelta(minutes=DOWN_AFTER_MIN):
            new = cur - 1
            st["belowSince"] = now.isoformat(timespec="seconds") if new > measured else None
    else:
        st.pop("belowSince", None)
    changed = new != cur
    st.update(level=LEVELS[new], measured=LEVELS[m["score"]], em=m["em"], inputs=m["inputs"], phase=ph,
              at=now.isoformat(timespec="seconds"))
    if changed:
        st["since"] = now.isoformat(timespec="seconds")
        st["history"] = (st.get("history") or [])[-30:] + [dict(at=now.astimezone(ET).strftime("%H:%M"),
                                                               level=LEVELS[new], why=_why(m))]
    _save(state, st)
    return dict(st, changed=changed, up=new > cur)


def _why(m: dict) -> str:
    top = [r for r in m["inputs"] if r["level"] == LEVELS[m["score"]]]
    return "; ".join(r["text"] for r in top[:3]) or "quiet"


def current(state) -> dict:
    return _load(_p(state), {"level": "calm"})


def overnight_checkins(state) -> bool:
    """Timed Claude check-ins in the overnight session (20:00–04:00 ET): OFF unless the owner turns them on
    (rules setting 'overnight_checkins')."""
    try:
        from .rules import settings
        return bool(settings(state).get("overnight_checkins", False))
    except Exception:  # noqa: BLE001
        return False


def checkin_due(state, now: datetime | None = None) -> str | None:
    """Is a Claude check-in due now? Any open session: cadence by level; calm = fixed looks. -> reason or None."""
    now = now or datetime.now(timezone.utc)
    et = now.astimezone(ET)
    ph = phase(now)
    if ph == "closed":
        return None
    st = current(state)
    if st.get("key") and st["key"] != session_key(now):
        return None                                    # the meter hasn't read this session yet
    lvl = st.get("level") or "calm"
    try:
        from .sysctl import module_on as _mod_on
        if not _mod_on(state, "checkins"):             # switched off on the Controls screen
            return None
    except Exception:  # noqa: BLE001
        pass
    if ph == "overnight" and not overnight_checkins(state):
        # No timed check-ins 20:00–04:00 (Sunday's futures open included) unless the setting is on; tripwires,
        # shocks and alerts still wake Claude.
        return None
    last = st.get("lastCheckin")
    last_dt = datetime.fromisoformat(last) if last else None
    where = "" if ph == "regular" else f" — {ph}"
    pc = _paced(state, now)
    if lvl != "storm":
        try:
            from . import agentic as _ag
            from .config import AIConfig as _AC
            cap = int(_AC().dispatch_max_day or 0)
            if pc or (cap and _ag.runs_today(Path(state), now) >= cap):
                return None                            # past today's Claude budget / run cap: no check-ins
        except Exception:  # noqa: BLE001
            if pc:
                return None
    cad = _cadence(state, lvl, ph, pc)
    if pc and cad:
        where += " (paced: today's Claude target reached)"
    if cad:
        if ph == "regular" and et.time() < time(9, 35):
            return None                                # let the open print first
        if not last_dt or now - last_dt >= timedelta(minutes=cad):
            return f"{lvl}: every {cad} min{where}"
        return None
    if ph == "regular":
        slots = [] if _rounds(state, ph) else CALM_CHECKS
    else:
        from .mcal import is_trading_day
        slots = (OFF_CALM_CHECKS if is_trading_day(et) else []) + ([SUNDAY_OPEN_CHECK] if et.weekday() == 6 else [])
    for h, m in slots:                                 # calm: fixed looks
        slot = et.replace(hour=h, minute=m, second=0, microsecond=0)
        if slot <= et < slot + timedelta(minutes=20) and (not last_dt or last_dt < slot):
            return f"calm: {h:02d}:{m:02d} check-in{where}"
    return None


def next_checkin(state, now: datetime | None = None) -> datetime | None:
    """When the next timed check-in is due (None = none planned this session, e.g. overnight or a calm evening)."""
    now = now or datetime.now(timezone.utc)
    et = now.astimezone(ET)
    ph = phase(now)
    if ph == "closed" or (ph == "overnight" and not overnight_checkins(state)):
        return None
    st = current(state)
    lvl = st.get("level") or "calm"
    last = st.get("lastCheckin")
    last_dt = datetime.fromisoformat(last) if last else None
    cad = _cadence(state, lvl, ph, _paced(state, now))
    if cad:
        nxt = (last_dt + timedelta(minutes=cad)) if last_dt else now
        if ph == "regular":
            nxt = max(nxt, et.replace(hour=9, minute=35, second=0, microsecond=0).astimezone(timezone.utc))
        return max(nxt, now)
    if ph == "regular":
        slots = [] if _rounds(state, ph) else CALM_CHECKS
    else:
        from .mcal import is_trading_day
        slots = (OFF_CALM_CHECKS if is_trading_day(et) else []) + ([SUNDAY_OPEN_CHECK] if et.weekday() == 6 else [])
    for h, m in sorted(slots):
        slot = et.replace(hour=h, minute=m, second=0, microsecond=0)
        if slot + timedelta(minutes=20) > et and (not last_dt or last_dt < slot):
            return max(slot.astimezone(timezone.utc), now)
    return None


def fold_minutes(state, now: datetime | None = None) -> int | None:
    """Minutes to the next check-in if it's within FOLD_MIN (a time tripwire then rides with it), else None."""
    now = now or datetime.now(timezone.utc)
    nxt = next_checkin(state, now)
    if nxt is None:
        return None
    mins = (nxt - now).total_seconds() / 60
    return max(0, round(mins)) if mins <= FOLD_MIN else None


def mark_checkin(state, now: datetime | None = None, note: str = "") -> None:
    st = current(state)
    st["lastCheckin"] = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    if note:
        st["lastNote"] = note[:300]
    _save(state, st)


def cadence_text(level: str, ph: str | None, state=None) -> str:
    if state is not None and _rounds(state, ph or "regular"):
        c = ROUND_CADENCE_MIN.get(level)
        return "three decision rounds a day" + (f" + every {c} min" if c else "")
    if cadence_min(level, ph):
        return f"every {cadence_min(level, ph)} min"
    return "open, midday and close" if ph in (None, "regular") else "08:50 (pre-market)"


def doc(state) -> dict:
    st = current(state)
    lvl = st.get("level", "calm")
    return dict(asOf=st.get("at"), level=lvl, measured=st.get("measured"), phase=st.get("phase"),
                session=PHASE_TXT.get(st.get("phase") or "regular"),
                cadence=("off overnight — tripwires and shocks still wake Claude"
                         if st.get("phase") == "overnight" and not overnight_checkins(state)
                         else cadence_text(lvl, st.get("phase"), state)),
                normalMove=st.get("em"), inputs=st.get("inputs") or [], history=st.get("history") or [],
                floor=st.get("floor"), lastCheckin=st.get("lastCheckin"), lastNote=st.get("lastNote"),
                reference=st.get("ref"))


def line(state) -> str:
    st = current(state)
    lvl = st.get("level", "calm")
    why = "; ".join(r["text"] for r in (st.get("inputs") or []) if r["level"] == st.get("measured"))[:220]
    ph = st.get("phase") or "regular"
    where = "" if ph == "regular" else f" [{ph}]"
    return f"Session tempo {lvl.upper()}{where} ({doc(state)['cadence']} Claude check-ins). {why}".strip()


# ---------------------------------------------------------------- the watcher's tempo + tripwire cycle
def _fingerprint(quotes: dict, em: float, bridge, state, level: str) -> str:
    """What would make a check-in worth Claude's time: SPY moved a quarter of a normal move, a position or an order
    changed, a tripwire fired, the tempo level changed. Same print -> Claude is not called."""
    st = current(state)
    if (st.get("phase") or "regular") == "regular":
        q = quotes.get("SPY") or {}
        r = q.get("prevClose")
    else:                                               # off hours: S&P futures from the 16:00 close
        q = quotes.get("ES=F") or {}
        r = (st.get("ref") or {}).get("ES=F") or q.get("prevClose")
    bucket = round((q["last"] / r - 1) / (em * 0.25)) if q.get("last") and r else None
    snap = _load(Path(state) / "ibkr_live_snapshot.json", {})
    pos = sorted((str(p.get("symbol")), str(p.get("expiry") or ""), str(p.get("strike") or ""), float(p.get("qty") or 0))
                 for p in snap.get("all_positions") or [] if float(p.get("qty") or 0))
    orders = []
    try:
        orders = sorted(p["id"] for p in bridge.store.list(statuses=("proposed", "approved", "submitted"), limit=400)
                        if p["intent"].get("account") == "live")
    except Exception:  # noqa: BLE001
        pass
    from .tripwires import fired_last_hour
    return json.dumps([bucket, pos, orders, fired_last_hour(state), level], default=str)


def cycle(bridge, remote, now: datetime | None = None, log=print) -> dict:
    """Every watcher loop, every open session (regular, after hours, overnight, pre-market, Sunday futures):
    tripwires + the tempo meter + Claude's check-ins."""
    from . import agentic, tripwires
    from .stream import read as stream_read
    now = now or datetime.now(timezone.utc)
    et = now.astimezone(ET)
    out = dict(fired=0, checkin=None)
    ph = phase(now)
    if ph == "closed":
        return out
    state = Path(bridge.cfg.state_path)
    q = stream_read(state)
    if not q:
        return out
    book = None
    try:
        from .liveview import build
        book = build(state, q, now)
    except Exception:  # noqa: BLE001
        pass
    for t in tripwires.check(state, q, book, now):
        if t.get("then") and tripwires.act(bridge, remote, state, t, q, log):
            out["fired"] += 1                 # cost: the wire carried its own plan — no Claude run
            out["planned"] = out.get("planned", 0) + 1
            continue
        ev = tripwires.to_event(t)
        fold = fold_minutes(state, now) if t.get("kind") == "time" else None
        if fold is not None:                  # cost: a re-look timer next to a check-in rides with it
            ev["defer"] = True
            ev["body"] += f" (Held for the check-in due in {fold} min — one look for both.)"
        agentic.enqueue(state, ev)
        out["fired"] += 1
        log(f"tripwire fired: {tripwires.describe(t)} — {t.get('firedText')}"
            + (f" (rides with the check-in in {fold} min)" if fold is not None else ""))
    rs = None
    if ph == "regular":
        try:
            from .regime import load as rload
            rs = (rload(state) or {}).get("state")
        except Exception:  # noqa: BLE001
            rs = None
    try:
        from .overnight import load as oload
        ov = oload(state)
    except Exception:  # noqa: BLE001
        ov = None
    st = update(state, q, now, book, tripwires.fired_last_hour(state, now), rs, ov)
    out["level"] = st["level"]
    if st.get("changed"):
        log(f"tempo -> {st['level'].upper()} ({(st.get('history') or [{}])[-1].get('why', '')})")
        if remote is not None:
            try:
                if st.get("up") and st["level"] in ("stressed", "storm"):
                    remote.alert(f"Session tempo: {st['level'].upper()}",
                                 f"{(st.get('history') or [{}])[-1].get('why', '')}"
                                 f"{'' if ph == 'regular' else ' (' + ph + ')'}. Claude now checks "
                                 f"{doc(state)['cadence']}; tripwires sit closer.", "MARKET", "high", "market",
                                 book="real", route=False)
                remote.publish("tempo", doc(state))
            except Exception as e:  # noqa: BLE001
                log(f"tempo publish failed: {e}")
    elif remote is not None and (not st.get("pubAt") or (now - datetime.fromisoformat(st["pubAt"])).total_seconds() > 300):
        try:
            remote.publish("tempo", doc(state))
            cur = current(state)
            cur["pubAt"] = now.isoformat(timespec="seconds")
            _save(state, cur)
        except Exception:  # noqa: BLE001
            pass
    due = checkin_due(state, now)
    if due:
        lvl = st["level"]
        fp = _fingerprint(q, st.get("em") or 0.01, bridge, state, lvl)
        cur = current(state)
        held = agentic.pending_deferred(state)          # held news / timers wait for this look: never skip it then
        if (CADENCE_MIN.get(lvl) or 0) and cur.get("lastPrint") == fp and not held:
            mark_checkin(state, now, "nothing changed since the last look — Claude not called")
            out["checkin"] = "skipped"
        else:
            cur["lastPrint"] = fp
            _save(state, cur)
            agentic.enqueue(state, dict(
                title=f"Check-in (tempo {lvl.upper()})", ticker="MARKET", priority="normal", kind="market",
                body=f"{due}. {line(state)} Session now: {PHASE_TXT.get(ph, ph)}. Armed tripwires: "
                     f"{len(tripwires.armed(state))}." + (f" {held} held event(s) come with this look." if held else "")
                     + " Look at the whole book, act only where something changed or a plan is due, refresh your "
                     "tripwires."))
            mark_checkin(state, now, f"Claude called ({due})")
            out["checkin"] = due
            log(f"check-in queued ({due})")
    return out
