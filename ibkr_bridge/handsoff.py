"""Hands off: the owner can stop the system from closing or changing their positions, for all of them or for one
holding.

A holding marked hands off is left alone by every RULE and by Claude: no sells, trims or closes, no stop moves,
no new stops, no option exits placed for the owner's own options. What still acts:
  - the stop already resting at IBKR (it is IBKR's order, so it still fires),
  - the crash / shock protocol (rule 'crash'), the gap stop-chaser ('stop_gap'), the overnight stop
    ('night_stop'), the emergency line outside regular hours ('ext_emergency'),
  - the owner's own word: Sell now in the app, the kill switch, anything they ask Claude for in chat (meta asked
    / owner_word), their tap on a waiting order (the 'hands off:' text is a SOFT limit, overlimit.SOFT, so the tap
    waives it),
  - fixing stops that cover MORE shares than are held (they would open a short: a safety repair, not a move).

Two scopes, both from the Controls screen (app request kind 'control' -> live.process_requests ->
apply_request):
  symbols  one holding: {"SYM": {on, by, at, why}} (underlying symbol: covers its options too)
  mine     every holding the OWNER opened: no system buy for it in the store (an IBKR-app trade), or the buy
           came from their own request in chat (meta asked / owner_word, strategy ask). Whoever BOUGHT LAST owns
           the holding (the real fills in .state/journal/fills.json: no orderRef = the owner's IBKR app), so
           adding shares in the IBKR app turns a system holding into the owner's; transfers() alerts once. The
           owner's holdings get only a disaster stop (executor.py, rule 'own_disaster'); the crash protocol
           still acts on them.
State .state/handsoff.json.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .store import ET

# stop_refit: a stop for MORE shares than held would open a short; ext_emergency: the wider line outside regular hours
EMERGENCY_RULES = {"crash", "stop_gap", "night_stop", "stop_refit", "ext_emergency"}
OWNER_RULES = {"sell_now", "kill", "own_disaster"}         # own_disaster: the one stop the owner's own holdings get
EXIT_TYPES = ("stock_sell", "option_close", "put_spread_close", "debit_spread_close", "stock_stop", "option_stop",
              "server_stop")
OWNER_STRATEGIES = {"ask"}


def _path(state) -> Path:
    return Path(state) / "handsoff.json"


def load(state) -> dict:
    try:
        d = json.loads(_path(state).read_text())
    except Exception:  # noqa: BLE001
        d = {}
    d.setdefault("symbols", {})
    d.setdefault("mine", {"on": False})
    return d


def _save(state, d: dict):
    p = _path(state)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1, default=str))
    tmp.replace(p)


def _now() -> str:
    return datetime.now(ET).isoformat(timespec="minutes")


def set_symbol(state, symbol: str, on: bool, by: str = "Owner (app)", why: str = "") -> str:
    sym = str(symbol or "").upper().strip()
    if not sym:
        raise ValueError("which holding?")
    d = load(state)
    if on:
        d["symbols"][sym] = dict(on=True, by=by, at=_now(), why=str(why)[:200])
    else:
        d["symbols"].pop(sym, None)
    _save(state, d)
    return f"{sym}: hands off {'ON' if on else 'OFF'}"


def set_mine(state, on: bool, by: str = "Owner (app)", why: str = "") -> str:
    d = load(state)
    d["mine"] = dict(on=bool(on), by=by, at=_now(), why=str(why)[:200])
    _save(state, d)
    return f"hands off on positions you opened: {'ON' if on else 'OFF'}"


def _owner_entry(it: dict) -> bool:
    m = it.get("meta") or {}
    if m.get("owner_word"):
        return True
    if m.get("auto") or m.get("claude_decided"):               # Claude's own buy is not opened by the owner
        return False
    return bool(m.get("asked")) or str(m.get("strategy") or "") in OWNER_STRATEGIES


_FILLS: dict = {}


def _fills(state) -> list[dict]:
    p = Path(state) / "journal" / "fills.json"
    try:
        ver = p.stat().st_mtime
    except OSError:
        return []
    hit = _FILLS.get(str(p))
    if hit and hit[0] == ver:
        return hit[1]
    try:
        j = json.loads(p.read_text())
    except Exception:  # noqa: BLE001
        return hit[1] if hit else []         # a read during a write: keep the last good rows, never flip owners
    rows = list(j.values()) if isinstance(j, dict) else list(j or [])
    _FILLS[str(p)] = (ver, rows)
    return rows


def last_buyer(state, store, symbol: str) -> str | None:
    """Who bought this STOCK holding LAST, from the real STOCK fills: 'owner' (the owner: no orderRef = their IBKR app,
    or a system order they asked for), 'system', or None when the fills don't show a buy (then the store decides).
    Option fills never count: they say nothing about who owns the shares."""
    sym = str(symbol or "").upper()
    best = None
    for f in _fills(state):
        if f.get("book") != "real" or str(f.get("sym") or "").upper() != sym:
            continue
        if not str(f.get("side") or "").upper().startswith("B") or str(f.get("sec") or "").upper() != "STK":
            continue
        try:
            q_, px_ = float(f.get("qty") or 0), float(f.get("px") or 0)
        except (TypeError, ValueError):
            q_, px_ = 0.0, 0.0
        if not f.get("ref") and 0 < q_ < 1 and q_ * px_ < 25:
            continue                          # IBKR's dividend reinvestment is not the owner's buy
        t = str(f.get("t") or "")
        if best is None or t > best[0]:
            best = (t, f.get("ref"))
    if best is None:
        return None
    ref = best[1]
    if not ref:
        return "owner"
    try:
        p = store.get(str(ref)) if store is not None else None
    except Exception:  # noqa: BLE001
        p = None
    if not p:
        return None
    return "owner" if _owner_entry(p["intent"]) else "system"


def opened_by_owner(store, symbol: str, state=None) -> bool:
    """Whoever bought last (from the real fills, when state is given); else: no filled system buy for this symbol
    (= the owner bought it in IBKR), or the newest one came from the owner's own ask."""
    sym = str(symbol or "").upper()
    if state is not None:
        who = last_buyer(state, store, sym)
        if who is not None:
            return who == "owner"
    if store is None:
        return True
    try:
        newest = _newest_live_buys(store)
    except Exception:  # noqa: BLE001
        return False
    it = newest.get(sym)
    return True if it is None else _owner_entry(it)


