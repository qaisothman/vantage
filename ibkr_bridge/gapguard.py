"""Protection against gaps that resting stops can't catch.

1) EARNINGS: `earnings(bridge, remote, now)` at 15:40 ET on weekdays (marker .state/gapguard/done-<date>):
   for every REAL position whose own report is after today's close or before tomorrow's open:
     swing trades and bought options that aren't hedges -> SELL before the close (meta.rule 'earnings_exit'; the
                                                           standing 'exits' rule places it)
     long-term funds, income                            -> hold
     the owner's own positions and requests             -> Claude decides (agentic): hold, trim or hedge, and says why
   A sold stock is out for the report, so the report's gap can't touch it.

2) NIGHT STOPS: `night(bridge, remote, now)` from the overnight run, 20:00-03:50 ET: stop orders don't work then, so
   the guard reads IBKR's OVERNIGHT-venue quote for each real stock with a resting stop (read-only connection, client
   id 35) and, when the bid is under the stop's emergency line, sells through the overnight venue (limit NIGHT_SLIP
   under the bid, meta.rule 'night_stop', cancels the resting stop).
   No overnight quote = nothing happens (extstop.py watches again from 04:00).
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

from .store import ET

SWINGY = {"swing", "options"}
NIGHT_CLIENT = 35
STOCK_SLIP, OPTION_SLIP, NIGHT_SLIP = 0.005, 0.05, 0.01      # a sell limit under the last price / the bid


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def _next_day(d: date) -> date:
    n = d + timedelta(days=1)
    while n.weekday() >= 5:
        n += timedelta(days=1)
    return n


def reporting(events: dict, today: date) -> dict[str, str]:
    """{SYMBOL: 'tonight' | 'before the open'} for reports that land before the next session."""
    out = {}
    tom = _next_day(today).isoformat()
    for e in events.get("earnings") or []:
        when = str(e.get("when") or "").lower()
        if e.get("date") == today.isoformat() and "before" not in when:
            out[e["symbol"]] = "tonight"
        elif e.get("date") == tom and "after" not in when:
            out[e["symbol"]] = "before the open"
    return out


def earnings_plan(positions: list[dict], origins: dict, reports: dict[str, str],
                  today=None) -> tuple[list[dict], list[dict]]:
    """-> (sells, ask_claude) for real positions reporting before the next session.
    A leg of a spread is never sold alone: selling the long leg leaves a naked short call. A long-dated option
    (crash.LONG_KEEP_DTE days or more) holds through the report: the volatility drop after it matters less there."""
    from .crash import LONG_KEEP_DTE, days_left
    from .models import vertical_leg_keys
    from .sleeves import classify_position, _okey
    if today is None:
        from .store import ET
        today = datetime.now(ET).date()
    legs = vertical_leg_keys(positions)
    sells, ask = [], []
    for p in positions:
        sym = str(p.get("symbol", "")).upper()
        if sym not in reports or float(p.get("qty") or 0) <= 0:
            continue
        if str(p.get("sec_type")) == "OPT":
            if (sym, str(p.get("expiry")), float(p.get("strike") or 0), str(p.get("right") or "").upper()[:1]) in legs:
                continue
            dl = days_left(p, today)
            if dl is not None and dl >= LONG_KEEP_DTE:
                continue
        origin = origins.get(_okey(p))
        sleeve = classify_position(p, origin)
        m = (origin or {}).get("meta") or {}
        own = origin is None or m.get("asked")
        opt = str(p.get("sec_type")) == "OPT"
        if sleeve == "hedge" or m.get("hedge"):
            continue
        if own:
            ask.append(dict(p, when=reports[sym], sleeve=sleeve))
            continue
        if sleeve not in SWINGY:
            continue                                   # long-term funds, income: held through it
        px = float(p.get("market_price") or 0)
        if not px:
            continue
        common = dict(account="live", purpose="sleeve", ibkr_account=p.get("account"),
                      meta={"rule": "earnings_exit", "strategy": "protect", "of": m.get("strategy")})
        why = (f"EARNINGS EXIT: {sym} reports {reports[sym]}. A {'bought option' if opt else 'swing trade'} isn't held "
               f"through a report: a gap can jump the stop. Sold before the close.")
        if int(float(p["qty"])) < 1:      # under one share: the order API can't sell a fraction, so the owner is told
            ask.append(dict(p, when=reports[sym], sleeve=sleeve, fraction=True))
            continue
        if opt:
            sells.append(dict(type="option_close", symbol=sym, qty=int(p["qty"]), expiry=p["expiry"],
                              strike=float(p["strike"]), right=p["right"], limit=round(max(0.01, px * (1 - OPTION_SLIP)), 2),
                              rationale=why, **common))
        else:
            sells.append(dict(type="stock_sell", symbol=sym, qty=int(p["qty"]), limit=round(px * (1 - STOCK_SLIP), 2),
                              cancel_stops=True, outside_rth=True, rationale=why, **common))
    return sells, ask


def earnings(bridge, remote, now: datetime, log=print) -> dict:
    state = Path(bridge.cfg.state_path)
    from .sysctl import module_on as _mod_on
    if not _mod_on(state, "earnings_exit"):            # switched off on the Controls screen
        return dict(sold=[], asked=[], off=True)
    et = now.astimezone(ET)
    reports = reporting(_load(state / "events" / "doc.json", {}), et.date())
    snap = _load(state / "ibkr_live_snapshot.json", {})
    pos = snap.get("all_positions") or (snap.get("account") or {}).get("positions") or []
    if not reports or not pos:
        return dict(sold=[], asked=[])
    from .sleeves import origins
    sells, ask = earnings_plan(pos, origins(bridge.store), reports, today=et.date())
    sold = []
    for it in sells:
        try:
            p = bridge.propose(it, now=now)
            sold.append(f"{it['type'].replace('_', ' ')} {it['symbol']} -> {p['status']}")
        except Exception as e:  # noqa: BLE001
            log(f"earnings exit {it['symbol']}: {e!r}")
    if ask:
        from . import agentic
        for a in ask:
            agentic.enqueue(state, dict(
                kind="guard", ticker=a["symbol"], priority="high", book="real",
                title=f"{a['symbol']} reports {a['when']} — you hold it",
                body=((f"A {a.get('sleeve') or 'swing'} position of {a['qty']:g} share — under one share, so the "
                       f"earnings exit can't sell it (the order API takes whole shares). Tell the owner in one line: sell "
                       f"the fraction in the IBKR app before the report if they want out; no order from you.")
                      if a.get("fraction") else
                      (f"The owner's own position ({a['qty']:g} "
                       f"{'contracts' if str(a.get('sec_type')) == 'OPT' else 'shares'}, "
                       f"cost {float(a.get('avg_cost') or 0):.2f}, now {float(a.get('market_price') or 0):.2f}). Decide "
                       f"before the close: hold through the report, trim (prepare a sell) or hedge. "
                       f"get_events has the report. Say why in one line."))))
    if remote is not None and (sold or ask):
        try:
            names = sorted({*(s.split()[2] for s in sold), *(a["symbol"] for a in ask)})
            remote.alert("Earnings tonight: " + ", ".join(names),
                         ("\n".join(sold) or "") + ("\nClaude is deciding on your own positions." if ask else ""),
                         "EARNINGS", "normal", "orders", book="real", route=False)
        except Exception:  # noqa: BLE001
            pass
    log(f"gap guard: {len(sold)} earnings exits, {len(ask)} to Claude")
    return dict(sold=sold, asked=[a["symbol"] for a in ask])


# ------------------------------------------------------------------ night stops
MAX_SPREAD = 0.05      # overnight quote wider than this = too thin to trust
STRAY = 0.90           # a bid more than 10% under the last overnight trade = a stray quote


def sane_bid(q) -> tuple[float | None, str | None]:
    """(bid to act on, why not). A stray overnight bid can sit far under the last trade, and acting on it would sell
    well under the market. A bid only counts when the quote holds together: spread <= MAX_SPREAD and not far under
    the last overnight trade. (pure)"""
    if not isinstance(q, dict):
        return (float(q) if q else None), None
    bid, ask, last = (float(q.get(k) or 0) or None for k in ("bid", "ask", "last"))
    if not bid:
        return None, "no overnight bid"
    if ask and ask > bid and (ask - bid) / ((ask + bid) / 2) > MAX_SPREAD:
        return None, f"overnight quote too thin (bid {bid:.2f} / ask {ask:.2f})"
    if last and bid < STRAY * last:
        return None, f"stray bid {bid:.2f} vs last overnight trade {last:.2f}"
    return bid, None


def traded_through(q, stop: float) -> bool:
    """A stop only counts as broken overnight when a real overnight trade printed under it: thin overnight bids can sit
    under a stop while the trades stay above it. No trade printed yet -> the bid alone may decide, if it's sane."""
    if not isinstance(q, dict) or not q.get("last"):
        return True
    return float(q["last"]) < float(stop)


