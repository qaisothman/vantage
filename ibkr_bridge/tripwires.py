"""Tripwires: Claude decides, then leaves its own wake-up conditions; cheap code watches them.

Kinds (all checked every watcher loop from the IBKR stream, 04:00–20:00 ET, no AI):
  price   symbol crosses `above` / `below`
  moves   same, but written in NORMAL MOVES of the day (tempo.normal_move): 'SPY moves 1 normal move from 600'
          -> converted to price levels when set, so a calm day's wire sits closer than a storm day's
  pnl     a held position's open P&L crosses `below_pct` / `above_pct`; symbol ACCOUNT = today's account P&L
  time    at HH:MM ET ("check the 180 bid again at 15:30")
A fired tripwire goes to Claude's dispatcher (agentic.enqueue, urgent) with the note Claude wrote when it
set it: why, and what it planned to do. A wire that carries `then` is carried out by code with NO Claude
run, to save cost: then.action 'note' = a silent inbox line; 'buy' / 'sell' = the order is prepared like an
alert plan (engine-sized, reviewed at the one door, the owner's tap or the standing rules).
If the plan can't be carried out, the wire wakes Claude like a wire without `then`. Fired wires count into
the tempo meter. Expire at 20:00 ET unless `expires` given.
State .state/tripwires.json (fcntl lock: chat, dispatcher and watcher all write it).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import trace

ET = ZoneInfo("America/New_York")
KINDS = ("price", "moves", "pnl", "time")
MAX_ARMED = 40
NASDAQ_SCALE = 1.25  # the Nasdaq moves more than the S&P 500, which the normal move is measured on
MAX_TIME_DAY = 3     # "check again at 10:05" timers Claude sets for itself — each one is a paid run
FUT_ALIAS = {"ES": "ES=F", "/ES": "ES=F", "MES": "ES=F", "ES1!": "ES=F", "NQ": "NQ=F", "/NQ": "NQ=F", "MNQ": "NQ=F",
             "NQ1!": "NQ=F"}                    # futures are streamed 23 h a day under the Yahoo-style keys


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return d


def _ny_day(iso) -> str:
    try:
        return datetime.fromisoformat(str(iso)).astimezone(ET).date().isoformat()
    except Exception:  # noqa: BLE001
        return ""


@contextmanager
def _locked(state):
    p = Path(state) / "tripwires.json"
    with open(Path(state) / "tripwires.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            rows = _load(p, [])
            yield rows
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(rows[-300:], indent=1, default=str))
            tmp.replace(p)
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def armed(state) -> list[dict]:
    return [t for t in _load(Path(state) / "tripwires.json", []) if t.get("status") == "armed"]


def _expiry(expires: str | None, now: datetime) -> str:
    et = now.astimezone(ET)
    if expires:
        if len(expires) <= 5 and ":" in expires:
            h, m = (int(x) for x in expires.split(":"))
            t = et.replace(hour=h, minute=m, second=0, microsecond=0)
            if t <= et:                                # "09:30" said at 22:00 = tomorrow's (next weekday) 09:30
                t += timedelta(days=1)
                while t.weekday() >= 5 and not (t.weekday() == 6 and h >= 18):
                    t += timedelta(days=1)
            return t.isoformat(timespec="minutes")
        return datetime.fromisoformat(expires).isoformat(timespec="minutes")
    end = et.replace(hour=20, minute=0, second=0, microsecond=0)
    if et >= end:
        end += timedelta(days=1)
    return end.isoformat(timespec="minutes")


def add(state, kind: str, symbol: str = "", above=None, below=None, moves=None, ref=None, em=None,
        below_pct=None, above_pct=None, at: str | None = None, why: str = "", plan: str = "",
        by: str = "claude", expires: str | None = None, now: datetime | None = None,
        then: dict | None = None) -> dict:
    """Arm one tripwire. `moves` + `ref` (+ the day's normal move `em`) become price levels now."""
    now = now or datetime.now(timezone.utc)
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    sym = str(symbol or "").upper().strip()
    sym = FUT_ALIAS.get(sym, sym)
    row = dict(kind=kind, symbol=sym or ("TIME" if kind == "time" else ""), why=str(why)[:300],
               plan=str(plan)[:400], by=by, status="armed", set=now.isoformat(timespec="seconds"),
               expires=_expiry(expires, now))
    if then:
        row["trace"] = trace.here()                      # its order comes later, from another run
    if kind in ("price", "moves"):
        if not sym:
            raise ValueError("price/moves tripwires need a symbol")
        if kind == "moves":
            if moves is None or ref is None:
                raise ValueError("moves tripwire needs moves and ref (the price it is measured from)")
            from .tempo import normal_move
            scale = NASDAQ_SCALE if sym in ("QQQ", "NQ=F") else 1.0
            step = float(em or normal_move({})) * scale * abs(float(moves))
            above, below = round(float(ref) * (1 + step), 2), round(float(ref) * (1 - step), 2)
            row.update(moves=float(moves), ref=float(ref))
        if above is None and below is None:
            raise ValueError("give above and/or below")
        row.update(above=float(above) if above is not None else None, below=float(below) if below is not None else None)
    elif kind == "pnl":
        if below_pct is None and above_pct is None:
            raise ValueError("pnl tripwire needs below_pct and/or above_pct")
        row.update(symbol=sym or "ACCOUNT", below_pct=below_pct, above_pct=above_pct)
    elif kind == "time":
        if not at:
            raise ValueError("time tripwire needs at (HH:MM ET)")
        row["at"] = _expiry(at, now)
        row["expires"] = (datetime.fromisoformat(row["at"]) + timedelta(minutes=30)).isoformat(timespec="minutes")
    if then:
        row["then"] = clean_then(then, kind)
    same = {k: row.get(k) for k in ("kind", "symbol", "above", "below", "below_pct", "above_pct", "at", "set", "then")}
    row["id"] = hashlib.sha1(json.dumps(same).encode()).hexdigest()[:6]
    with _locked(state) as rows:
        live = [r for r in rows if r.get("status") == "armed"]
        if len(live) >= MAX_ARMED:
            raise ValueError(f"{MAX_ARMED} tripwires already armed — remove some first")
        from .owner import is_owner
        if kind == "time" and not is_owner(by):
            day = now.astimezone(ET).date().isoformat()
            mine = [r for r in rows if r.get("kind") == "time" and not is_owner(r.get("by"))
                    and _ny_day(r.get("set")) == day]
            if len(mine) >= MAX_TIME_DAY:
                raise ValueError(f"{MAX_TIME_DAY} time tripwires already set today — the next check-in looks again; "
                                 "use a price tripwire (with `then`) for anything that depends on a level")
        rows.append(row)
    return row


THEN_KEYS = ("action", "symbol", "limits", "limit", "qty", "stop", "conviction", "tif", "invalid_below", "invalid_above",
             "why")


def clean_then(then: dict, kind: str) -> dict:
    """The plan a wire carries out by itself. note = just log it; buy / sell = prepare that order (price wires only)."""
    act = str((then or {}).get("action") or "").lower()
    if act not in ("note", "buy", "sell"):
        raise ValueError("then.action must be note, buy or sell")
    if act == "note":
        return {"action": "note", "why": str(then.get("why") or "")[:300]}
    if kind not in ("price", "moves"):
        raise ValueError("an order plan needs a price tripwire (kind price or moves)")
    if act == "buy" and not (then.get("limits") or then.get("limit")):
        raise ValueError("a buy plan needs limits (bids)")
    if act == "sell" and not (then.get("qty") and then.get("limit")):
        raise ValueError("a sell plan needs qty and limit")
    if then.get("symbol") is not None:
        sy = str(then["symbol"]).upper().strip()
        if act == "sell" or not sy.replace("-", "").replace(".", "").isalnum() or len(sy) > 10:
            raise ValueError("then.symbol: a ticker, buys only (a sale sells the wire's own ticker)")
        then = {**then, "symbol": sy}
    return {k: then[k] for k in THEN_KEYS if then.get(k) is not None} | {"action": act}


def then_text(t: dict) -> str:
    p = t.get("then") or {}
    if not p:
        return ""
    if p["action"] == "note":
        return "then: note it, no wake-up"
    bids = p.get("limits") or [p.get("limit")]
    return (f"then: prepare {p['action'].upper()} " + "/".join(f"{float(b):g}" for b in bids if b)
            + (f" x{p['qty']}" if p.get("qty") else "") + (f", stop idea {float(p['stop']):g}" if p.get("stop") else ""))


def act(bridge, remote, state, t: dict, quotes: dict, log=print) -> bool:
    """Carry out a fired wire's own plan without Claude. -> True when handled (False = wake Claude instead)."""
    plan = t.get("then") or {}
    what = f"{describe(t)} — {t.get('firedText')}"
    try:
        if plan.get("action") == "note":
            if remote:
                remote.alert(f"Tripwire noted: {describe(t)}", f"{t.get('firedText')}. {t.get('why') or ''} "
                             f"{plan.get('why') or t.get('plan') or ''}".strip(), t.get("symbol") or "MARKET",
                             "normal", "market", book="real", push=False, route=False)
            _mark(state, t, "noted")
            return True
        if plan.get("action") not in ("buy", "sell") or bridge is None:
            return False
        px = (quotes.get(t.get("symbol")) or {}).get("last")
        if not px:
            return False
        lvl = t["above"] if t.get("above") is not None and px >= float(t["above"]) else t.get("below")
        from .agent import _fire_plan
        from .owner import is_owner
        x = {"id": f"wire-{t['id']}", "symbol": t["symbol"], "then": plan,
             "question": f"tripwire {describe(t)}: {t.get('why') or ''}"[:300],
             "by_owner": is_owner(t.get("by"))}              # armed in the owner's chat = their plan; Claude's own wire is not
        try:
            status, lines = _fire_plan(bridge, Path(state), x, float(px), lvl, log)
        except Exception as e:  # noqa: BLE001
            if not x.get("orderIds"):
                raise                                   # nothing exists: Claude is woken
            status, lines = f"part of the plan is ready to approve; the rest failed: {e}", []
        ready = bool(x.get("orderIds"))
        if not ready and not _owner(t) and (x.get("badPlan") or (not lines and not status.startswith("not prepared"))):
            return False                                # prices of another ticker, or no clear reason: Claude looks
        try:                                            # the orders exist: a failed note / push never makes them again
            _mark(state, t, status, lines)
            if remote:
                title = f"{t['symbol']} hit {lvl:g} — " + ("order ready to approve" if ready else "no order")
                body = (f"{t.get('firedText')}. Planned when the tripwire was set: {t.get('why') or '—'}\n"
                        + ("\n".join(lines) if lines else status))
                # a planned SALE that didn't come out, or the owner's own wire, rings too — silence there reads as "done"
                ring = ready or plan["action"] == "sell" or _owner(t)
                remote.alert(title, body, t["symbol"], "high" if ring else "normal", "orders" if ring else "market",
                             book="real", push=ring, route=False)
        except Exception as e:  # noqa: BLE001
            log(f"tripwire plan {what}: {status}, push failed: {e}")
        log(f"tripwire plan {what}: {status}")
        return True
    except Exception as e:  # noqa: BLE001
        log(f"tripwire plan failed ({what}): {e} — waking Claude")
        return False


def _owner(t: dict) -> bool:
    from .owner import is_owner
    return is_owner(t.get("by"))


def _mark(state, t: dict, status: str, lines: list | None = None) -> None:
    with _locked(state) as rows:
        for r in rows:
            if r.get("id") == t.get("id") and r.get("status") == "fired":
                r.update(planStatus=status, planLines=lines or [])


def remove(state, tid: str) -> bool:
    with _locked(state) as rows:
        for r in rows:
            if r.get("id") == tid and r.get("status") == "armed":
                r.update(status="removed", removed=datetime.now(ET).isoformat(timespec="minutes"))
                return True
    return False


def describe(t: dict) -> str:
    s = t.get("symbol")
    if t["kind"] in ("price", "moves"):
        parts = []
        if t.get("above") is not None:
            parts.append(f"above {t['above']:g}")
        if t.get("below") is not None:
            parts.append(f"below {t['below']:g}")
        extra = f" ({t['moves']:g} normal move from {t['ref']:g})" if t["kind"] == "moves" else ""
        return f"{s} " + " or ".join(parts) + extra
    if t["kind"] == "pnl":
        bits = []
        if t.get("below_pct") is not None:
            bits.append(f"under {t['below_pct']:+.1f}%")
        if t.get("above_pct") is not None:
            bits.append(f"over {t['above_pct']:+.1f}%")
        return f"{'account today' if s == 'ACCOUNT' else s + ' open P&L'} " + " or ".join(bits)
    return f"time {str(t.get('at', ''))[11:16]} ET"


def _fire(t: dict, now: datetime, what: str):
    t.update(status="fired", fired=now.isoformat(timespec="seconds"), firedText=what)


def check(state, quotes: dict, book: dict | None = None, now: datetime | None = None) -> list[dict]:
    """One pass over armed wires. quotes = stream {SYM: {last,...}}; book = liveview doc (positions, dayPnl, netLiq).
    -> fired rows (already marked)."""
    now = now or datetime.now(timezone.utc)
    nowi = now.astimezone(ET).isoformat(timespec="minutes")
    fired = []
    if not (Path(state) / "tripwires.json").exists():
        return fired
    with _locked(state) as rows:
        pos = {str(r.get("symbol", "")).upper(): r for r in (book or {}).get("positions") or []
               if r.get("secType") == "STK"}
        for t in rows:
            if t.get("status") != "armed":
                continue
            if t.get("expires") and str(t["expires"]) < nowi and t["kind"] != "time":
                t["status"] = "expired"
                continue
            k, s = t["kind"], t.get("symbol")
            if k in ("price", "moves"):
                px = (quotes.get(s) or {}).get("last")
                if not px:
                    continue
                if t.get("above") is not None and px >= t["above"]:
                    _fire(t, now, f"{s} {px:.2f} ≥ {t['above']:g}")
                elif t.get("below") is not None and px <= t["below"]:
                    _fire(t, now, f"{s} {px:.2f} ≤ {t['below']:g}")
            elif k == "pnl":
                if s == "ACCOUNT":
                    nl, d = (book or {}).get("netLiq"), (book or {}).get("dayPnl")
                    x = (float(d) / float(nl) * 100) if nl and d is not None else None
                else:
                    r = pos.get(s)
                    x = (float(r["openPct"]) * 100) if r and r.get("openPct") is not None else None
                if x is None:
                    continue
                if t.get("below_pct") is not None and x <= float(t["below_pct"]):
                    _fire(t, now, f"{describe(t)} — now {x:+.1f}%")
                elif t.get("above_pct") is not None and x >= float(t["above_pct"]):
                    _fire(t, now, f"{describe(t)} — now {x:+.1f}%")
            elif k == "time":
                if str(t.get("at")) <= nowi:
                    if t.get("expires") and str(t["expires"]) < nowi:
                        t["status"] = "expired"
                    else:
                        _fire(t, now, f"it's {nowi[11:16]} ET")
            if t.get("status") == "fired":
                fired.append(dict(t))
    return fired


def fired_last_hour(state, now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    cut = (now - timedelta(hours=1)).isoformat(timespec="seconds")
    return sum(1 for t in _load(Path(state) / "tripwires.json", []) if t.get("status") == "fired"
               and str(t.get("fired", "")) >= cut and t.get("kind") != "time"
               and (t.get("then") or {}).get("action") != "note")


def to_event(t: dict) -> dict:
    """A fired wire as a dispatcher event (agentic.enqueue)."""
    try:
        when = datetime.fromisoformat(t["set"]).astimezone(ET).strftime("%H:%M ET")
    except (KeyError, ValueError, TypeError):
        when = "earlier"
    body = (f"{t.get('firedText')}. You set this at {when} because: {t.get('why') or '—'}. "
            f"Your plan then: {t.get('plan') or '—'}. Re-check live (quote, chart, portfolio, news) and do the plan, "
            "a better version, or say why not — then set the next tripwires.")
    return dict(title=f"Tripwire: {describe(t)}", body=body[:1500], ticker=t.get("symbol") or "MARKET",
                priority="high", kind="market", tripwire=t.get("id"), by_owner=_owner(t),
                sale=(t.get("then") or {}).get("action") == "sell")
