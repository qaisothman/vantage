"""An order whose sending was interrupted: is it at IBKR?

Before IBKR is called, the store holds the order as 'approved' with a 'sending' event: who approved it, which version,
which tap. IBKR carries the order's id as its reference. When the process stops before it could save IBKR's answer, or
the connection drops in between, the order stays 'approved' and `settle` looks the reference up:

  found            saved as sent, or as filled
  not found        an opening order, and anything the owner approved, goes back to the owner. A stop or a sale the
                   system decided is closed as an error: its own job looks at the holding again and decides anew.
  no answer        on hold, asked again

The system never sends the order a second time by itself. A new tap looks it up once more before it is sent.
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

from .locks import acquire, approve_lock, held_here, release
from .owner import confirmed_by_owner

SURE_AFTER_S = 60        # "not found" counts from this age on: IBKR can take a moment to list a new order
ASK_AGAIN_S = 30         # pause between two lookups that got no answer
OPENING = ("stock_buy", "option_buy", "csp_open", "cc_open", "put_spread_open", "debit_spread_open")
DEAD = ("Cancelled", "ApiCancelled", "Inactive", "Filled")
SIDE = dict(stock_buy="B", option_buy="B", stock_cover="B", stock_sell="S", stock_stop="S", csp_open="S", cc_open="S")
                         # a combination and a close can be either


class Unconfirmed(RuntimeError):
    """The order may have reached IBKR, and IBKR's answer is missing."""


def note(store, pid: str, by: str, version: str, tap=None, now=None) -> None:
    """Saved together with the status 'approved' that follows, before IBKR is called."""
    store.log(pid, "sending", {"by": str(by), "version": version, "tap": tap}, now)


def tried(store, pid: str) -> bool:
    return bool(store.events_for(pid, "sending"))


def used(store, pid: str, tap) -> bool:
    """Was this very tap already used for a try? One tap sends once."""
    return any((e["detail"] or {}).get("tap") == tap for e in store.events_for(pid, "sending"))


def look_up(b, state, p: dict) -> dict | None:
    """What IBKR has under the order's reference -> {ids, entry, filled, price}, or None. A buy that arrived without its
    stop is cancelled. Raises when IBKR doesn't answer, or when its answer doesn't settle it."""
    hit = _at_ibkr(b, state, p)
    if not hit or not _without_stop(b, p, hit):
        return hit
    b.cancel_ref(p["id"], entry_only=True)
    hit = _at_ibkr(b, state, p) or dict(ids=[], entry=[], others=[], filled=0, price=None)
    if _without_stop(b, p, hit):
        raise Unconfirmed("IBKR has the buy without its stop and didn't confirm the cancel: cancel it in the IBKR app")
    return {**hit, "no_stop": not hit["filled"]}


def _without_stop(b, p: dict, hit: dict) -> bool:
    from .broker import has_stop_order
    return (has_stop_order(p["intent"], b.live) and any(o["status"] not in DEAD for o in hit["entry"])
            and not any(o["status"] not in DEAD for o in hit["others"]))


def _at_ibkr(b, state, p: dict) -> dict | None:
    side = SIDE.get(p["intent"].get("type"), "")
    orders, fills = b.find_order(p["id"])
    fills = _own(fills or _journal(state, p["id"]), side)    # IBKR lists today's fills: older ones are in the journal
    entry = [o for o in orders if not o.get("parent_id")
             and str(o.get("action") or side)[:1] == (side or str(o.get("action"))[:1])]
    if not orders and not fills:
        return None
    if not entry and not fills:
        raise Unconfirmed("IBKR lists the stop of this order, but not the order itself and no fill")
    qty = sum(float(f["shares"]) for f in fills)
    return dict(ids=[str(o["order_id"]) for o in orders], filled=qty, entry=entry,
                others=[o for o in orders if o not in entry],
                price=round(sum(float(f["shares"]) * float(f["price"]) for f in fills) / qty, 4) if qty else None)


def _own(rows: list[dict], side: str) -> list[dict]:
    """The fills of the order itself: its stop sells under the same reference. A combination counts once, not per leg."""
    whole = [f for f in rows if str(f.get("sec_type")).upper() == "BAG"]
    return whole or [f for f in rows if str(f.get("side") or side).upper().startswith(side)]


def _journal(state, ref: str) -> list[dict]:
    try:
        rows = json.loads((Path(state) / "journal" / "fills.json").read_text())
    except (OSError, ValueError):
        return []
    rows = rows.values() if isinstance(rows, dict) else rows
    return [dict(shares=f.get("qty") or 0, price=f.get("px") or 0, side=f.get("side"), sec_type=f.get("sec"))
            for f in rows if str(f.get("ref") or "") == str(ref)]


