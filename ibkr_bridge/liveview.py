"""Live portfolio for the app. An IBKR login without a market-data subscription (IBKR Mobile on the owner's phone)
shows delayed / closing prices. The server's stream (stream.py) already holds live IBKR quotes for every real
position; this turns them into the app's 'quotes' doc every PUB_S seconds: positions (stocks + options) with last,
bid/ask, day change, day P&L (todaypnl.py), value, open P&L, the session (pre-market / regular / after hours /
overnight), the account totals, and a short watch list (index ETFs and the VIX). Pure build here; stream.run publishes it.
"""
from __future__ import annotations

import json
from datetime import datetime, time
from pathlib import Path

from .store import ET

PUB_S = 15.0          # in US trading hours (04:00-20:00 New York, weekdays)
PUB_QUIET_S = 300.0   # outside them
WATCH = ["SPY", "QQQ", "IWM", "VIX"]


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def session(now: datetime) -> str:
    et = now.astimezone(ET)
    if et.weekday() >= 5:
        return "closed"
    t = et.time()
    if t < time(4, 0) or t >= time(20, 0):
        return "overnight"
    if t < time(9, 30):
        return "pre"
    if t < time(16, 0):
        return "regular"
    return "after"


def busy(now: datetime) -> bool:
    return session(now) in ("pre", "regular", "after")


def opt_key(sym: str, expiry, strike, right) -> str:
    return f"{sym} {expiry} {float(strike):g}{str(right)[:1].upper()}"


def option_positions(state: Path) -> list[dict]:
    snap = _load(Path(state) / "ibkr_live_snapshot.json", {})
    out = []
    for p in snap.get("all_positions") or []:
        if p.get("sec_type") == "OPT" and float(p.get("qty") or 0) and p.get("expiry") and p.get("strike"):
            out.append(dict(key=opt_key(p["symbol"], p["expiry"], p["strike"], p.get("right") or "C"),
                            symbol=str(p["symbol"]).upper(), expiry=str(p["expiry"]), strike=float(p["strike"]),
                            right=str(p.get("right") or "C")[:1].upper()))
    from . import todaypnl
    for _, sec, sym, exp, strike, right in todaypnl.traded(state):      # closed today: its last close is still needed
        if sec == "OPT" and exp and strike:
            out.append(dict(key=opt_key(sym, exp, strike, right or "C"), symbol=sym, expiry=exp, strike=strike,
                            right=right or "C"))
    return out


def _mid(q: dict) -> float | None:
    """An option's live price: the bid/ask midpoint, else a last trade that differs from the previous close (a print
    today). After hours IBKR sends no bid/ask and `last` = an old close, which can be far from the option's value
    and is not a price; None lets the caller fall back."""
    b, a = q.get("bid"), q.get("ask")
    if b and a and a >= b:
        return (b + a) / 2
    last, prev = q.get("last"), q.get("prevClose")
    if last and (not prev or abs(float(last) - float(prev)) > 1e-9):
        return last
    return None


def _mult(fill: dict) -> float:
    return float(fill.get("mult") or 1) if fill.get("sec") == "STK" else max(float(fill.get("mult") or 0), 100.0)


def resting_stops(snap: dict) -> dict:
    """Highest SELL stop trigger working at IBKR per stock (bracket children of unfilled buys excluded). (pure)
    The Lock Screen Live Activity shows how far each trade is from its stop."""
    orders = [o for o in snap.get("open_orders") or [] if str(o.get("sec_type") or "STK") == "STK"]
    buys = {o.get("order_id") for o in orders if o.get("action") == "BUY"}
    out: dict = {}
    for o in orders:
        if o.get("action") != "SELL" or o.get("type") not in ("STP", "STP LMT", "TRAIL", "TRAIL LIMIT"):
            continue
        if o.get("parent") and o.get("parent") in buys:
            continue
        sym = str(o.get("symbol") or "").upper()
        try:
            px = float(o.get("stop") or 0)
        except (TypeError, ValueError):
            continue
        if px > 0:
            out[sym] = max(out.get(sym, 0.0), px)
    return out


