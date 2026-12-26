"""Stop audit for every real position: the stop depends on the position's size and on how the stock / option moves.

For each position in every real account: today's price (Yahoo, incl. extended hours), the average daily range, the
stop resting at IBKR (open orders), then `stops.position_stop`: a cap in per cent by volatility, the account's
risk budget (stops.POSITION_RISK) for the position's size, one daily range of noise room, a trail once in profit,
never loosened. Result per position: ok / tighten (-> a stock_stop proposal: STP LMT GTC, regular hours) / trim
(stop at the noise floor + "trim to N shares" in the note) / sell (past the max loss -> a stock_sell proposal).
Options: reported only (their exits rest at IBKR via optprotect). Everything waits for the owner's approval.
Left alone: the long-term funds (no stop) and shares of a swing-desk plan (the plan runs their exits).

Watcher: weekdays 09:50 + 15:35 New York (marker .state/stopaudit/done-<date>-<slot>); CLI `stopaudit
[--dry]`. One grouped push when something needs the owner. -> .state/stopaudit/last.json.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .config import LONG_TERM_FUNDS
from .stops import MAX_PCT
from .store import ET

SOURCE = "stopaudit"
SELL_SLIP = 0.005      # the limit of a sale sits this far under the last price


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def _bars(symbols: list[str]) -> dict:
    from .dailybars import history as fetch
    try:
        return fetch(symbols) if symbols else {}
    except Exception:  # noqa: BLE001
        return {}


def _resting(bridge, acct: str) -> dict:
    """{SYMBOL: highest resting SELL stop trigger} at IBKR for this account."""
    try:
        oo = bridge._with_broker(True, lambda b: b.open_orders(), live=True, account=acct)
    except Exception:  # noqa: BLE001
        return None                # UNKNOWN, not "no stops": the caller proposes nothing for this account
    out: dict = {}
    buys = {o.get("order_id") for o in oo if o.get("action") == "BUY" and o.get("order_id")}
    for o in oo:
        if o.get("action") == "SELL" and o.get("type") in ("STP", "STP LMT", "TRAIL") and o.get("stop") \
                and o.get("sec_type", "STK") == "STK" and not (o.get("parent") and o.get("parent") in buys):
            s = str(o["symbol"]).upper()           # (a waiting bid's attached stop protects nothing yet)
            out[s] = max(out.get(s, 0.0), float(o["stop"]))
    return out


def tighten_working(bridge, log=print, now: datetime | None = None) -> list[str]:
    """Working real-money buys at IBKR whose attached stop sits more than stops.MAX_PCT under the limit
    -> move the child stop up to the cap. Only the client that placed
    the order can modify it, so this runs in the watcher (stopaudit slots)."""
    done = []
    for p in bridge.store.list(statuses=("submitted",), limit=500):
        it = p["intent"]
        if it.get("account") != "live" or it.get("type") != "stock_buy" or not it.get("stop") or not it.get("limit"):
            continue
        cap = round(float(it["limit"]) * (1 - MAX_PCT), 2)
        if float(it["stop"]) >= cap - 0.01:
            continue
        from .autojudge import judge_adjust
        ok_, w_ = judge_adjust(bridge.cfg, bridge.store, p["id"], it["symbol"], it.get("qty"), cap, it["stop"],
                               f"cap the working buy's stop at {MAX_PCT:.0%} under its limit", log)
        if not ok_:
            log(f"stop cap {it['symbol']}: Claude said no — {w_}")
            continue
        try:
            n = bridge._with_broker(False, lambda b: b.adjust_stop(p["id"], price=cap), live=True,
                                    account=it.get("ibkr_account"))
        except Exception as e:  # noqa: BLE001
            log(f"stop cap {it['symbol']} {p['id']}: {e!r}")
            continue
        if not n:
            continue
        old = float(it["stop"])
        m = dict(it.get("meta") or {})
        st = dict(m.get("stop") or {})
        st.update(stop=cap, disaster=cap, riskPct=MAX_PCT,
                  basis=(st.get("basis") or "") + f"; tightened from {old:.2f} to the {MAX_PCT:.0%} cap")
        m["stop"] = st
        bridge.store.set_intent(p["id"], {**it, "stop": cap, "meta": m}, now=now)
        done.append(f"{it['symbol']} {it['qty']} @ {float(it['limit']):.2f}: stop {old:.2f} -> {cap:.2f}")
        log(f"stop cap: {done[-1]}")
    return done


def run(bridge, remote=None, now: datetime | None = None, log=print, dry: bool = False,
        quote=None, bars_fn=None) -> dict:
    from . import stops
    from .accounts import LEVERAGED
    from .store import now_utc
    now = now or now_utc()
    state = Path(bridge.cfg.state_path)
    if not dry:
        try:
            tighten_working(bridge, log=log, now=now)
        except Exception as e:  # noqa: BLE001
            log(f"stop cap skipped: {e!r}")
    from .sysctl import module_on as _mod_on
    if not dry and not _mod_on(state, "stop_check"):   # switched off on the Controls screen
        return dict(rows=[], proposed=[], off=True)
    snap = _load(state / "ibkr_live_snapshot.json", {})
    pos = snap.get("all_positions") or (snap.get("account") or {}).get("positions") or []
    nl = float((snap.get("account") or {}).get("net_liq") or 0) or 1.0
    et = now.astimezone(ET)
    today = et.strftime("%Y%m%d")
    done_today = (et.hour, et.minute) >= (16, 15)          # options expiring today are gone after the close
    from .swingdesk import own_symbols
    no_stop = set(LONG_TERM_FUNDS) | own_symbols(bridge.store)
    pos = [p for p in pos if float(p.get("qty") or 0) > 0
           and not (p.get("sec_type", "STK") == "STK" and str(p.get("symbol", "")).upper() in no_stop)
           and not (p.get("sec_type") == "OPT" and (str(p.get("expiry") or "99999999") < today
                                                    or (done_today and str(p.get("expiry")) == today)))]
    stk = sorted({str(p["symbol"]).upper() for p in pos if p.get("sec_type", "STK") == "STK"})
    if quote is None:
        from .ai import quotes as quote
    q = quote(stk) if stk else {}
    bars = (bars_fn or _bars)(stk)
    rows, made, notes = [], [], []
    by_acct: dict = {}
    for p in pos:
        by_acct.setdefault(str(p.get("account") or bridge.cfg.live.account), []).append(p)
    waiting = [x for x in bridge.store.list(statuses=("proposed",), limit=500)
               if x["intent"].get("account") == "live" and x["intent"].get("type") in ("stock_stop", "stock_sell")]
    for acct, ps in by_acct.items():
        resting = _resting(bridge, acct) if not dry else {}
        if resting is None:                      # IBKR's orders unreadable: unknown stops -> propose nothing here
            notes.append(f"{acct}: IBKR's resting stops could not be read — no stop proposals for this account")
            log(f"stop check {acct}: IBKR's open orders could not be read — skipped (a stop is never proposed blind)")
            continue
        for p in ps:
            sym = str(p["symbol"]).upper()
            qty, avg = float(p["qty"]), float(p.get("avg_cost") or 0)
            if p.get("sec_type") == "OPT":
                last = float(p.get("market_price") or 0)
                r = stops.position_stop(sym, avg, last or avg, qty, nl, None, kind="option")
                rows.append(dict(symbol=f"{sym} {p.get('expiry')} {p.get('strike')}{p.get('right')}", kind="option",
                                 account=acct, **r))
                continue
            last = (q.get(sym) or {}).get("last") or float(p.get("market_price") or 0)
            b = bars.get(sym)
            atr = stops.atr(b["h"], b["l"], b["c"]) if b else None
            kind = "leveraged" if sym in LEVERAGED else "stock"
            cur = resting.get(sym)
            r = stops.position_stop(sym, avg, last, qty, nl, atr, kind=kind, current=cur)
            row = dict(symbol=sym, kind=kind, account=acct, qty=qty, avg=round(avg, 2), last=round(last, 2),
                       current=cur, **r)
            rows.append(row)
            if r["action"] in ("ok", "none") or dry:
                continue
            if r["action"] != "sell" and cur is not None and float(r["stop"]) <= float(cur):
                notes.append(f"{sym}: not lowering the stop {cur:.2f} to {r['stop']:.2f}")
                continue                                       # hard guard: a stop only ever moves up
            if int(qty) < 1:  # less than one share would make a 'stop for 0 shares' order, which IBKR refuses
                notes.append(f"{sym}: {qty:g} share — IBKR's order API takes whole shares only; set its stop in "
                             f"the IBKR app")       # and it must not replace a waiting stop below
                continue
            # one waiting proposal per symbol: replace an older stop proposal for it
            for x in waiting:
                if str(x["intent"].get("symbol", "")).upper() == sym and x["intent"].get("type") == "stock_stop":
                    bridge.reject(x["id"], "replaced by the stop check (size + volatility)", now=now)
            if r["action"] == "sell":
                it = dict(type="stock_sell", symbol=sym, qty=int(qty), limit=round(last * (1 - SELL_SLIP), 2),
                          cancel_stops=True, account="live", purpose="sleeve", source=SOURCE, ibkr_account=acct,
                          rationale=f"STOP CHECK {sym}: {r['why']}. Sell the position (limit {last * (1 - SELL_SLIP):.2f}).",
                          meta={"strategy": "protect", "rule": "stop_check"})
            else:
                trim = f" Also consider trimming to {r['trimTo']} shares." if r.get("trimTo") else ""
                it = dict(type="stock_stop", symbol=sym, qty=int(qty), stop=r["stop"], limit=r["stop"],
                          account="live", purpose="sleeve", source=SOURCE, ibkr_account=acct,
                          rationale=(f"STOP CHECK {sym}: move the stop {('from ' + format(cur, '.2f') + ' ') if cur else ''}"
                                     f"to {r['stop']:.2f} (-{r['lossPct']:.1%} from your {avg:.2f} cost, "
                                     f"${r['lossUsd']:,.0f} at risk). Why: {r['why']}.{trim} Stop-limit, regular "
                                     f"hours."),
                          meta={"strategy": "protect", "rule": "stop_check",
                                "stop": {"stop": r["stop"], "atr": round(atr, 4) if atr else None,
                                         "riskPct": r["lossPct"], "basis": r["why"], "rule": "stop"}})
            try:
                pr = bridge.propose(it, now=now)
                made.append(dict(id=pr["id"], symbol=sym, action=r["action"], status=pr["status"],
                                 stop=r.get("stop"), message=pr.get("message")))
            except Exception as e:  # noqa: BLE001
                notes.append(f"{sym}: {e}")
    out = dict(at=now.isoformat(timespec="minutes"), netLiq=nl, rows=rows, made=made, notes=notes)
    d = state / "stopaudit"
    d.mkdir(parents=True, exist_ok=True)
    if not dry:
        (d / "last.json").write_text(json.dumps(out, indent=1, default=str))
    need = [m for m in made if m["status"] == "proposed"]
    opt_flags = [r for r in rows if r["kind"] == "option" and r["action"] in ("sell", "tighten")]
    if remote is not None and not dry and (need or opt_flags):
        lines = []
        for m in need:
            what = "sell — past the max loss" if m["action"] == "sell" else "stop to %.2f" % m["stop"]
            lines.append(f"{m['symbol']}: {what}" + (" (trim)" if m["action"] == "trim" else ""))
        lines += [f"{r['symbol']}: {r['why']}" for r in opt_flags]
        try:
            # options past their line have no order: that check is the only notice the owner gets, so it rings (quiet.py)
            head = f"Stop check: {len(need)} to review" + (f", {len(opt_flags)} option(s) past the line — yours to decide"
                                                            if opt_flags else "")
            remote.alert(head, "\n".join(lines), "STOPS", "high", "exits", book="real")
        except Exception as e:  # noqa: BLE001
            log(f"stop check push: {e}")
    log(f"stop check: {len(rows)} positions, {len(need)} proposals")
    return out
