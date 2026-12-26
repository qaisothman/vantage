"""Positions board: ONE plan per holding.

Several rules can move or sell the same shares: the IBKR bracket stop, the stop check, the crash / shock protocol, the
earnings gap guard, Claude's decisions, the owner's orders. Each acts on its own, so they can contradict each other.
This board puts, for every real holding, what is REALLY working at IBKR next to what every rule wants, and names the
contradictions:

  danger  held stock without a stop at IBKR · stops for more shares than held (a fill would open a short) ·
          sells (working + waiting) for more than held
  warn    stops for fewer shares than held
  info    what each rule will do next (stop check, earnings tomorrow, crash class)

Nothing here places or moves an order. Claude reads it (agent get_positions); the executor (executor.py,
protect process every 60 s) fixes the danger lines itself: it restores a missing stop, resizes over-covering
stops, withdraws extra waiting sells, and ranks every new sell so one exit per holding goes in. Rows carry
the owner (the strategy that opened it, or "yours") and whether it is still in its first sessions (room.py).
"""
from __future__ import annotations

import json
import time as _time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .accounts import LEVERAGED
from .config import LONG_TERM_FUNDS
from .store import ET

STOP_TYPES = ("STP", "STP LMT", "TRAIL", "TRAIL LIMIT")
FUND = "long-term fund"


