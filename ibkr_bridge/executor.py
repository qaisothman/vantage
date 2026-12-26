"""Positions executor: one owner and one exit per holding.

Several rules can sell or re-stop the same shares: crash protocol, overnight trim, guard, gap guard, night stop, stop
check, the plan's exits, Claude's decisions, the owner's own orders. Without arbitration they could sell the same
shares more than once or leave a holding without a stop.

1. EXIT ARBITRATION: every REAL stock sell is ranked when it is proposed (Bridge.propose):
     P0 owner's word    sell_now / kill switch / the owner's chat ask
     P1 emergency       crash protocol, night stop, gapped stop, the emergency line outside regular hours, earnings
                        exit, the stop check's max-loss sell
     P2 plan / Claude   the exit of the strategy that owns the position, and Claude's own judgement
     P3 opinion         rules without a view of the whole position: overnight trim, guard
   · ONE exit at a time: a new sell for a stock that already has a waiting one keeps the higher priority: the
     lower one is withdrawn ("replaced by …") or the new one refused. Working sells at IBKR are covered by
     Bridge._exit_overlap (never more than held).
   · ROOM: an opinion (P3) sell can't hit a position in its first sessions (room.BREATH_CLOSES): its stop
     protects it; emergencies, Claude and the owner's word still can.
2. AUTO-FIX (protect process, every 60 s from 04:00 to 20:15 on trading days): the positions board's dangers,
   seen on two passes in a row with a fresh snapshot:
   · shares held with NO stop at IBKR -> a stock_stop at the plan's level (the stop it was bought with, else
     the stop check's level, else cost - stops.HELD_RANGES daily ranges, at most stops.HELD_MAX), never within
     max(1 daily range, 2%) of the price; standing 'exits' + Claude's check place it. A price already under that
     level -> Claude's dispatcher decides (no blind sell).
   · stops for MORE shares than held -> resized to what is held (stopmove.fit_to_held).
   · sells for more than held -> the lowest-priority WAITING sells are withdrawn until it fits; working ones ->
     Claude.
   One push per pass that changed something. State .state/executor.json.
"""
from __future__ import annotations

import json
import math
import time as _time
from datetime import datetime, time, timezone
from pathlib import Path

from .stops import HELD_MAX, HELD_RANGES
from .store import ET

P0, P1, P2, P3 = 0, 1, 2, 3
LABEL = {P0: "your word", P1: "emergency", P2: "plan / Claude", P3: "opinion"}
OWNER = {"sell_now", "kill"}
EMERGENCY = {"crash", "night_stop", "stop_gap", "earnings_exit", "stop", "stop_check", "ext_emergency"}
OPINION = {"overnight_trim", "guard"}
CONFIRM_S = 90           # a danger must be seen twice, this far apart, before the executor acts
EVERY_S = 60
ACT_GAP_S = 600          # the same danger is acted on at most this often
NO_STOP_ROOM = 0.02      # a stop put back is never closer to the price than this (or one daily range)
_LAST = {"t": 0.0}