def book(store, p: dict, hit: dict, now: datetime) -> str:
    """Save what IBKR has. -> the new status"""
    pid = p["id"]
    store.log(pid, "found_at_ibkr", {k: hit[k] for k in ("ids", "filled", "price")}, now)
    if hit.get("no_stop"):
        store.set_status(pid, "cancelled", "the buy reached IBKR without its stop, so it was cancelled there", now=now)
        return "cancelled"
    if hit["entry"]:                                     # the refresh reads its fills and its end from here on
        store.set_status(pid, "submitted", "sent to IBKR (found there after an interruption)", order_refs=hit["ids"],
                         now=now)
        return "submitted"
    want = float(p["intent"].get("qty") or 0)
    n = min(hit["filled"], want) if want else hit["filled"]
    store.log(pid, "fill", {"price": hit["price"], "qty": n, **({"partial": True} if n < want else {}),
                            "ts": now.isoformat()}, now)
    store.set_status(pid, "filled", f"filled at IBKR: {n:g} at {hit['price']} (found there after an interruption)", now=now)
    return "filled"


def settle(bridge, now: datetime) -> list[dict]:
    """Look up every order whose sending was interrupted. -> [{id, status}] for each one that is settled now"""
    out, store, state = [], bridge.store, bridge.cfg.state_path
    asked = bridge.__dict__.setdefault("_lookup_at", {})
    for p in store.list(statuses=("approved",), limit=1000):
        pid = p["id"]
        lock = approve_lock(state, pid)
        if held_here(lock) or time.monotonic() - asked.get(pid, -ASK_AGAIN_S) < ASK_AGAIN_S:
            continue
        token = acquire(lock)
        if token is None:                                # another process is sending it right now
            continue
        try:
            p = store.get(pid)
            if p["status"] != "approved":
                continue
            try:
                hit = bridge._with_broker(False, lambda b: look_up(b, state, p), live=bridge.is_live(p["intent"]),
                                          account=p["intent"].get("ibkr_account"))
            except Exception as e:  # noqa: BLE001 — no answer is not "not there"
                asked[pid] = time.monotonic()
                _hold(bridge, p, e, now)
                continue
            if hit:
                status = book(store, p, hit, now)
                _tell(bridge, p, "Order found at IBKR", "The server stopped while it was sending {order}. IBKR has it: "
                      + {"filled": "it is filled.", "submitted": "it is sent.",
                         "cancelled": "its stop was missing, so the buy is cancelled."}[status])
            elif (now - datetime.fromisoformat(p["updated_at"])).total_seconds() < SURE_AFTER_S:
                continue
            else:
                status = _not_found(bridge, p, now)
            out.append({"id": pid, "status": status, "orders": []})
        finally:
            release(token)
    return out


def _not_found(bridge, p: dict, now: datetime) -> str:
    store, pid = bridge.store, p["id"]
    owner = any(confirmed_by_owner(e["detail"]) for e in store.events_for(pid, "approved")[-1:])
    why = "sending was interrupted and IBKR lists no order and no fill for it"
    store.log(pid, "not_at_ibkr", why, now)
    if not owner and p["intent"].get("type") not in OPENING:
        store.set_status(pid, "error", f"not sent: {why}", now=now)
        return "error"
    if datetime.fromisoformat(p["expires_at"]) <= now:
        # IBKR lists finished orders and fills of the current day only, and this one is from an earlier session
        store.set_status(pid, "expired", f"{why} (it lists finished orders of today only)", now=now)
        _tell(bridge, p, "Check one order in IBKR", "The server stopped while it was sending {order}. IBKR shows no open "
              "order for it, but it lists finished orders of today only. Check your holdings in the IBKR app.")
        return "expired"
    store.set_status(pid, "proposed", f"not sent: {why}", now=now)
    _tell(bridge, p, "Order not sent", "The server stopped while it was sending {order}, and IBKR doesn't have it. "
          "It waits for you in Orders: approve it again or reject it.")
    return "proposed"


def _hold(bridge, p: dict, e: Exception, now: datetime) -> None:
    if bridge.store.events_for(p["id"], "lookup_failed"):
        return                                           # told once
    bridge.store.log(p["id"], "lookup_failed", str(e) or type(e).__name__, now)
    bridge.store.db.commit()
    why = str(e) if isinstance(e, Unconfirmed) else "IBKR doesn't answer"
    _tell(bridge, p, "One order is not confirmed", "Sending {order} was interrupted. " + why.replace("{", "(") + ". The "
          "system asks again and doesn't send it a second time. You can check it in the IBKR app.")


def _tell(bridge, p: dict, title: str, text: str) -> None:
    it = p["intent"]
    notify = getattr(bridge, "notify", None)
    if not notify or not bridge.is_live(it):
        return
    what = f"{str(it.get('type', '')).replace('_', ' ')} {it.get('qty')} {it.get('symbol')} at {it.get('limit')}"
    try:
        notify(f"{it.get('symbol')}: {title[0].lower()}{title[1:]}", text.format(order=what), it.get("symbol"))
    except Exception:  # noqa: BLE001
        pass