_NEWEST: dict = {}


def _newest_live_buys(store) -> dict:
    """{symbol: the newest filled live entry intent}. One scan per 30 s: rescanning all filled orders once per holding
    costs too much CPU."""
    import time as _t
    try:                                     # any write (this or another process) -> recompute
        ver = (store.db.execute("PRAGMA data_version").fetchone()[0], store.db.total_changes, id(store.db))
    except Exception:  # noqa: BLE001
        ver = None
    hit = _NEWEST.get(id(store))
    if hit and ver is not None and hit[2] == ver and _t.time() - hit[0] < 30:
        return hit[1]
    out: dict = {}
    for p in store.list(statuses=("filled",), limit=3000):              # newest first
        it = p["intent"]
        if it.get("account") != "live" or it.get("type") not in ("stock_buy", "option_buy", "debit_spread_open"):
            continue
        if (it.get("meta") or {}).get("hedge"):
            continue                    # the system's hedge on SPY says nothing about who owns the SPY shares
        out.setdefault(str(it.get("symbol", "")).upper(), it)
    _NEWEST[id(store)] = (_t.time(), out, ver)
    return out


def active(state, symbol: str, store=None) -> str | None:
    """Why this holding is hands off right now (or None)."""
    sym = str(symbol or "").upper()
    d = load(state)
    s = d["symbols"].get(sym)
    if s and s.get("on"):
        return f"{sym} is hands off (set {str(s.get('at') or '')[:16]})"
    if (d.get("mine") or {}).get("on") and opened_by_owner(store, sym, state):
        return f"{sym} is yours and 'hands off my positions' is on"
    return None


