"""Total money at risk across every position and order at once ("portfolio heat"): if every stop hits, what is the
loss? The limits per trade don't answer that, because several small risks add up.

  heat = held positions  (live price − the stop that sells it) × shares; no stop = NO_STOP_PCT of its value, flagged
       + bought options  (what they're worth now: they can go to zero; hedge puts listed apart)
       + sold spreads    (max loss)
       + working buys at IBKR and waiting real proposals: (limit − stop) × shares, premium, spread max loss
  gap  = the same with every stock gapping one daily range through its stop (a stop-limit can be skipped)
Not counted: the long-term funds (no stops by design; shown as "a 20% market fall costs $X").

It is information: nothing is shrunk, refused or made to wait for it. The Total risk page, Claude's prompts and the
order card show it. The limits are in risk.check_live.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import LONG_TERM_FUNDS
from .stops import HELD_MAX

NO_STOP_PCT = HELD_MAX        # a position without a stop is counted at the widest stop a holding can have
DEFAULT_ATR = 0.03
MARKET_FALL = 0.20
OPENS = ("stock_buy", "option_buy", "put_spread_open", "csp_open", "debit_spread_open")
INDEX_HEDGE = {"SPY", "QQQ", "IWM", "DIA"}      # a bought put on one of these is a hedge


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def net_liq(snap: dict) -> float:
    cards = [c for c in snap.get("accounts") or [] if c.get("netLiq") is not None]
    if cards:
        return float(sum(float(c["netLiq"]) for c in cards))
    return float((snap.get("account") or {}).get("net_liq") or 0)


def prices(state: Path) -> dict:
    """{SYM or 'SYM YYYYMMDD 55P': last} from the IBKR stream (< 1 day old), then the stop audit."""
    out: dict = {}
    for r in _load(Path(state) / "stopaudit" / "last.json", {}).get("rows") or []:
        if r.get("last"):
            out[str(r["symbol"])] = float(r["last"])
    q = _load(Path(state) / "stream" / "quotes.json", {})
    if time.time() - float(q.get("ts") or 0) < 86400:
        for k, v in (q.get("quotes") or {}).items():
            px = v.get("last") or ((v.get("bid") or 0) + (v.get("ask") or 0)) / 2 or None
            if px:
                out[k] = float(px)
    return out


def atrs(state: Path) -> dict:
    return {str(r["symbol"]): float(r["atrPct"]) for r in
            _load(Path(state) / "stopaudit" / "last.json", {}).get("rows") or [] if r.get("atrPct")}


def share_stops(snap: dict) -> dict[str, float]:
    """{SYM: highest stop resting at IBKR}. A stop that waits for its buy to fill protects nothing yet."""
    out: dict[str, float] = {}
    orders = snap.get("open_orders") or []
    buys = {o.get("order_id") for o in orders if o.get("action") == "BUY" and o.get("order_id")}
    for o in orders:
        if o.get("action") == "SELL" and o.get("type") in ("STP", "STP LMT", "TRAIL") and o.get("stop") \
                and o.get("sec_type", "STK") == "STK" and not (o.get("parent") and o.get("parent") in buys):
            s = str(o.get("symbol") or "").upper()
            out[s] = max(out.get(s, 0.0), float(o["stop"]))
    return out


def resting_stops(snap: dict, state: Path, store=None, now: datetime | None = None) -> dict:
    """{SYM: highest stop that sells the shares} — IBKR open orders (snapshot), the stop audit's reading, and
    protection.of (stops of filled buys, stock_stop orders)."""
    out: dict = {}

    def put(s, v):
        try:
            v = float(v)
        except (TypeError, ValueError):
            return
        if v > 0:
            out[s] = max(out.get(s, 0.0), v)
    held = {str(p.get("symbol", "")).upper() for p in snap.get("all_positions") or []
            if p.get("sec_type", "STK") == "STK" and float(p.get("qty") or 0) > 0}
    for o in snap.get("open_orders") or []:
        # a stop attached to a buy counts once the shares are held (the buy filled; its child is live)
        if o.get("sec_type", "STK") == "STK" and o.get("action") == "SELL" and \
                o.get("type") in ("STP", "STP LMT", "TRAIL") and o.get("stop") and \
                (not o.get("parent") or str(o.get("symbol", "")).upper() in held):
            put(str(o["symbol"]).upper(), o["stop"])
    for r in _load(Path(state) / "stopaudit" / "last.json", {}).get("rows") or []:
        if r.get("kind") == "stock" and r.get("current"):
            put(str(r["symbol"]).upper(), r["current"])
    try:
        from .protection import of
        for (live, s), p in of(Path(state), store, now).items():
            if live:
                put(s, p.get("stop") or p.get("disaster"))
    except Exception:  # noqa: BLE001
        pass
    if store is not None:                       # the owner's protective stops working at IBKR (submitted stock_stop)
        for p in store.list(statuses=("submitted",), limit=500):
            it = p["intent"]
            if it.get("account") == "live" and it.get("type") == "stock_stop":
                put(str(it.get("symbol", "")).upper(), it.get("stop"))
    return out


def _okey(p: dict) -> str:
    try:
        return f"{p['symbol']} {p['expiry']} {float(p['strike']):g}{str(p['right'])[:1]}"
    except (KeyError, TypeError, ValueError):
        return str(p.get("symbol"))


def intent_risk(it: dict) -> float:
    """Loss to the stop / max loss of one opening intent (dollars)."""
    t = it.get("type")
    try:
        q, lim = int(it.get("qty") or 0), float(it.get("limit") or 0)
        if t == "stock_buy":
            stop = float(it.get("stop") or 0)
            return max(0.0, (lim - stop) * q) if stop else lim * q * NO_STOP_PCT
        if t in ("option_buy", "debit_spread_open"):
            return lim * 100 * q
        if t == "put_spread_open":
            return max(0.0, (float(it["short_strike"]) - float(it["long_strike"]) - lim) * 100 * q)
        if t == "csp_open":                     # uncapped on real money is refused anyway; count a 20% fall
            return float(it["strike"]) * 100 * q * MARKET_FALL
    except (KeyError, TypeError, ValueError):
        pass
    return 0.0


def _is_hedge(it_or_pos: dict) -> bool:
    m = it_or_pos.get("meta") or {}
    if m.get("hedge"):
        return True
    return str(it_or_pos.get("right") or "").upper()[:1] == "P" and \
        str(it_or_pos.get("symbol", "")).upper() in INDEX_HEDGE and float(it_or_pos.get("qty") or 0) > 0


def compute(state: Path, store=None, now: datetime | None = None, snap: dict | None = None,
            extra: dict | None = None, committed_only: bool = False, skip_intent: dict | None = None,
            px: dict | None = None) -> dict:
    """-> {netLiq, total, totalPct, gap, gapPct, held, working, waiting, hedges, core, rows[], notes}.
    extra = an opening intent to add (what-if); committed_only = leave out ideas still waiting for a tap."""
    state = Path(state)
    now = now or datetime.now(timezone.utc)
    snap = snap if snap is not None else _load(state / "ibkr_live_snapshot.json", {})
    nl = net_liq(snap)
    px = px if px is not None else prices(state)
    atr = atrs(state)
    stops = resting_stops(snap, state, store, now)
    rows, notes = [], []
    held = gap_extra = hedges = core_val = 0.0
    shorts: dict = {}
    longs: dict = {}
    from .models import pair_verticals
    in_vert = set()

    def _opt_last(p):
        k_ = _okey(p)
        return float(px.get(k_.replace(".0P", "P").replace(".0C", "C")) or px.get(k_) or p.get("market_price") or 0)
    for d in pair_verticals(snap.get("all_positions") or []):    # bought debit spreads: at risk = what it's worth now
        lg, sh, n = d["long"], d["short"], d["qty"]
        in_vert |= {id(lg), id(sh)}
        val = max(0.0, (_opt_last(lg) - _opt_last(sh))) * 100 * n
        held += val
        rows.append(dict(symbol=f"{_okey(lg)}/{float(sh.get('strike') or 0):g}", kind="debit spread", qty=n,
                         risk=round(val, 2), why="debit spread — at most its value now (both legs move together)"))
    for p in snap.get("all_positions") or []:
        q = float(p.get("qty") or 0)
        if not q or id(p) in in_vert:
            continue
        sym = str(p.get("symbol", "")).upper()
        if p.get("sec_type") == "OPT":
            k = _okey(p)
            last = px.get(k.replace(".0P", "P").replace(".0C", "C")) or px.get(k) or float(p.get("market_price") or 0)
            if q < 0:
                shorts[k] = (p, -q)
                continue
            longs[k] = (p, q)
            val = q * 100 * float(last or 0)
            if _is_hedge(p):
                hedges += val
                rows.append(dict(symbol=k, kind="hedge", qty=q, risk=round(val, 2),
                                 why="hedge puts — they pay in a sell-off"))
                continue
            held += val
            rows.append(dict(symbol=k, kind="option", qty=q, last=last, risk=round(val, 2),
                             why="bought option — can go to zero"))
            continue
        if q < 0:
            notes.append(f"short {sym} — not counted")
            continue
        last = float(px.get(sym) or p.get("market_price") or 0)
        if sym in LONG_TERM_FUNDS:
            core_val += q * last
            continue
        stop = stops.get(sym)
        if stop and stop >= last:
            stop = None                         # a stop above the price would already have sold — ignore it
        a = atr.get(sym, DEFAULT_ATR)
        if stop:
            r = (last - stop) * q
            why = f"stop {stop:.2f} ({stop / last - 1:+.1%})"
        else:
            r = last * q * NO_STOP_PCT
            why = f"NO STOP — counted at -{NO_STOP_PCT:.0%}"
        g = last * q * a                        # a gap one daily range past the stop
        held += r
        gap_extra += g
        avg = float(p.get("avg_cost") or 0)
        rows.append(dict(symbol=sym, kind="stock", qty=q, last=round(last, 2), stop=stop, risk=round(r, 2),
                         gap=round(r + g, 2), vsCost=round((avg - stop) * q, 2) if stop and avg else None,
                         unprotected=not stop, why=why))
    for k, (p, q) in shorts.items():            # sold puts: spread max loss when a long put below covers them
        if str(p.get("right") or "").upper()[:1] != "P":
            continue
        cover = [lp for lk, (lp, lq) in longs.items() if lp.get("symbol") == p.get("symbol")
                 and lp.get("expiry") == p.get("expiry") and float(lp.get("strike") or 0) < float(p.get("strike") or 0)]
        ml = (float(p["strike"]) - max(float(c["strike"]) for c in cover)) * 100 * q if cover \
            else float(p["strike"]) * 100 * q * MARKET_FALL
        held += ml
        rows.append(dict(symbol=k, kind="sold put", qty=q, risk=round(ml, 2),
                         why="spread max loss" if cover else "uncovered put — a 20% fall"))
    working = waiting = 0.0
    if store is not None:
        cut = now - timedelta(days=7)
        skipped = False
        for pr in store.list(statuses=("proposed", "approved", "submitted"), limit=500):
            it = pr["intent"]
            if it.get("account") != "live" or it.get("type") not in OPENS or it.get("purpose") == "core":
                continue
            if skip_intent is not None and not skipped and it == skip_intent:
                skipped = True
                continue
            if pr["status"] == "proposed":
                if committed_only:
                    continue
                try:
                    if datetime.fromisoformat(pr["created_at"]) < cut:
                        continue
                except (TypeError, ValueError):
                    pass
            r = intent_risk(it)
            if _is_hedge(it):
                hedges += r
                continue
            sym = str(it.get("symbol", "")).upper()
            if pr["status"] == "proposed":
                waiting += r
            else:
                working += r
            if it.get("type") == "stock_buy":
                gap_extra += float(it.get("limit") or 0) * int(it.get("qty") or 0) * atr.get(sym, DEFAULT_ATR)
            rows.append(dict(symbol=sym, kind="waiting" if pr["status"] == "proposed" else "working",
                             qty=it.get("qty"), risk=round(r, 2), id=pr.get("id"),
                             why=("waits for your tap" if pr["status"] == "proposed" else "working at IBKR")
                             + (f" · stop {float(it['stop']):.2f}" if it.get("stop") else "")))
    add = 0.0
    if extra is not None:
        add = intent_risk(extra)
        if extra.get("type") == "stock_buy":
            gap_extra += float(extra.get("limit") or 0) * int(extra.get("qty") or 0) * \
                atr.get(str(extra.get("symbol", "")).upper(), DEFAULT_ATR)
    total = held + working + waiting + add
    nlp = nl or 1.0
    out = dict(asOf=now.isoformat(timespec="minutes"), netLiq=round(nl, 2),
               total=round(total, 2), totalPct=round(total / nlp, 4) if nl else None,
               gap=round(total + gap_extra, 2), gapPct=round((total + gap_extra) / nlp, 4) if nl else None,
               held=round(held, 2), working=round(working, 2), waiting=round(waiting, 2), adding=round(add, 2),
               hedges=round(hedges, 2), coreValue=round(core_val, 2), coreFall=round(core_val * MARKET_FALL, 2),
               rows=sorted(rows, key=lambda r: -float(r.get("risk") or 0)), notes=notes)
    out["unprotected"] = [r["symbol"] for r in rows if r.get("unprotected")]
    out["headline"] = headline(out)
    return out


def headline(h: dict) -> str:
    if not h.get("netLiq"):
        return "No real account value yet"
    s = (f"If every stop hits: -${h['total']:,.0f} ({h['totalPct']:.1%} of ${h['netLiq']:,.0f}); "
         f"with gaps through the stops ~-${h['gap']:,.0f} ({h['gapPct']:.1%}).")
    if h.get("unprotected"):
        s += f" No stop: {', '.join(h['unprotected'][:5])}."
    return s


def applies(intent: dict) -> bool:
    return (intent.get("account") == "live" and intent.get("type") in OPENS and intent.get("purpose") != "core"
            and not _is_hedge(intent))


def annotate(intent: dict, state: Path, store=None, now: datetime | None = None, snap: dict | None = None,
             px: dict | None = None) -> dict:
    """At propose (real-money openings): write what everything held / working + this trade would lose if every stop
    hit into meta.heat, for the order card. Never changes the size, never refuses."""
    if not applies(intent):
        return intent
    h = compute(state, store, now, snap=snap, px=px, skip_intent=intent)
    nl = h["netLiq"]
    if not nl:
        return intent
    base = h["held"] + h["working"]
    r = intent_risk(intent)
    after = base + r
    m = dict(intent.get("meta") or {})
    m["heat"] = dict(beforeUsd=round(base, 2), beforePct=round(base / nl, 4), thisUsd=round(r, 2),
                     afterUsd=round(after, 2), afterPct=round(after / nl, 4), gapPct=h["gapPct"])
    return {**intent, "meta": m}


def publish(state: Path, store=None, remote=None, log=print) -> dict:
    h = compute(Path(state), store)
    try:                                       # how the whole book moves: delta / vega / theta (greeks.py)
        from .greeks import compute as _greeks
        h["greeks"] = _greeks(Path(state))
    except Exception as e:  # noqa: BLE001
        log(f"greeks skipped: {e}")
    try:                                       # what the book loses in fixed scenarios (stress.py)
        from .stress import compute as _stress
        h["stress"] = _stress(Path(state))
    except Exception as e:  # noqa: BLE001
        log(f"book test skipped: {e}")
    (Path(state) / "heat.json").write_text(json.dumps(h, default=str))
    if remote is not None:
        try:
            remote.publish("heat", h)
        except Exception as e:  # noqa: BLE001
            log(f"heat publish skipped: {e}")
    return h