def night_breaks(positions: list[dict], stops: dict[str, float], quotes: dict, notes: list | None = None) -> list[dict]:
    """Real stocks whose overnight bid is under their resting stop -> sell intents (overnight venue)."""
    out = []
    for p in positions:
        sym = str(p.get("symbol", "")).upper()
        if str(p.get("sec_type")) != "STK" or float(p.get("qty") or 0) <= 0:
            continue
        stop = stops.get(sym)
        bid, why_not = sane_bid(quotes.get(sym))
        if stop and why_not and notes is not None and isinstance(quotes.get(sym), dict) \
                and float(quotes[sym].get("bid") or 1e9) < stop:
            notes.append(f"{sym}: under the stop on paper but not acted — {why_not}")
        if not stop or not bid or bid >= stop:
            continue
        if not traded_through(quotes.get(sym), stop):
            if notes is not None:
                notes.append(f"{sym}: bid {bid:.2f} under the {stop:.2f} stop but the last overnight trade "
                             f"{float(quotes[sym]['last']):.2f} is above it — not acted")
            continue
        if int(float(p["qty"])) < 1:      # under one share: nothing the order API can sell
            continue
        out.append(dict(type="stock_sell", symbol=sym, qty=int(p["qty"]), limit=round(bid * (1 - NIGHT_SLIP), 2),
                        cancel_stops=True, outside_rth=True, overnight=True, account="live", purpose="sleeve",
                        ibkr_account=p.get("account"),
                        rationale=(f"NIGHT STOP: {sym} {bid:.2f} on the overnight venue is under its {stop:.2f} stop. "
                                   f"Stop orders don't work 20:00-04:00, so the system sells "
                                   f"for it (limit {bid * (1 - NIGHT_SLIP):.2f})."),
                        meta={"rule": "night_stop", "strategy": "protect", "stop": stop, "bid": bid}))
    return out