def _load(p, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def _f(x, d=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def _quotes(state: Path) -> dict:
    """Fresh IBKR stream prices (< 2 min), else nothing (the snapshot's market price is used instead)."""
    q = _load(state / "stream" / "quotes.json", {})
    try:
        if _time.time() - float(q.get("ts") or 0) > 120:
            return {}
    except (TypeError, ValueError):
        return {}
    return {str(k).upper(): v for k, v in (q.get("quotes") or {}).items()}


def _at_earnings(p: dict, origin: dict | None) -> str:
    """What gapguard.earnings_plan does with a stock that reports before the next session."""
    from .gapguard import SWINGY
    from .sleeves import classify_position
    if origin is None or (origin.get("meta") or {}).get("asked"):
        return "your own position: Claude decides before the close whether to hold, trim or hedge"
    return "a swing trade is sold before the close ahead of the report" if classify_position(p, origin) in SWINGY else \
        "a long-term holding is held through the report"


def _pending_exits(store) -> dict[str, dict]:
    """Real-money sells waiting or approved in the store (not yet at IBKR), per symbol: shares, and what they do to
    the resting stops when they go out (broker.place): 'cancel' (cancel_stops — the stops go first), 'of'
    (cancel_stops_of — only the stops carrying that buy's order reference go), 'keep' (keep_qty — the stops shrink
    to the shares that stay) or 'add' (the stops stay)."""
    out: dict[str, dict] = {}
    if store is None:
        return out
    try:
        for p in store.list(statuses=("proposed", "approved")):
            it = p["intent"]
            if it.get("account") != "live" or it.get("type") not in ("stock_sell",):
                continue
            s = str(it.get("symbol") or "").upper()
            e = out.setdefault(s, dict(qty=0.0, modes=set(), keep=None, refs=set()))
            e["qty"] += _f(it.get("qty"))
            if it.get("cancel_stops"):
                e["modes"].add("cancel")
            elif it.get("cancel_stops_of"):
                e["modes"].add("of")
                e["refs"].add(str(it["cancel_stops_of"]))
            elif it.get("keep_qty") is not None:
                e["modes"].add("keep")
                k = _f(it.get("keep_qty"))
                e["keep"] = k if e["keep"] is None else min(e["keep"], k)
            else:
                e["modes"].add("add")
    except Exception:  # noqa: BLE001
        pass
    return out


def _stops_after(pe: dict, stops: list[dict]) -> float:
    """Shares the resting stops still cover once the waiting sells go out. Several sells on one symbol go out in
    an order nobody knows: the largest of what each kind leaves is counted."""
    full = sum(_f(o.get("qty")) for o in stops)
    left = []
    for m in pe.get("modes") or ():
        if m == "cancel":
            left.append(0.0)
        elif m == "of":
            left.append(full - sum(_f(o.get("qty")) for o in stops if str(o.get("ref") or "") in pe["refs"]))
        elif m == "keep":
            left.append(min(full, float(pe.get("keep") or 0.0)))
        else:
            left.append(full)
    return max(left) if left else full


def build(state, store=None, now: datetime | None = None) -> dict:
    state = Path(state)
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(ET).date()
    snap = _load(state / "ibkr_live_snapshot.json", {})
    q = _quotes(state)
    orders = [o for o in snap.get("open_orders") or [] if str(o.get("sec_type") or "STK") == "STK"]
    audit = {str(r.get("symbol") or "").upper(): r for r in (_load(state / "stopaudit" / "last.json", {}).get("rows") or [])
             if r.get("kind") != "option"}
    try:
        from .events import load as ev_load, near
        evdoc = ev_load(state)
        nxt = today + timedelta(days=3 if today.weekday() == 4 else 1)
    except Exception:  # noqa: BLE001
        evdoc, near, nxt = {}, None, today
    pend = _pending_exits(store)
    try:                                       # who owns each holding + how long it has been held (executor/room)
        from .room import entry_intents, last_buy, closes_since, _fills, BREATH_CLOSES
        ents = entry_intents(store) if store is not None else {}
        fills = _fills(state)
    except Exception:  # noqa: BLE001
        ents, fills, last_buy = {}, [], None

    rows, conflicts = [], []

    def flag(sym, sev, what, fix=""):
        conflicts.append(dict(symbol=sym, severity=sev, what=what, fix=fix))
        return dict(severity=sev, what=what, fix=fix)

    for p in snap.get("all_positions") or []:
        if str(p.get("sec_type") or "STK") != "STK" or _f(p.get("qty")) <= 0:
            continue
        sym = str(p.get("symbol") or "").upper()
        held = _f(p.get("qty"))
        avg = _f(p.get("avg_cost"))
        qq = q.get(sym) or {}
        last = _f(qq.get("last")) or _f(p.get("market_price")) or avg
        mine = [o for o in orders if str(o.get("symbol") or "").upper() == sym
                and (not p.get("account") or not o.get("account") or o.get("account") == p.get("account"))]
        stops = [o for o in mine if o.get("action") == "SELL" and o.get("type") in STOP_TYPES]
        sells = [o for o in mine if o.get("action") == "SELL" and o.get("type") not in STOP_TYPES]
        # bracket stops of buys that haven't filled yet are not protecting these shares
        working_buy_ids = {o.get("order_id") for o in mine if o.get("action") == "BUY"}
        part_filled = {o.get("order_id") for o in mine if o.get("action") == "BUY" and _f(o.get("filled")) > 0}
        # the stop of a buy that has filled SOME shares can sell its whole size
        buy_live = sum(_f(o.get("qty")) for o in stops if o.get("parent") and o.get("parent") in part_filled)
        stops = [o for o in stops if not (o.get("parent") and o.get("parent") in working_buy_ids)]
        stop_px = max((_f(o.get("stop")) for o in stops), default=0.0) or None
        stop_qty = sum(_f(o.get("qty")) for o in stops)
        sell_qty = sum(_f(o.get("qty")) for o in sells)
        kind = FUND if sym in LONG_TERM_FUNDS else "leveraged ETF" if sym in LEVERAGED else "stock"
        pe = pend.get(sym) or {}
        wait_qty = float(pe.get("qty") or 0.0)
        row = dict(symbol=sym, account=p.get("account"), kind=kind, qty=held, avg=round(avg, 2), last=round(last, 2),
                   pnlPct=round((last / avg - 1) * 100, 1) if avg else None, stopAtIBKR=stop_px, stopQty=stop_qty,
                   stops=len(stops), workingSells=sell_qty, waitingSells=wait_qty, wanted=[], problems=[],
                   buyStopsLive=buy_live, handStops=sum(1 for o in stops if not o.get("ref")),
                   trailStops=sum(1 for o in stops if str(o.get("type") or "").startswith("TRAIL")))
        ent = (ents.get(sym) or {}).get("meta") or {}
        row["owner"] = ent.get("strategy") or ("yours" if not ents.get(sym) else "system")
        try:                                   # whoever bought LAST owns it (e.g. an add in the IBKR app)
            from .handsoff import last_buyer as _lb
            if _lb(state, store, sym) == "owner":
                row["owner"] = "yours"
        except Exception:  # noqa: BLE001
            pass
        try:                                   # hands-off holdings (handsoff.py)
            from .handsoff import active as _hands
            ho = _hands(state, sym, store)
            if ho:
                row["handsOff"] = ho
        except Exception:  # noqa: BLE001
            pass
        try:
            lb = last_buy(fills, sym) if last_buy else None
            row["sessionsHeld"] = closes_since(lb["t"], now) if lb else None
            row["room"] = bool(lb) and row["sessionsHeld"] < BREATH_CLOSES
        except Exception:  # noqa: BLE001
            row["sessionsHeld"], row["room"] = None, False
        # --- what each rule wants
        a = audit.get(sym)
        if a and a.get("stop"):
            row["wanted"].append(dict(rule="stop check", stop=a.get("stop"), action=a.get("action"), why=a.get("why")))
        if near is not None and evdoc:
            ev = [e for e in near(evdoc, sym, today, nxt) if e.get("symbol") == sym]
            if ev:
                row["wanted"].append(dict(rule="earnings gap guard", action="reports " + str(ev[0].get("date")),
                                          why=_at_earnings(p, ents.get(sym))))
        if kind == "leveraged ETF":
            row["wanted"].append(dict(rule="shock / crash protocol", action="sold first on a shock day"))
        # --- contradictions
        protected = kind != FUND
        if protected and not stops and snap.get("orders_ok") is False and (
                not snap.get("orders_failed") or str(p.get("account") or "") in snap["orders_failed"]):
            row["problems"].append(flag(sym, "info", f"{sym}: IBKR's orders could not be read — its stop is unknown",
                                        "wait for the next snapshot; get_orders(fresh=true) to check now"))
        elif protected and not stops and 0 < held < 1:
            # IBKR takes no stop on a fraction of a share: info, not a "NO stop" alarm
            row["problems"].append(dict(severity="info", what=f"{sym}: {held:g} share (a fraction) has no stop — IBKR "
                                        "doesn't take stops on fractions; watch it with an alert / tripwire", fix=""))
        # (a fraction left: no stop on it) All of it came from a buy still filling: that buy's attached stop
        # covers it (and a second stop on top could sell more than is held)
        elif protected and not stops and buy_live > 0 and held - buy_live < 1:
            row["problems"].append(dict(severity="info", what=f"{sym}: covered by the stop of a buy that is still "
                                        f"filling ({buy_live:g} sh)", fix=""))
        elif protected and not stops:
            row["problems"].append(flag(sym, "danger", f"{sym}: {held:g} shares held with NO stop at IBKR",
                                        "manage_stop with a stop under support, or sell"))
        if stops and stop_qty > held + 1e-6:
            row["problems"].append(flag(sym, "danger", f"{sym}: stops cover {stop_qty:g} shares but {held:g} are held "
                                        "— a fill would open a short", "manage_stop fit_size=true"))
        elif stops and protected and stop_qty < held - 1e-6:
            if held - stop_qty < 1:                      # a fractional remainder: IBKR takes no stop on it
                row["problems"].append(dict(severity="info", what=f"{sym}: the fractional {held - stop_qty:g} share "
                                            "has no stop (IBKR doesn't take stops on fractions)", fix=""))
            else:
                row["problems"].append(flag(sym, "warn", f"{sym}: only {stop_qty:g} of {held:g} shares have a stop",
                                            "the positions fixer adds a stop for the rest at the same level "
                                            "(stop_topup)"))
        # A waiting sell with cancel_stops takes the stops away when it goes out, so the stop and the sell never
        # both fill. Counting them together would flag a false oversell. What is at IBKR now and what will be
        # there after the waiting sells go out are checked separately; the larger is what could be sold.
        now_out = sell_qty + stop_qty if sell_qty else 0.0
        stops_after = _stops_after(pe, stops)
        after_out = sell_qty + wait_qty + stops_after if wait_qty else 0.0
        total_out = max(now_out, after_out)
        if total_out > held + 1e-6:
            counted = stops_after if after_out >= now_out else stop_qty
            row["problems"].append(flag(sym, "danger", f"{sym}: sells for {total_out:g} shares (working {sell_qty:g}, "
                                        f"waiting {wait_qty:g}, stops {counted:g}) vs {held:g} held",
                                        "withdraw the extra sell or shrink the stop"))
        want = _f((a or {}).get("stop"))
        if stop_px and stop_px * 1.005 < want < last:
            row["problems"].append(dict(severity="info", what=f"{sym}: the stop check wants the stop at {want:g} "
                                        f"(working {stop_px:g}) — it moves on its next run", fix=""))
        try:                                   # the position's thesis (mind.py)
            from .mind import short as _thesis
            th = _thesis(state, sym)
            if th:
                row["thesis"] = th
        except Exception:  # noqa: BLE001
            pass
        row["plan"] = (f"owner {row['owner']}" + (" · in its first sessions (room: only emergency / Claude / your "
                                                  "word sell it; no stop raises toward cost)" if row.get("room") else "")
                       + " · ") + \
            (f"stop {stop_px:g} at IBKR for {stop_qty:g}/{held:g}" if stop_px else "no stop at IBKR") + \
            (f" · {sell_qty:g} for sale" if sell_qty else "") + \
            (f" · {wait_qty:g} waiting to sell" if wait_qty else "")
        rows.append(row)

    # options: the exits resting at IBKR
    opts = []
    oc = [o for o in snap.get("open_orders") or [] if o.get("sec_type") == "OPT"]
    for p in snap.get("all_positions") or []:
        if str(p.get("sec_type")) != "OPT" or _f(p.get("qty")) <= 0:
            continue
        sym = str(p.get("symbol") or "").upper()
        key = f"{sym} {p.get('expiry')} {_f(p.get('strike')):g}{str(p.get('right') or '')[:1]}"
        rs = [o for o in oc if str(o.get("symbol") or "").upper() == sym and str(o.get("expiry")) == str(p.get("expiry"))
              and abs(_f(o.get("strike")) - _f(p.get("strike"))) < 1e-6 and o.get("action") == "SELL"]
        o_row = dict(contract=key, qty=_f(p.get("qty")), avg=round(_f(p.get("avg_cost")), 2),
                     restingExits=[dict(type=o.get("type"), stop=o.get("stop"), limit=o.get("limit"), qty=o.get("qty"))
                                   for o in rs])
        try:
            from .mind import short as _thesis
            th = _thesis(state, key)
            if th:
                o_row["thesis"] = th
        except Exception:  # noqa: BLE001
            pass
        if sum(_f(o.get("qty")) for o in rs) > _f(p.get("qty")) + 1e-6:
            o_row["problem"] = flag(key, "danger", f"{key}: resting sells for more contracts than held", "cancel the extra")
        opts.append(o_row)

    order = {"danger": 0, "warn": 1, "info": 2}
    conflicts.sort(key=lambda c: (order.get(c["severity"], 3), c["symbol"]))
    n = {s: sum(1 for c in conflicts if c["severity"] == s) for s in ("danger", "warn")}
    head = ("No contradictions — every holding has one plan" if not (n["danger"] or n["warn"]) else
            f"{n['danger']} to fix now, {n['warn']} to look at")
    return dict(at=now.isoformat(timespec="seconds"), snapshotAt=snap.get("at"), headline=head, counts=n,
                stocks=rows, options=opts, conflicts=conflicts)