def build(state: Path, quotes: dict, now: datetime) -> dict:
    """quotes = stream snapshot {SYM or option key: {last, prevClose, bid, ask, ...}} -> the app's live portfolio."""
    from . import todaypnl
    from .pnlbook import contract_key
    snap = _load(Path(state) / "ibkr_live_snapshot.json", {})
    stops = resting_stops(snap)
    try:
        traded = todaypnl.trades(state, now)
    except Exception as e:  # noqa: BLE001 - without today's trades there is no right figure: show none
        print(f"profit of today: {e}")
        traded = None
    rows, tot_val, tot_day, tot_open, missing = [], 0.0, 0.0, 0.0, []
    for p in snap.get("all_positions") or []:
        qty = float(p.get("qty") or 0)
        if not qty:
            continue
        sym = str(p.get("symbol", "")).upper()
        is_opt = p.get("sec_type") == "OPT"
        mult = 100.0 if is_opt else 1.0
        key = opt_key(sym, p["expiry"], p["strike"], p.get("right") or "C") if is_opt else sym
        q = quotes.get(key) or {}
        # broker.account_state already divides IBKR's option averageCost by 100, so the snapshot's
        # avg_cost is the per-share premium for options too: do not divide again
        avg = float(p.get("avg_cost") or 0)
        live = (_mid(q) if is_opt else q.get("last")) or None
        px = live or float(p.get("market_price") or 0) or None
        prev = q.get("prevClose")
        value = (px or 0) * qty * mult
        fills = (traded or {}).pop(contract_key(p.get("account") or "", "OPT" if is_opt else "STK", sym, p.get("expiry"),
                                                p.get("strike"), p.get("right")), [])
        day = todaypnl.result(fills, qty, p.get("read_at") or snap.get("read_at"), px, prev, mult) \
            if traded is not None else None
        opn = ((px - avg) * qty * mult) if px and avg else None
        rows.append(dict(symbol=sym, key=key, secType="OPT" if is_opt else "STK", qty=qty,
                         expiry=p.get("expiry"), strike=p.get("strike"), right=p.get("right"),
                         avg=round(avg, 4) if avg else None, last=round(px, 4) if px else None,
                         bid=q.get("bid"), ask=q.get("ask"), prevClose=prev,
                         chg=round(px / prev - 1, 4) if px and prev else None,
                         dayPnl=round(day, 2) if day is not None else None, value=round(value, 2),
                         openPnl=round(opn, 2) if opn is not None else None,
                         openPct=round(px / avg - 1, 4) if px and avg else None,
                         live=bool(live), account=p.get("role") or p.get("account"),
                         stop=None if is_opt else stops.get(sym)))
        tot_val += value
        tot_day += day or 0.0
        missing += [key] if day is None else []
        tot_open += opn or 0.0
    rows.sort(key=lambda r: -abs(r["value"]))
    closed = []
    for (_, sec, sym, exp, strike, right), fills in (traded or {}).items():      # traded today, not held any more
        key = opt_key(sym, exp, strike or 0, right or "C") if sec != "STK" else sym
        day = todaypnl.result(fills, 0.0, None, None, (quotes.get(key) or {}).get("prevClose"), _mult(fills[0]))
        if todaypnl.newer(fills, snap.get("read_at")) and todaypnl.net(fills) > 1e-9:
            continue                                     # just bought: the next snapshot has it
        closed.append(dict(key=key, symbol=sym, dayPnl=round(day, 2) if day is not None else None))
        tot_day += day or 0.0
        missing += [key] if day is None else []
    accts = snap.get("accounts") or []
    cash = sum(float(a.get("cash") or 0) for a in accts)
    nl_snap = sum(float(a.get("netLiq") or 0) for a in accts)
    pos_snap = sum(float(v.get("value") or 0) for a in accts for v in (a.get("positions") or []))
    nl_live = round(nl_snap - pos_snap + tot_val, 2) if nl_snap else None
    watch = []
    for s in WATCH:
        q = quotes.get(s) or {}
        if q.get("last"):
            watch.append(dict(symbol=s, last=q["last"], chg=round(q["last"] / q["prevClose"] - 1, 4)
                              if q.get("prevClose") else None))
    return dict(asOf=now.isoformat(timespec="seconds"), session=session(now), source="IBKR live (server)",
                netLiq=nl_live, cash=round(cash, 2), positionsValue=round(tot_val, 2),
                dayPnl=round(tot_day, 2) if traded is not None else None, dayMissing=sorted(set(missing)), closed=closed,
                openPnl=round(tot_open, 2), positions=rows, watch=watch)


FALLBACK_S = 600


def fallback_publish(state, remote, now: datetime | None = None) -> bool:
    """With the live gateway down the stream publishes nothing and the app would keep an old 'quotes' doc. When the
    stream's quotes file is > 10 min old, rebuild the live portfolio from the last snapshot (positions + resting
    stops) and the last known prices, every 10 min."""
    import time as _t
    from datetime import timezone
    st = Path(state)
    qf = st / "stream" / "quotes.json"
    try:
        age = _t.time() - qf.stat().st_mtime
    except OSError:
        age = 1e9
    mark = st / "stream" / "fallback_pub"
    try:
        last = mark.stat().st_mtime
    except OSError:
        last = 0
    if age < FALLBACK_S or _t.time() - last < FALLBACK_S or remote is None:
        return False
    quotes = (_load(qf, {}) or {}).get("quotes") or {}
    doc = build(st, quotes, now or datetime.now(timezone.utc))
    doc["source"] = "last snapshot (live prices offline)"
    remote.publish("quotes", doc)
    try:                     # the widget / Today 'what to do' + 30-day results come from the stream too
        from . import widgetdoc
        from .store import Store
        widgetdoc.publish(st, Store(st / "ibkr.db"), remote, now or datetime.now(timezone.utc))
    except Exception:  # noqa: BLE001
        pass
    mark.parent.mkdir(parents=True, exist_ok=True)
    mark.write_text(str(_t.time()))
    return True
