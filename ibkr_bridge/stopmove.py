"""Move a held position's resting stop UP at IBKR: one place for every caller.

Used by the swing desk's trail (swingdesk.py) and by Claude (chat / dispatcher tool manage_stop via chatops, the
rounds). Runs in the WATCHER only: IBKR lets only the client id that placed an order modify it.

Rules, always:
  - stops only move up (broker.adjust_stop refuses lower prices too)
  - never at or above the live price minus a little room (MIN_ROOM_ATR x ATR, else it would sell at once)
  - automatic raises follow the hours and the room of room.py
  - the system's own moves (by='system') are judged by Claude first (autojudge.judge_adjust, the shared
    check); moves Claude decided itself (chat / dispatcher) or the owner asked for are already decided
  - a stop order for MORE shares than are held is resized to the held quantity (it would otherwise open a
    short)
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

READBACK_WAIT_S = 2.0        # second look at IBKR before a raise is called "not taken"
_SLEEP = time.sleep
MIN_ROOM_ATR = 0.25          # a new stop stays at least this many ATR under the live price
MIN_ROOM_PCT = 0.005


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def held(state: Path, symbol: str) -> dict[str, float]:
    """{account: shares} of a stock in the real accounts (snapshot)."""
    out: dict[str, float] = {}
    for p in _load(Path(state) / "ibkr_live_snapshot.json", {}).get("all_positions") or []:
        if str(p.get("symbol", "")).upper() == symbol and p.get("sec_type", "STK") == "STK" and float(p.get("qty") or 0) > 0:
            a = str(p.get("account") or "")
            out[a] = out.get(a, 0.0) + float(p["qty"])
    return out


def stop_orders(orders: list[dict], symbol: str, held_syms: set[str]) -> list[dict]:
    """Working SELL stops that protect HELD shares of the symbol. (pure)
    A bracket child counts once its buy filled; the child of a buy that is still working protects nothing yet.
    Counting it would make fit_to_held cancel the stop of the shares actually held."""
    working_buys = {o.get("order_id") for o in orders if o.get("action") == "BUY" and o.get("order_id")}
    return [o for o in orders if str(o.get("symbol", "")).upper() == symbol and o.get("sec_type", "STK") == "STK"
            and o.get("action") == "SELL" and o.get("type") in ("STP", "STP LMT", "TRAIL") and o.get("stop")
            and (not o.get("parent") or (symbol in held_syms and o.get("parent") not in working_buys))]


STOP_TYPES = ("STP", "STP LMT", "TRAIL", "TRAIL LIMIT")


def orphan_stops(snap: dict) -> list[dict]:
    """Resting SELL stock stops on a symbol the account holds NO shares of (or is short): each would open or grow
    a short if it triggered. (pure) The stop of a buy that is still working is fine (it protects shares not
    bought yet).
    -> [{account, symbol, qty, stop, ref, perm_id, order_id, byHand}]"""
    held: dict[tuple[str, str], float] = {}
    for p in snap.get("all_positions") or []:
        if p.get("sec_type", "STK") == "STK":
            k = (str(p.get("account") or ""), str(p.get("symbol") or "").upper())
            held[k] = held.get(k, 0.0) + float(p.get("qty") or 0)
    orders = [o for o in snap.get("open_orders") or [] if str(o.get("sec_type") or "STK") == "STK"]
    working_buys = {(str(o.get("account") or ""), o.get("order_id")) for o in orders
                    if o.get("action") == "BUY" and o.get("order_id")}
    out = []
    for o in orders:
        if o.get("action") != "SELL" or o.get("type") not in STOP_TYPES:
            continue
        acct, sym = str(o.get("account") or ""), str(o.get("symbol") or "").upper()
        if o.get("parent") and (acct, o.get("parent")) in working_buys:
            continue
        if held.get((acct, sym), 0.0) > 1e-9:
            continue
        out.append(dict(account=acct, symbol=sym, qty=float(o.get("qty") or 0), stop=o.get("stop"),
                        ref=o.get("ref") or None, perm_id=o.get("perm_id"), order_id=o.get("order_id"),
                        byHand=not o.get("ref")))
    return out


HANDOFF = {"hand", "other_client", "other_account", "still_alive", "not_a_stop"}
WHY = {"other_client": "another connection of the system placed it, so this one may not cancel it",
       "other_account": "IBKR lists it under another account", "still_alive": "IBKR didn't confirm the cancel",
       "not_a_stop": "IBKR shows it as a different order type", "hand": "it was placed by hand"}


def cancel_orphan(bridge, row: dict, log=print) -> tuple[bool, str, bool]:
    """Cancel one orphaned stop of the SYSTEM (never one placed by hand), re-checked by the broker on fresh IBKR
    data. -> (done, line, handoff): handoff = a leftover it could not remove — someone must cancel it in IBKR."""
    sym = row["symbol"]
    head = f"{sym}: a stop @ {row.get('stop')} for {row.get('qty'):g} sh rests at IBKR but no shares are held"
    if row.get("byHand"):
        return False, f"{head} — it was placed by hand, cancel it in IBKR (it would open a short)", True
    n, why = bridge._with_broker(False, lambda b: b.cancel_orphan_stop(sym, perm_id=row.get("perm_id"),
                                                                          order_id=row.get("order_id")),
                                 live=True, account=row.get("account") or None)
    if n:
        try:
            if row.get("ref") and bridge.store.get(row["ref"]):
                bridge.store.log(row["ref"], "orphan_stop_cancelled", dict(qty=row.get("qty"), stop=row.get("stop")))
                bridge.store.db.commit()
        except Exception:  # noqa: BLE001
            pass
        return True, (f"{sym}: cancelled the leftover stop @ {row.get('stop')} for {row.get('qty'):g} sh — no shares "
                      f"are held, it would have opened a short"), False
    if why in HANDOFF:
        return False, f"{head} — I couldn't cancel it ({WHY.get(why, why)}): cancel it in IBKR (it would open a short)", True
    return False, f"{sym}: leftover stop not cancelled ({why}: shares held again, its buy still works, or it's gone)", False


def check(new_stop: float, current: float | None, last: float | None, atr: float | None,
          room_pct: float | None = None) -> str | None:
    """Why a move is refused, else None. (pure)"""
    if current is not None and new_stop <= current + 0.005:
        return f"the stop is already {current:.2f} — stops only move up"
    if last:
        room = (room_pct * last) if room_pct else max(MIN_ROOM_ATR * (atr or last * 0.03), MIN_ROOM_PCT * last)
        if new_stop >= last - room:
            return (f"{new_stop:.2f} is too close to the price {last:.2f} "
                    f"(it would sell almost at once; max {last - room:.2f})")
    return None


def raise_stop(bridge, symbol: str, new_stop: float, why: str = "", by: str = "system", last: float | None = None,
               atr: float | None = None, log=print, room_pct: float | None = None,
               held_hint: dict | None = None, rule: str = "stop_move") -> tuple[bool, str]:
    """-> (done, line). Moves every working stop order of the symbol in every real account up to new_stop."""
    sym = str(symbol).upper()
    state = Path(bridge.cfg.state_path)
    from .owner import is_owner
    if not is_owner(by):                           # hands-off holdings keep their stop where it is
        try:
            from .handsoff import active as _hands
            off = _hands(state, sym, getattr(bridge, "store", None))
            if off:
                return False, f"{sym}: {off} — stop not moved"
        except Exception:  # noqa: BLE001
            pass
    accts = held(state, sym) or dict(held_hint or {})      # snapshot lags a fresh fill by up to 5 min
    if not accts:
        return False, f"{sym}: not held in a real account"
    new_stop = round(float(new_stop), 2)
    why = str(why or "")
    moved, notes, lines = [], [], []
    for acct, qty in accts.items():
        here = []
        try:
            orders = bridge._with_broker(True, lambda b: b.open_orders(), live=True, account=acct or None)
        except Exception as e:  # noqa: BLE001
            notes.append(f"couldn't read IBKR orders ({str(e)[:80]})")
            continue
        stops = stop_orders(orders, sym, {sym})
        if not stops:
            notes.append(f"no working stop in {acct or 'the account'} — set one first")
            continue
        # Judged from the LOWEST stop, so a holding with two stop orders gets the lower one raised too.
        current = min(float(o["stop"]) for o in stops)
        try:                       # new positions get room; no raises off-hours / at the open (room.py)
            from .room import check_raise
            ok_stop, room_note = check_raise(state, sym, new_stop, current, by=by, last=last)
        except Exception as e:  # noqa: BLE001 — the room check never blocks protection by crashing
            ok_stop, room_note = new_stop, f"(room check skipped: {str(e)[:60]})"
        if ok_stop is None:
            notes.append(room_note)
            continue
        if ok_stop != new_stop:
            new_stop, why = round(float(ok_stop), 2), f"{why} ({room_note})"
        bad = check(new_stop, current, last, atr, room_pct)
        if bad:
            notes.append(bad)
            continue
        if by == "system":
            from .autojudge import judge_adjust
            ok, w = judge_adjust(bridge.cfg, bridge.store, f"{rule}-{sym}-{new_stop}", sym, qty, new_stop, current,
                                 why, log, rule=rule)
            if not ok:
                notes.append(f"Claude said no: {w}")
                continue
        if any(not o.get("ref") and float(o["stop"]) < new_stop - 0.005 for o in stops):
            notes.append("a stop you placed by hand in IBKR is below this level — I can't move that one, raise it there")
        sent = []
        for ref in sorted({o.get("ref") for o in stops if o.get("ref") and float(o["stop"]) < new_stop - 0.005}):
            # A raise ONLY raises the price; it never changes the quantity. The snapshot's share count can be
            # older than a fresh add, and shrinking to it would leave the new shares without a stop. Over-cover is
            # fit_to_held's job (the fixer sees it twice before acting).
            try:
                n = bridge._with_broker(False, lambda b: b.adjust_stop(ref, price=new_stop), live=True,
                                        account=acct or None)
            except Exception as e:  # noqa: BLE001
                notes.append(f"IBKR refused ({str(e)[:80]})")
                continue
            if n:
                sent.append(ref)
        took = _took(bridge, acct, sym, sent, new_stop) if sent else set()
        for ref in sent:
            if ref not in took:              # IBKR ignored / refused the change: never write it down as done
                notes.append(f"IBKR did not take the change on order {ref}")
                continue
            p = bridge.store.get(ref)
            if p:
                it = dict(p["intent"])
                if it.get("type") == "stock_stop":
                    it["stop"] = new_stop
                    it["limit"] = round(float(it.get("limit") or new_stop)
                                        + (new_stop - float(p["intent"].get("stop") or new_stop)), 2)
                elif it.get("type") == "stock_buy":
                    it["server_stop" if it.get("server_stop") else "stop"] = new_stop
                bridge.store.set_intent(ref, it)
                bridge.store.log(ref, "stop_raised", {"from": current, "to": new_stop, "by": by, "why": why[:200]})
                bridge.store.db.commit()
            moved.append(ref)
            here.append(ref)
        if here:
            lock = ""
            avg = next((float(p.get("avg_cost") or 0) for p in
                        _load(state / "ibkr_live_snapshot.json", {}).get("all_positions") or []
                        if str(p.get("symbol", "")).upper() == sym), 0.0)
            if avg:
                v = (new_stop - avg) * qty
                lock = f" — locks {'+' if v >= 0 else '−'}${abs(v):,.0f} vs your {avg:.2f} cost"
            line = f"{sym} stop {current:.2f} -> {new_stop:.2f} ({int(qty)} sh){lock}"
            _remember(state, dict(symbol=sym, old=current, new=new_stop, by=by, why=why,
                                  at=datetime.now().astimezone().isoformat(timespec="seconds")))
            try:                           # the thesis records who moved the stop and why
                from .mind import touch as _mind_touch
                _mind_touch(state, sym, str(by), "stop raised", f"{current:.2f} -> {new_stop:.2f}: {why[:140]}")
            except Exception:  # noqa: BLE001
                pass
            lines.append(line)               # no return here: the loop goes on to the next account
    if lines:
        return True, "; ".join(lines) + (f" (but: {'; '.join(notes)})" if notes else "")
    return False, f"{sym}: " + ("; ".join(notes) or "nothing moved")


def _took(bridge, acct, sym: str, refs: list, new_stop: float) -> set:
    """Which of these orders really rest at >= new_stop now (read back from IBKR). A read that fails proves
    nothing either way: the change is then taken as sent (the next snapshot corrects the picture)."""
    ok: set = set()
    for attempt in (0, 1):                       # IBKR can show the old level for a moment after a modify
        try:
            oo = bridge._with_broker(True, lambda b: b.open_orders(), live=True, account=acct or None)
        except Exception:  # noqa: BLE001
            return set(refs)
        for ref in refs:
            mine = [o for o in oo if o.get("ref") == ref and str(o.get("symbol", "")).upper() == sym
                    and o.get("action") == "SELL" and o.get("stop")]
            if mine and all(float(o["stop"]) >= new_stop - 0.011 for o in mine):
                ok.add(ref)
        if ok >= set(refs) or attempt:
            break
        _SLEEP(READBACK_WAIT_S)
    return ok


def fit_to_held(bridge, symbol: str, by: str = "claude", log=print) -> tuple[bool, str]:
    """A stop covering MORE shares than held would open a short when it triggers -> resize it to what is held
    (price unchanged). Risk-reducing only. -> (done, line)"""
    sym = str(symbol).upper()
    accts = held(Path(bridge.cfg.state_path), sym)
    if not accts:
        return False, f"{sym}: not held — cancel its stop instead (cancel_order)"
    done, manual = [], []
    for acct, qty in accts.items():
        orders = bridge._with_broker(True, lambda b: b.open_orders(), live=True, account=acct or None)
        stops = stop_orders(orders, sym, {sym})
        total = sum(float(o.get("qty") or 0) for o in stops)
        if total < qty - 1e-9 and qty - total >= 1:
            # a missing or too small stop is reported here, not called a match
            manual.append(f"{sym}: stops cover {total:g} of {qty:g} shares — nothing to shrink; a missing stop needs "
                          "manage_stop with a price")
            continue
        if total <= qty + 1e-9:
            continue
        byhand = [o for o in stops if not o.get("ref")]
        if byhand:
            # A stop placed by hand has NO reference, and the broker calls below match on the reference alone: an
            # empty one would match every hand-placed order in every symbol. With one on the holding NOTHING is
            # changed: shrinking or cancelling the system's own stop around it could leave only the over-sized
            # manual stop, or none.
            manual.append(f"{sym}: stops cover {total:g} sh but {qty:g} are held, and "
                          + ", ".join(f"the one @ {o['stop']} for {int(float(o['qty']))} sh" for o in byhand)
                          + " was placed by hand in IBKR — change it there (I can't touch it); nothing was changed")
            continue
        left = qty
        for o in sorted(stops, key=lambda o: -float(o.get("stop") or 0)):     # keep the highest stops first
            want = int(min(float(o.get("qty") or 0), left))
            n_done = len(done)
            if want == int(float(o.get("qty") or 0)):
                left -= want
                continue
            if want <= 0:
                n = bridge._with_broker(False, lambda b: b.cancel_ref(o["ref"]), live=True, account=acct or None)
                (done if n else manual).append(
                    f"cancelled the extra {sym} stop @ {o['stop']} ({int(float(o['qty']))} sh, {n} order)" if n else
                    f"{sym}: the extra stop @ {o['stop']} could not be cancelled (not this system's order?)")
            else:
                bridge._with_broker(False, lambda b: b.adjust_stop(o["ref"], qty=want), live=True, account=acct or None)
                if _still_bigger(bridge, acct, o, want):
                    # An attached stop keeps its parent's size: when the parent buy part-fills and expires, IBKR
                    # restores the stop's full quantity after every resize. A resize that doesn't stick is
                    # replaced by a standalone stop at the SAME trigger and limit. Placing it cancels EVERY stop of
                    # the symbol (the broker keeps one per position), so it covers the WHOLE holding. That is
                    # possible only when all its stops share one trigger; otherwise nothing is changed and it is
                    # reported.
                    others = [x for x in stops if x is not o]
                    if any(abs(float(x.get("stop") or 0) - float(o.get("stop") or 0)) > 0.005 for x in others):
                        manual.append(f"{sym}: IBKR kept the stop @ {o['stop']} at {int(float(o['qty']))} sh (you hold "
                                      f"{qty:g}) and the holding has stops at other prices — replacing it would "
                                      "cancel those too; cancel that one stop by hand. Nothing was changed")
                        left -= max(want, 0)
                        continue
                    try:
                        ok_, line = _refit(bridge, sym, acct, o, int(qty) if others else want, qty, by, log)
                        (done if ok_ else manual).append(line)   # waiting / refused / errored = NOT fixed
                    except Exception as e:  # noqa: BLE001 — say so; never pretend the fit worked
                        manual.append(f"{sym}: IBKR kept the stop at {int(float(o['qty']))} sh and the replacement "
                                      f"failed ({str(e)[:120]}) — cancel that stop by hand")
                else:
                    done.append(f"{sym} stop @ {o['stop']}: {int(float(o['qty']))} -> {want} sh (you hold {qty:g})")
            left -= max(want, 0)
            p = bridge.store.get(o["ref"]) if o.get("ref") and len(done) > n_done else None
            if p:                                              # logged only when this order really changed
                bridge.store.log(o["ref"], "stop_resized", {"to": want, "held": qty, "by": by})
                bridge.store.db.commit()
    if manual and not done:
        return False, "; ".join(manual)
    return (bool(done), "; ".join(done + manual) or f"{sym}: stops already match the {sum(accts.values()):g} shares held")


def _still_bigger(bridge, acct, o: dict, want: int) -> bool:
    """Did the resize stick? Read the order back from IBKR. Unreadable = assume it did (never loop on a read error)."""
    try:
        now_ = bridge._with_broker(True, lambda b: b.open_orders(), live=True, account=acct or None)
    except Exception:  # noqa: BLE001
        return False
    for x in now_:
        same = (o.get("order_id") and x.get("order_id") == o.get("order_id")) or \
               (not o.get("order_id") and x.get("ref") == o.get("ref") and x.get("action") == "SELL")
        if same and x.get("type") in ("STP", "STP LMT", "TRAIL") and float(x.get("qty") or 0) > want + 1e-9:
            return True
    return False


def _refit(bridge, sym: str, acct, o: dict, want: int, held_qty: float, by: str, log=print) -> tuple[bool, str]:
    """Replace a stop IBKR won't resize with a standalone one, same trigger and limit. `want` = the shares the new
    stop covers (the whole holding when it has other stops: placing it cancels them all). -> (really placed, line)"""
    stop = float(o["stop"])
    limit = float(o.get("limit") or stop)
    try:
        waiting = [p for p in bridge.store.list(statuses=("proposed", "approved"), limit=300)
                   if p["intent"].get("account") == "live" and p["intent"].get("type") == "stock_stop"
                   and str(p["intent"].get("symbol", "")).upper() == sym]
    except Exception:  # noqa: BLE001
        waiting = []
    if waiting:
        return False, f"{sym}: IBKR kept the stop at {int(float(o['qty']))} sh; a {sym} stop is already waiting to be placed"
    it = dict(type="stock_stop", symbol=sym, qty=int(want), stop=stop, limit=min(limit, stop), account="live",
              purpose="sleeve", meta={"strategy": "protect", "rule": "stop_refit", "replaces": o.get("ref")},
              rationale=(f"REFIT STOP: {sym} holds {held_qty:g} but its stop at IBKR is for {int(float(o['qty']))} "
                         f"(attached to a buy that only partly filled) and IBKR won't resize it — if it fired it would "
                         f"open a short. Same stop {stop:.2f}, limit {min(limit, stop):.2f}, for {int(want)} share(s); "
                         f"placing it cancels the old one."))
    if acct:
        it["ibkr_account"] = acct
    p = bridge.propose(it)
    if p.get("status") != "proposed":
        return False, (f"{sym}: IBKR kept the stop at {int(float(o['qty']))} sh and the replacement was refused "
                       f"({p.get('message') or p.get('status')})")
    try:                                   # place it now (standing 'exits' + the one door), not on the next pass
        bridge.autopilot()
    except Exception as e:  # noqa: BLE001
        log(f"stop refit {sym}: autopilot failed ({e!r}) — the proposal waits")
    st = (bridge.store.get(p["id"]) or p).get("status")
    placed = st in ("submitted", "filled")
    return placed, (f"{sym}: IBKR kept the stop at {int(float(o['qty']))} sh — "
                    + (f"replaced by a standalone stop for {int(want)} at {stop:.2f}" if placed else
                       f"a standalone stop for {int(want)} at {stop:.2f} is prepared but NOT placed yet ({st}); "
                       "the over-sized stop still rests"))


def _remember(state: Path, row: dict):
    p = Path(state) / "stopmoves.json"
    rows = _load(p, [])
    rows.append(row)
    p.write_text(json.dumps(rows[-200:], default=str))