def symbol_off(state, symbol: str) -> str | None:
    """Only an explicit hands-off on this one holding (the owner's choice on the Controls screen) — not 'mine'."""
    sym = str(symbol or "").upper()
    s = load(state)["symbols"].get(sym)
    return f"{sym} is hands off (set {str(s.get('at') or '')[:16]})" if s and s.get("on") else None


def is_owner(state, symbol: str, store=None) -> bool:
    """'mine' is on and this holding is the owner's: the system manages only its own; the owner's
    get a disaster stop."""
    return bool((load(state).get("mine") or {}).get("on")) and opened_by_owner(store, symbol, state)


def transfers(state, store, held: list[str], now: datetime | None = None) -> list[str]:
    """Held symbols that turned from the system's to the owner's since the last pass (an add in the IBKR app).
    Remembered in .state/handsoff_owners.json; the first pass only records. Never raises."""
    try:
        if not (load(state).get("mine") or {}).get("on"):
            return []
        p = Path(state) / "handsoff_owners.json"
        try:
            prev = json.loads(p.read_text())
        except Exception:  # noqa: BLE001
            prev = None
        cur = {s: ("owner" if opened_by_owner(store, s, state) else "system") for s in sorted({str(x).upper() for x in held})}
        out = [] if prev is None else [s for s, w in cur.items() if w == "owner" and prev.get(s) == "system"]
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(cur))
        tmp.replace(p)
        return out
    except Exception:  # noqa: BLE001
        return []


def exempt(intent: dict, by: str | None = None) -> bool:
    m = intent.get("meta") or {}
    from .owner import is_owner
    if by and is_owner(by):
        return True
    if m.get("owner_word") or m.get("kill_request"):
        return True
    if m.get("asked") and not m.get("auto") and not m.get("claude_decided"):
        return True                           # the owner's own chat request, not an order Claude made by itself
    rule = str(m.get("rule") or "")
    return rule in EMERGENCY_RULES or rule in OWNER_RULES


def violation(state, intent: dict, store=None) -> str | None:
    """A live exit / stop change on a hands-off holding that isn't an emergency or the owner's own word -> why it's
    refused. Starts with 'hands off:' (overlimit SOFT: the owner's tap on the waiting order still sends it)."""
    if intent.get("account") != "live" or intent.get("type") not in EXIT_TYPES or exempt(intent):
        return None
    if (intent.get("meta") or {}).get("system_plan") or (intent.get("meta") or {}).get("rule") == "stop_topup":
        # the system's own option plan, and a stop for the owner's shares that have none (stop_topup): only
        why = symbol_off(state, intent.get("symbol"))     # an explicit hands-off on this one name stops them —
    else:                                                  # 'hands off my positions' doesn't
        why = active(state, intent.get("symbol"), store)
    if not why:
        return None
    return f"hands off: {why} — the system doesn't sell or move its stop (emergencies and your own word still can)"


def summary(state, store=None, held: list[str] | None = None) -> dict:
    """For the Controls doc: the switches + which held symbols are hands off right now."""
    d = load(state)
    out = dict(mine=d.get("mine") or {"on": False}, symbols=d["symbols"], heldOff=[])
    for s in held or []:
        if active(state, s, store):
            out["heldOff"].append(s)
    return out


def apply_request(state, note: dict, by: str = "Owner (app)") -> str:
    """App request {'what': 'handsoff', 'symbol': 'KO' | '*mine*', 'on': true}."""
    sym = str(note.get("symbol") or "")
    on = bool(note.get("on"))
    if sym in ("*mine*", "MINE", "*"):
        return set_mine(state, on, by=by)
    return set_symbol(state, sym, on, by=by)