def night_level(trigger: float, outside_rth: bool, ref, state, sym: str) -> float:
    """The level the night guard judges a resting stop at. A system stop rests for regular hours only and is judged at
    its wider emergency line (extstop.py); the owner's hand-placed stops are judged at their trigger."""
    if outside_rth or not ref:
        return float(trigger)
    from .extstop import emergency_level, atr_of
    return emergency_level(float(trigger), atr_of(state, sym))


def _ib_night(cfg, symbols: list[str]) -> tuple[dict[str, float], dict[str, float]]:
    """(resting SELL stop triggers, overnight bids) from the live gateway, read-only."""
    from ib_async import IB, Stock
    ib = IB()
    ib.connect(cfg.live.host, int(cfg.live.port), clientId=NIGHT_CLIENT, readonly=True, timeout=15)
    try:
        ib.reqMarketDataType(1)
        stops: dict[str, float] = {}
        for tr in ib.reqAllOpenOrders():
            o = tr.order
            if o.action == "SELL" and o.orderType in ("STP", "STP LMT") and o.auxPrice and o.auxPrice < 1e300:
                s = tr.contract.symbol.upper()
                lvl = night_level(float(o.auxPrice), bool(o.outsideRth), o.orderRef, cfg.state_path, s)
                stops[s] = max(stops.get(s, 0.0), lvl)
        bids: dict[str, float] = {}
        tickers = []
        for s in symbols:
            if s not in stops:
                continue
            base = ib.qualifyContracts(Stock(s, "SMART", "USD"))
            if not base:
                continue
            c = Stock(s, "OVERNIGHT", "USD", primaryExchange=base[0].primaryExchange)
            if not ib.qualifyContracts(c):
                continue
            tickers.append((s, ib.reqMktData(c, "", snapshot=True)))
        ib.sleep(4)
        for s, t in tickers:
            def _ok(x):
                return float(x) if x and x == x and x > 0 else None
            if _ok(t.bid) or _ok(t.last):
                bids[s] = dict(bid=_ok(t.bid), ask=_ok(t.ask), last=_ok(t.last))
        return stops, bids
    finally:
        ib.disconnect()