def _load(p, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def priority(intent: dict) -> int:
    """P0..P3 for a real-money exit. (pure)"""
    m = intent.get("meta") or {}
    rule = str(m.get("rule") or "")
    if rule in OWNER or m.get("kill_request") or m.get("owner_word") or \
            m.get("asked") and not m.get("claude_decided") and not m.get("auto"):
        return P0
    if rule in EMERGENCY:
        return P1
    if rule in OPINION:
        return P3
    return P2


def _waiting_sells(store, sym: str, account: str | None) -> list[dict]:
    out = []
    for p in store.list(statuses=("proposed",), limit=400):
        it = p["intent"]
        if it.get("account") != "live" or it.get("type") != "stock_sell" or str(it.get("symbol", "")).upper() != sym:
            continue
        if account and it.get("ibkr_account") and it["ibkr_account"] != account:
            continue
        if (it.get("meta") or {}).get("over_limit"):
            continue                           # parked for the owner's tap (owners.py): takes no exit slot
        try:                                   # a sell the one door refused will not go out by itself:
            if store.events_for(p["id"], "claude_no"):      # it must not block the exit that follows
                continue
        except Exception:  # noqa: BLE001
            pass
        out.append(p)
    return out


def room_violation(bridge, intent: dict, now: datetime) -> list[str]:
    """The P3 room rule alone (no side effects): an opinion sale can't hit a position in its first sessions."""
    try:
        if priority(intent) != P3:
            return []
        sym = str(intent.get("symbol", "")).upper()
        rule = (intent.get("meta") or {}).get("rule") or (intent.get("meta") or {}).get("strategy") or "a sell"
        from .room import last_buy, closes_since, _fills, BREATH_CLOSES
        lb = last_buy(_fills(Path(bridge.cfg.state_path)), sym)
        if lb and closes_since(lb["t"], now) < BREATH_CLOSES:
            return [f"room: {sym} was bought {datetime.fromisoformat(lb['t']).astimezone(ET):%a %H:%M} — a "
                    f"{rule} sell can't hit a position in its first {BREATH_CLOSES} sessions; its stop protects it "
                    "(Claude or your word still can sell it)"]
    except Exception:  # noqa: BLE001
        return []
    return []


def arbitrate(bridge, intent: dict, now: datetime) -> list[str]:
    """Called by Bridge.propose for a REAL stock_sell that passed the checks. Withdraws lower-priority waiting sells
    for the same stock and returns a violation when this one must not go in. Never raises."""
    try:
        sym = str(intent.get("symbol", "")).upper()
        pr = priority(intent)
        rule = (intent.get("meta") or {}).get("rule") or (intent.get("meta") or {}).get("strategy") or "a sell"
        early = room_violation(bridge, intent, now)
        if early:
            return early
        for p in _waiting_sells(bridge.store, sym, intent.get("ibkr_account")):
            other = priority(p["intent"])
            om = p["intent"].get("meta") or {}
            orule = om.get("rule") or om.get("strategy") or "a sell"
            if pr < other:
                bridge.store.set_status(p["id"], "rejected", f"replaced by a higher-priority exit ({rule}, "
                                                             f"{LABEL[pr]}) — one exit per holding", now=now)
                bridge.store.log(p["id"], "replaced", {"by": rule, "priority": pr}, now)
                bridge.store.db.commit()
            else:
                return [f"one exit per holding: a {orule} sell for {sym} ({LABEL[other]}) is already waiting — this "
                        f"{rule} sell ({LABEL[pr]}) doesn't go in on top of it"]
    except Exception:  # noqa: BLE001 — arbitration never blocks an exit by crashing
        return []
    return []


# ---------------------------------------------------------------- auto-fix
def _refused_claude_down(store, p: dict) -> bool:
    """A waiting stop the one door refused only because Claude couldn't be reached, and the owner hasn't touched."""
    if p["status"] != "proposed":
        return False
    evs = store.events_for(p["id"])
    if any(e.get("kind") in ("app_approve", "approved") for e in evs):
        return False
    nos = [str(e.get("detail") or "") for e in evs if e.get("kind") == "claude_no"]
    return bool(nos) and all(n.startswith("Claude unavailable") for n in nos)


RESTORES_DAY = 3         # proposals to put one holding's stop back, per New York day
RESTORE_RULES = ("executor_restore", "own_disaster")    # the disaster stop of the owner's holdings counts the same
TOPUP_MAX_DAY = 3          # top-up stops (stop_topup) per holding per New York day


def _top_up(bridge, state: Path, st: dict, row: dict, now: datetime, et: datetime) -> tuple[str | None, str | None]:
    """A holding whose stops cover only SOME of its whole shares gets one more stop for the rest, at the HIGHEST stop
    already resting. The working stop is never cancelled or moved (no moment without protection, nothing lowered);
    the broker re-counts at IBKR and adds only what no stop or sale covers.
    -> (line for the push, question for the owner / Claude)."""
    sym = row["symbol"]
    key = f"{sym}|undercover"
    day = et.date().isoformat()
    handed = st.setdefault("handed", {})

    def ask(text: str, tag: str):
        if handed.get(f"{key}|{tag}") == day:
            return None, None
        handed[f"{key}|{tag}"] = day
        return None, text

    held = int(math.floor(float(row.get("qty") or 0) + 1e-9))
    covered = float(row.get("stopQty") or 0)
    gap = int(math.floor(held - covered - float(row.get("workingSells") or 0)
                         - float(row.get("buyStopsLive") or 0) + 1e-9))   # a partly filled buy's stop can sell too
    if gap < 1 or covered <= 0:
        return None, None                          # a working sale covers the rest / no stop at all (nostop path)
    if float(row.get("waitingSells") or 0) > 0:
        return None, None                          # a sale is waiting: what it does to the stops decides first
    from .handsoff import symbol_off
    if symbol_off(state, sym):
        return None, None                          # the owner marked this holding hands off
    from .stopchase import selling
    if selling(state, sym):
        return None, None                          # its stop is being turned into a sale right now
    for p in bridge.store.list(statuses=("proposed", "approved"), limit=300):
        it = p["intent"]
        if it.get("account") == "live" and it.get("type") == "stock_stop" and \
                str(it.get("symbol", "")).upper() == sym:
            return None, None                      # a stop for it already waits for the one door / a tap
    if int(row.get("trailStops") or 0):
        return ask(f"{sym}: {gap} of {held} shares have no stop; the working one is a trailing stop, so its level "
                   "can't be copied — add a stop for the rest yourself", "trail")
    if int(row.get("handStops") or 0):
        # a system stop next to one placed by hand could never be cut back later (fit_to_held leaves hand-placed
        # stops alone): selling shares in the IBKR app would then leave stops for more than held
        return ask(f"{sym}: {gap} of {held} shares have no stop; the working stop was placed by hand in IBKR — "
                   "change that one to cover all shares there", "hand")
    level = round(float(row.get("stopAtIBKR") or 0), 2)
    px = float(row.get("last") or 0)
    if level <= 0:
        return None, None
    room = max(_atr_frac(state, sym) * px, NO_STOP_ROOM * px) if px else 0.0
    if not px or level >= px - room:
        # room rule: new shares (often the owner's own add) never get a stop inside one day's move
        return ask(f"{sym}: {gap} of {held} shares have no stop and the working stop {level:.2f} is within a day's "
                   f"move of the price {px:.2f} — no stop copied onto them; decide it yourself", "price")
    n = st.setdefault("topups", {}).setdefault(day, {})
    for d_ in [d for d in st["topups"] if d != day]:
        st["topups"].pop(d_, None)
    if int(n.get(sym) or 0) >= TOPUP_MAX_DAY:
        return ask(f"{sym}: {gap} of {held} shares still have no stop after {TOPUP_MAX_DAY} tries today — "
                   "check it in IBKR", "cap")
    n[sym] = int(n.get(sym) or 0) + 1
    it = dict(type="stock_stop", symbol=sym, qty=gap, stop=level, limit=level, add_only=True, account="live",
              purpose="sleeve", meta={"strategy": "protect", "rule": "stop_topup"},
              rationale=(f"STOP FOR UNCOVERED SHARES: {held} {sym} held, the working stop covers {covered:g}. This adds "
                         f"a stop for the other {gap} at the same {level:.2f} ({level / px - 1:+.1%} from {px:.2f}); "
                         "the working stop stays exactly as it is."))
    if row.get("account"):
        it["ibkr_account"] = row["account"]
    p = bridge.propose(it, now=now)
    return (f"{sym}: stop {level:.2f} added for the {gap} share(s) with none ({covered:g} of {held} were stopped) — "
            + ("Claude checks it, then it's placed" if p["status"] == "proposed"
               else f"refused: {p.get('message') or p['status']}")), None


def last_stops(st: dict, snap: dict) -> None:
    """Remember the highest stop that rests for every holding, so a stop that vanishes comes back where it was (a
    raised stop is not in the buy's own order). Only from a read that saw the orders."""
    if snap.get("orders_ok") is False:
        return
    buys = {o.get("order_id") for o in snap.get("open_orders") or [] if o.get("action") == "BUY"}
    held = {(str(p.get("account") or ""), str(p.get("symbol") or "").upper()) for p in snap.get("all_positions") or []
            if str(p.get("sec_type") or "STK") == "STK" and float(p.get("qty") or 0) > 0}
    mem = st.get("lastStop") if isinstance(st.get("lastStop"), dict) else {}
    now_ = {}
    for o in snap.get("open_orders") or []:
        if o.get("action") != "SELL" or o.get("type") not in ("STP", "STP LMT") or o.get("sec_type", "STK") != "STK" \
                or o.get("parent") and o["parent"] in buys or not o.get("stop"):
            continue
        k = f"{o.get('account') or ''}|{str(o.get('symbol') or '').upper()}"
        now_[k] = max(now_.get(k, 0.0), float(o["stop"]))
    st["lastStop"] = {**{k: v for k, v in mem.items() if tuple(k.split("|", 1)) in held}, **now_}


def _why_not(bridge, sym: str, acct: str | None, now: datetime, since: float) -> tuple[str | None, str | None]:
    """(stay quiet because ..., hand to Claude / the owner because ...) before a missing stop is put back.
    since = when the shares were first seen without a stop: a Reject / no to an earlier RAISE is no answer to a
    missing stop."""
    day = now.astimezone(ET).date()
    mine = []
    for p in {x["id"]: x for x in bridge.store.list(statuses=("approved", "submitted"), limit=500)
              + bridge.store.list(limit=800)}.values():
        it = p["intent"]
        if it.get("account") != "live" or str(it.get("symbol", "")).upper() != sym or (
                acct and it.get("ibkr_account") and it["ibkr_account"] != acct):
            continue
        if it.get("type") == "stock_sell" and p["status"] in ("approved", "submitted") \
                and (now - datetime.fromisoformat(p["created_at"])).total_seconds() < 20 * 3600:   # (DAY orders)
            return "its shares are being sold", None      # a stop on top would sell them twice (a short)
        if it.get("type") == "stock_stop" and datetime.fromisoformat(p["created_at"]).astimezone(ET).date() == day:
            mine.append(p)
    for p in mine:
        if (p["intent"].get("meta") or {}).get("rule") not in RESTORE_RULES and \
                datetime.fromisoformat(p["created_at"]).timestamp() < since:
            continue
        evs = bridge.store.events_for(p["id"])
        if any(e.get("kind") == "app_reject" for e in evs):
            return "you rejected its stop today", None
        if any(e.get("kind") == "claude_no" and not str(e.get("detail") or "").startswith("Claude unavailable")
               for e in evs):
            return None, "Claude said no to putting it back today"
    if sum(1 for p in mine if (p["intent"].get("meta") or {}).get("rule") in RESTORE_RULES) >= RESTORES_DAY:
        return None, f"putting it back failed {RESTORES_DAY} times today"
    return None, None


DEFAULT_RANGE = 0.03     # the daily range assumed when nothing is known about the stock
HELD_RULE = f"cost − {HELD_RANGES:g} daily moves (max {HELD_MAX:.0%})"


def _atr_frac(state: Path, sym: str) -> float:
    """The stock's average daily range as a share of its price."""
    from .heat import atrs
    a = atrs(state).get(sym)
    if a is None:
        try:
            from .corrisk import closes
            from .dailybars import range_pct
            by_day = closes(state, [sym], datetime.now(ET).date()).get(sym) or {}
            a = range_pct([by_day[d] for d in sorted(by_day)])
        except Exception:  # noqa: BLE001
            a = None
    return float(a or DEFAULT_RANGE)


def _own_disaster(state: Path, sym: str, avg: float, last: float) -> tuple[float | None, str]:
    """The only stop a holding of the OWNER gets: HELD_RANGES daily ranges under their cost, at most HELD_MAX."""
    a = _atr_frac(state, sym)
    if not avg or not last:
        return None, "no price"
    level = avg * (1 - min(HELD_MAX, HELD_RANGES * a))
    room = max(a * last, NO_STOP_ROOM * last)
    if level >= last - room:
        return None, (f"price {last:.2f} is already at / under its disaster line {level:.2f} ("
                      f"{HELD_RULE}) — you decide")
    return round(level, 2), f"{HELD_RULE}, the one stop your own holdings get"


def _plan_stop(state: Path, store, sym: str, avg: float, last: float) -> tuple[float | None, str]:
    """The level a holding without a stop should get back: the planned stop, else the stop check's, else ATR-based."""
    a = _atr_frac(state, sym)
    level, why = None, ""
    try:
        from .room import entry_intent
        it = entry_intent(store, sym) or {}
        s = float(it.get("server_stop") or it.get("stop") or 0)
        if s and s < last:
            level, why = s, "the stop it was bought with"
    except Exception:  # noqa: BLE001
        pass
    if level is None:
        row = next((r for r in (_load(state / "stopaudit" / "last.json", {}).get("rows") or [])
                    if str(r.get("symbol") or "").upper() == sym and r.get("kind") != "option"), None)
        if row and row.get("stop") and float(row["stop"]) < last:
            level, why = float(row["stop"]), "the stop check's level"
    if level is None and avg:
        level, why = avg * (1 - min(HELD_MAX, HELD_RANGES * a)), HELD_RULE
    if level is None:
        return None, "no price"
    room = max(a * last, NO_STOP_ROOM * last)
    if level >= last - room:
        return None, f"price {last:.2f} is already at / under the plan's line {level:.2f} — Claude decides"
    return round(level, 2), why


def cycle(bridge, remote=None, now: datetime | None = None, log=print, force: bool = False) -> list[str]:
    """One executor pass (protect fast pass, every EVERY_S). -> lines of what it did."""
    from .mcal import is_trading_day
    now = now or datetime.now(timezone.utc)
    et = now.astimezone(ET)
    if not force:
        if _time.time() - _LAST["t"] < EVERY_S:
            return []
        if not is_trading_day(et.date()) or not (time(4, 0) <= et.time() <= time(20, 15)):
            return []
    _LAST["t"] = _time.time()
    if bridge is None or bridge.live_factory is None:
        return []
    state = Path(bridge.cfg.state_path)
    from .sysctl import module_on as _mod_on
    if not _mod_on(state, "fixer"):                    # switched off on the Controls screen
        return []
    snap = _load(state / "ibkr_live_snapshot.json", {})
    try:
        age = (now - datetime.fromisoformat(snap.get("at"))).total_seconds()
    except Exception:  # noqa: BLE001
        age = 1e9
    if age > 600:
        return []                                   # stale snapshot: never act on old positions
    blind = set(snap.get("orders_failed") or []) if snap.get("orders_ok") is False else set()
    if snap.get("orders_ok") is False and not blind:
        return []                                   # IBKR's orders could not be read: unknown is not "no stop"
    from .positions import build
    board = build(state, bridge.store, now)
    st_p = state / "executor.json"
    st = _load(st_p, {})
    st = st if isinstance(st, dict) else {}
    last_stops(st, snap)
    seen, acted = st.setdefault("seen", {}), st.setdefault("acted", {})
    ts = _time.time()
    lines, handoff, tell, tell_part = [], [], [], []
    live_keys = set()
    for row in board.get("stocks") or []:
        sym = row["symbol"]
        if str(row.get("account") or "") in blind:
            continue                                # this account's orders are unknown right now
        for pb in row.get("problems") or []:
            what = pb.get("what") or ""
            if pb.get("severity") == "danger":
                kind = ("nostop" if "NO stop" in what else "overcover" if "would open a short" in what
                        else "oversell" if "sells for" in what else None)
            elif pb.get("severity") == "warn" and "shares have a stop" in what:
                kind = "undercover"                    # only SOME whole shares have a stop
            else:
                continue
            if not kind:
                continue
            key = f"{sym}|{kind}"
            live_keys.add(key)
            first = float(seen.get(key) or 0)
            if not first:
                seen[key] = ts
                continue
            if ts - first < CONFIRM_S or ts - float(acted.get(key) or 0) < ACT_GAP_S:
                continue
            if kind != "nostop":                      # (a stop not put back YET doesn't use up its turn)
                acted[key] = ts
            try:
                if kind == "nostop":
                    # the stop of a buy still filling can sell its whole size and is never cancelled by a new
                    # stop: only the shares it can't cover get one
                    held = int(math.floor(float(row.get("qty") or 0) - float(row.get("buyStopsLive") or 0) + 1e-9))
                    if held < 1:
                        continue                              # a fraction / covered by that buy's stop
                    waiting = [p for p in bridge.store.list(statuses=("proposed", "approved"), limit=300)
                               if p["intent"].get("account") == "live" and p["intent"].get("type") == "stock_stop"
                               and str(p["intent"].get("symbol", "")).upper() == sym]
                    # A stop the one door refused only because Claude was DOWN waits for a tap: it must not keep
                    # the shares without a stop. Anything else waiting (or Claude's real "no") still does.
                    dead = [p for p in waiting if _refused_claude_down(bridge.store, p)]
                    # ... nor may a RAISE that was waiting before the stop was lost, or a send that died
                    old = [p for p in waiting if p not in dead
                           and (p["intent"].get("meta") or {}).get("rule") not in RESTORE_RULES
                           and datetime.fromisoformat(p["created_at"]).timestamp() < first
                           and (p["status"] == "proposed" or ts - first > 900)]
                    if len(dead) + len(old) < len(waiting):
                        if ts - first > 1800 and st.setdefault("handed", {}).get(f"{key}|waits") != et.date().isoformat():
                            st["handed"][f"{key}|waits"] = et.date().isoformat()
                            try:                      # a question about the owner's holding goes to the owner
                                from .handsoff import is_owner as _ih
                                owner_w = _ih(state, sym, bridge.store)
                            except Exception:  # noqa: BLE001
                                owner_w = False
                            (tell if owner_w else handoff).append(
                                f"{sym}: {held} shares have no stop; one waits in Orders for a tap")
                        continue
                    from .stopchase import selling
                    if selling(state, sym):
                        continue                              # its stop was just turned into a sale that is working
                    by_owner = False
                    try:                          # a holding the OWNER marked hands off gets no automatic stop
                        from .handsoff import is_owner as _is_owner, symbol_off as _sym_off
                        if _sym_off(state, sym):
                            continue
                        by_owner = _is_owner(state, sym, bridge.store)   # the owner's own holding -> only a disaster stop
                    except Exception:  # noqa: BLE001
                        continue                  # unknown owner: no automatic stop (the board keeps flagging it)
                    to_ = tell if by_owner else handoff    # the owner's holding: its questions go to them, not to Claude
                    if float(row.get("workingSells") or 0) >= 1:     # at IBKR, e.g. the owner's limit sell: a stop on top
                        if st.setdefault("handed", {}).get(f"{key}|sale") != et.date().isoformat():      # could sell twice
                            st["handed"][f"{key}|sale"] = et.date().isoformat()
                            to_.append(f"{sym}: {held} shares have no stop, but a sell order for "
                                           f"{float(row['workingSells']):g} is working — a stop on top could sell twice")
                        continue
                    quiet, hand = _why_not(bridge, sym, row.get("account"), now, first)
                    if quiet:
                        if ts - first > 900 and "sold" in quiet and \
                                st.setdefault("handed", {}).get(f"{key}|zombie") != et.date().isoformat():
                            st["handed"][f"{key}|zombie"] = et.date().isoformat()
                            to_.append(f"{sym}: {held} shares have no stop and IBKR shows no working sale either "
                                           f"(a sale in the store says it is being sold) — check it")
                        continue
                    if hand:
                        if st.setdefault("handed", {}).get(f"{key}|{hand[:20]}") != et.date().isoformat():
                            st["handed"][f"{key}|{hand[:20]}"] = et.date().isoformat()
                            to_.append(f"{sym}: {held} shares have no stop and {hand}")
                        continue
                    if by_owner:
                        level, why = _own_disaster(state, sym, float(row.get("avg") or 0),
                                                   float(row.get("last") or 0))
                    else:
                        level, why = _plan_stop(state, bridge.store, sym, float(row.get("avg") or 0),
                                                float(row.get("last") or 0))
                    # never lower than the stop that was resting (or one already prepared)
                    prev = float((st.get("lastStop") or {}).get(f"{row.get('account') or ''}|{sym}") or 0)
                    prev = max([prev, *(float(p["intent"].get("stop") or 0) for p in dead
                                        if (p["intent"].get("meta") or {}).get("rule") in RESTORE_RULES)])
                    px = float(row.get("last") or 0)
                    if prev and prev >= px * 0.995:
                        level, why = None, f"price {px:.2f} is at / under its last stop {prev:.2f}"
                    elif prev > (level or 0):
                        level, why = round(prev, 2), "the stop that was resting"
                    if level is None:
                        if st.setdefault("handed", {}).get(f"{key}|level") != et.date().isoformat():
                            st["handed"][f"{key}|level"] = et.date().isoformat()
                            (tell if by_owner else handoff).append(f"{sym}: {held} shares have no stop and {why}")
                        continue                  # the owner's holding -> told to them, not decided by Claude
                    rule_ = "own_disaster" if by_owner else "executor_restore"
                    it = dict(type="stock_stop", symbol=sym, qty=held, stop=level, limit=level, account="live",
                              purpose="sleeve", meta={"strategy": "protect", "rule": rule_},
                              rationale=(f"DISASTER STOP on your own {held} {sym} (the system's other exits leave "
                                         f"your holdings alone): {level:.2f} = {why} "
                                         f"({level / float(row['last']) - 1:+.1%} from {float(row['last']):.2f})."
                                         if by_owner else
                                         f"RESTORE STOP: {held} {sym} held with no stop at IBKR. Back to {why}: "
                                         f"{level:.2f} ({level / float(row['last']) - 1:+.1%} from "
                                         f"{float(row['last']):.2f})."))
                    if row.get("account"):
                        it["ibkr_account"] = row["account"]
                    acted[key] = ts
                    p = bridge.propose(it, now=now)
                    lines.append(f"{sym}: stop {level:.2f} for {held} sh proposed ({why}) — "
                                 + ("Claude checks it, then it's placed" if p["status"] == "proposed"
                                    else f"refused: {p.get('message') or p['status']}"))
                elif kind == "undercover":
                    line, q_ = _top_up(bridge, state, st, row, now, et)
                    if line:
                        lines.append(line)
                    if q_:
                        try:
                            from .handsoff import is_owner as _ih
                            owner_u = _ih(state, sym, bridge.store)
                        except Exception:  # noqa: BLE001
                            owner_u = False
                        (tell_part if owner_u else handoff).append(q_)
                elif kind == "overcover":
                    from .stopmove import fit_to_held
                    ok, line = fit_to_held(bridge, sym, by="executor", log=log)
                    if ok:                       # "stops already match" can come back
                        lines.append(line)       # for a board read from a stale snapshot; a no-op says nothing
                    else:
                        log(f"executor: {line}")
                elif kind == "oversell":
                    held = float(row.get("qty") or 0)
                    working = float(row.get("workingSells") or 0)
                    waits = sorted(_waiting_sells(bridge.store, sym, row.get("account")),
                                   key=lambda p: (-priority(p["intent"]), p["created_at"]))
                    total = working + sum(float(p["intent"].get("qty") or 0) for p in waits)
                    for p in waits:
                        if total <= held + 1e-6:
                            break
                        bridge.store.set_status(p["id"], "rejected", "withdrawn: sells for more shares than held — "
                                                                     "one exit per holding", now=now)
                        bridge.store.db.commit()
                        total -= float(p["intent"].get("qty") or 0)
                        lines.append(f"{sym}: withdrew the waiting {(p['intent'].get('meta') or {}).get('rule') or 'sell'}"
                                     f" for {p['intent'].get('qty')} (sells were more than the {held:g} held)")
                    if total > held + 1e-6 and st.setdefault("handed", {}).get(key) != et.date().isoformat():
                        st["handed"][key] = et.date().isoformat()
                        handoff.append(f"{sym}: working sells at IBKR ({working:g}) exceed the {held:g} shares held")
            except Exception as e:  # noqa: BLE001
                log(f"executor {key}: {e!r}")
    # A stop resting on a stock the account holds no shares of: the board above only looks at holdings, so it can't
    # see it, and a fill on 0 shares would open a short. Seen in TWO different snapshots (a fill and the snapshot
    # can disagree for one pass), then the system's own stop is cancelled after a fresh check at IBKR; one placed by
    # hand is pushed to the owner, because only they can cancel it.
    from .stopmove import cancel_orphan, orphan_stops
    oat = st.setdefault("orphanAt", {})
    ring = []
    for row in orphan_stops(snap):
        if row["account"] in blind:
            continue
        key = f"{row['symbol']}|orphan|{row.get('perm_id') or row.get('order_id')}"
        live_keys.add(key)
        first = float(seen.get(key) or 0)
        if not first:
            seen[key], oat[key] = ts, snap.get("at")
            continue
        if oat.get(key) == snap.get("at") or ts - first < CONFIRM_S or ts - float(acted.get(key) or 0) < 600:
            continue
        acted[key] = ts
        try:
            ok, line, hand = cancel_orphan(bridge, row, log=log)
        except Exception as e:  # noqa: BLE001
            ok, line, hand = False, f"{row['symbol']}: the leftover stop could not be cancelled ({e!r})", False
        if ok:
            lines.append(line)
        elif hand and st.setdefault("handed", {}).get(key) != et.date().isoformat():
            st["handed"][key] = et.date().isoformat()
            ring.append(line)                       # only the owner can cancel it: ring them directly, not via Claude
        else:
            log(f"executor: {line}")
    for k in list(oat):
        if k not in live_keys:
            oat.pop(k, None)
    for k in list(seen):
        if k not in live_keys:
            seen.pop(k, None)
    for k in list(acted):
        if ts - float(acted[k]) > 86400:
            acted.pop(k, None)
    st["at"] = now.isoformat(timespec="seconds")
    st["last"] = lines[-10:] if lines else st.get("last", [])
    try:
        st_p.write_text(json.dumps(st, indent=1))
    except OSError:
        pass
    if remote is not None:
        if lines:
            try:
                remote.alert("Position check: " + ", ".join(sorted({x.split(":")[0] for x in lines}))[:70],
                             "\n".join(lines)[:1500], "POSITIONS", "high", "exits", book="real", route=False)
            except Exception:  # noqa: BLE001
                pass
        for h in ring:                                 # Claude has no tool that cancels a stop on 0 shares
            try:
                remote.alert(f"Cancel the leftover {h.split(':')[0]} stop in IBKR", h, h.split(":")[0], "high",
                             "guard", book="real", route=False)
            except Exception:  # noqa: BLE001
                pass
        for h in tell:                                 # the owner's own holding: their decision, told to them directly
            try:
                remote.alert(f"Your {h.split(':')[0]} has no stop", h, h.split(":")[0], "high", "guard",
                             book="real", route=False, must=True)
            except Exception:  # noqa: BLE001
                pass
        for h in tell_part:                            # some of the owner's shares have no stop
            try:
                remote.alert(f"Your {h.split(':')[0]}: some shares have no stop", h, h.split(":")[0], "high",
                             "guard", book="real", route=False, must=True)
            except Exception:  # noqa: BLE001
                pass
        try:                                           # the owner's add in the IBKR app made a system holding theirs
            from .handsoff import transfers as _transfers
            for s_ in _transfers(state, bridge.store, [r["symbol"] for r in board.get("stocks") or []], now):
                remote.alert(f"{s_} is yours now",
                             f"You added to {s_} in the IBKR app, so the whole holding is yours: the system's exits "
                             f"and stop raises leave it alone. The stop already resting at IBKR stays; the "
                             f"crash protocol still covers it.", s_, "normal",
                             "exits", book="real", route=False, must=True)
        except Exception:  # noqa: BLE001
            pass
        for h in handoff:                              # what it won't do blindly -> Claude's dispatcher
            try:
                remote.alert(f"Position needs a decision: {h.split(':')[0]}", h, h.split(":")[0], "high", "guard",
                             book="real")
            except Exception:  # noqa: BLE001
                pass
    for x in lines:
        log(f"executor: {x}")
    return lines
