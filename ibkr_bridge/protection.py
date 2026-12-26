"""What already protects each stock position.

A job that sees no stop on a holding that has one would prepare a second stock_stop, which cancels the stop that rests.
This module gives every job the same view.

`of(state, store)` -> {(live: bool, SYMBOL): {disaster, source, why, atIBKR}}; disaster = the stop resting at IBKR, from:
  filled / working stock_stop orders   a protective STP / STP LMT at IBKR
  filled stock_buy orders              the child stop attached to the buy (server_stop or stop), last LOOKBACK_DAYS
  a fresh snapshot of the real accounts, which decides for real positions: no SELL stop there = not protected
Held quantities are checked against the snapshots so closed positions drop out.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

LOOKBACK_DAYS = 100


def _load(p: Path, d):
    try:
        return json.loads(p.read_text())
    except Exception:  # noqa: BLE001
        return d


def held(state: Path) -> dict:
    """{(live, SYMBOL): qty} for stock positions in the paper + every real account."""
    out = {}
    paper = (_load(state / "ibkr_snapshot.json", {}).get("account") or {}).get("positions") or []
    ls = _load(state / "ibkr_live_snapshot.json", {})
    live = ls.get("all_positions") or (ls.get("account") or {}).get("positions") or []
    for is_live, pos in ((False, paper), (True, live)):
        for p in pos:
            if p.get("sec_type", "STK") == "STK" and float(p.get("qty") or 0) > 0:
                k = (is_live, str(p["symbol"]).upper())
                out[k] = out.get(k, 0) + float(p["qty"])
    return out


def of(state: Path, store=None, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    have = held(state)
    out: dict = {}

    def put(k, **v):
        if k in have:
            cur = out.get(k)
            if not cur or (v.get("disaster") or 0) > (cur.get("disaster") or 0):
                out[k] = {**(cur or {}), **{x: y for x, y in v.items() if y is not None}}

    if store is not None:
        since = (now - timedelta(days=LOOKBACK_DAYS)).isoformat()
        for p in sorted(store.list(statuses=("filled",), limit=5000), key=lambda p: p.get("created_at") or ""):
            it = p["intent"]
            if (p.get("created_at") or "") < since or it.get("type") not in ("stock_buy", "stock_stop"):
                continue
            k = (it.get("account") == "live", str(it.get("symbol", "")).upper())
            if it.get("purpose") == "core":
                continue                                       # long-term funds: rebalanced, never stopped
            if it["type"] == "stock_stop":
                put(k, disaster=float(it["stop"]), source="your stop",
                    why=f"protective stop {float(it['stop']):.2f} rests at IBKR")
            elif it.get("server_stop") or it.get("stop"):
                d = float(it.get("server_stop") or it["stop"])
                put(k, disaster=d, source="attached", why=f"stop {d:.2f} rests at IBKR (attached to the buy)")
        # A protective stop RESTING at IBKR is a submitted stock_stop (it only becomes 'filled' when it sells). The
        # newest one is the live stop: the broker cancels older stops when it places it, so it replaces whatever the
        # attached stops of old buys said.
        for p in sorted(store.list(statuses=("submitted",), limit=1000), key=lambda p: p.get("created_at") or ""):
            it = p["intent"]
            if it.get("type") != "stock_stop":
                continue
            k = (it.get("account") == "live", str(it.get("symbol", "")).upper())
            if k in have:
                out[k] = dict(out.get(k) or {}, disaster=float(it["stop"]), source="your stop",
                              why=f"protective stop {float(it['stop']):.2f} is working at IBKR")
    return _ibkr_truth(state, out, have, now)


STOP_TYPES = ("STP", "STP LMT", "TRAIL", "TRAIL LIMIT")
FRESH_MIN = 20


def _ibkr_truth(state: Path, out: dict, have: dict, now: datetime) -> dict:
    """The store only says what was ORDERED; a stop listed there may have filled or been cancelled since. When the
    real-account snapshot is fresh, what IS working at IBKR decides for real positions: no SELL stop there = not
    protected."""
    ls = _load(state / "ibkr_live_snapshot.json", {})
    try:
        at = datetime.fromisoformat(str(ls.get("at")))
        fresh = (now - at).total_seconds() <= FRESH_MIN * 60
    except (TypeError, ValueError):
        fresh = False
    if not fresh or "open_orders" not in ls or ls.get("orders_ok") is False:
        return out                                   # no (trustworthy) view of IBKR's orders: the store's belief stays
    orders = [o for o in ls.get("open_orders") or [] if str(o.get("sec_type") or "STK") == "STK"]
    buys = {o.get("order_id") for o in orders if o.get("action") == "BUY"}
    stops: dict[str, list] = {}
    for o in orders:
        if o.get("action") == "SELL" and o.get("type") in STOP_TYPES and not (o.get("parent") and o.get("parent") in buys):
            stops.setdefault(str(o.get("symbol") or "").upper(), []).append(o)
    for (is_live, sym), qty in have.items():
        if not is_live:
            continue
        k = (True, sym)
        st = stops.get(sym) or []
        cur = out.get(k)
        if st:
            px = max(float(o.get("stop") or 0) for o in st)
            n = sum(float(o.get("qty") or 0) for o in st)
            out[k] = dict(cur or {}, disaster=px, source="IBKR", atIBKR=True,
                          why=f"stop {px:.2f} working at IBKR for {n:g} of {qty:g} shares")
        elif cur:
            del out[k]                                   # the store remembered a stop that isn't there any more
    return out


def at_ibkr(p: dict | None) -> bool:
    """A stop really rests at IBKR for it (False = nothing protects it)."""
    return bool(p) and p.get("atIBKR") is not False and p.get("disaster") is not None


def line(p: dict | None) -> str:
    return p["why"] if p else "no stop"