def night(bridge, remote, now: datetime, log=print, fetch=None) -> dict:
    from .overnight import session
    if session(now) != "overnight" or bridge.live_factory is None and fetch is None:
        return dict(sold=[])
    state = Path(bridge.cfg.state_path)
    from .sysctl import module_on as _mod_on
    if not _mod_on(state, "night_stop"):               # switched off on the Controls screen
        return dict(sold=[], off=True)
    snap = _load(state / "ibkr_live_snapshot.json", {})
    pos = [p for p in (snap.get("all_positions") or []) if str(p.get("sec_type")) == "STK"]
    done = _load(state / "gapguard" / "night.json", {})
    key = now.astimezone(ET).date().isoformat() if now.astimezone(ET).hour >= 20 else \
        (now.astimezone(ET).date() - timedelta(days=1)).isoformat()
    if done.get("night") != key:
        done = {"night": key, "sold": []}
    syms = [p["symbol"].upper() for p in pos if p["symbol"].upper() not in done["sold"]]
    if not syms:
        return dict(sold=[])
    try:
        stops, bids = (fetch or (lambda s: _ib_night(bridge.cfg, s)))(syms)
    except Exception as e:  # noqa: BLE001
        log(f"night stops: no overnight data ({e!r})")
        return dict(sold=[], error=str(e))
    sold = []
    skipped: list[str] = []
    for it in night_breaks([p for p in pos if p["symbol"].upper() in syms], stops, bids, skipped):
        try:
            p = bridge.propose(it, now=now)
            done["sold"].append(it["symbol"])
            sold.append(f"{it['symbol']} {it['qty']} @ {it['limit']:.2f} -> {p['status']}")
        except Exception as e:  # noqa: BLE001
            log(f"night stop {it['symbol']}: {e!r}")
    (state / "gapguard").mkdir(parents=True, exist_ok=True)
    (state / "gapguard" / "night.json").write_text(json.dumps(done))
    if sold and remote is not None:
        try:
            remote.alert("Night stop: selling " + ", ".join(s.split()[0] for s in sold), "\n".join(sold) +
                         "\nOvernight venue (stops don't work 20:00-04:00).", "MARKET", "high",
                         "orders", book="real", route=False)
        except Exception:  # noqa: BLE001
            pass
    for n in skipped:
        log(f"night stop {n}")
    log(f"night stops: {len(stops)} stops, {len(bids)} overnight quotes, {len(sold)} sold")
    return dict(sold=sold, stops=len(stops), quotes=len(bids), skipped=skipped)
