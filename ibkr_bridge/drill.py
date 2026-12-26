"""Fire drill: prove the emergency paths work before they're needed, without placing anything. For every real
position it builds the exact orders each emergency would send, checks that the standing rules would place them
without a tap, and asks IBKR "would you accept this?" with WHAT-IF orders (nothing is placed):

  crash       stock_sell, regular hours            (crash.py, CRASH level)
  shock       leveraged ETFs / bought calls        (crash.py, SHOCK level)
  extended    stock_sell pre/after market          (crash / overnight trims)
  overnight   stock_sell on the OVERNIGHT venue    (crash at night, night stops)
  earnings    stock_sell before a report           (gapguard.earnings)
Long-term funds are left out: no emergency sells them.

-> .state/drill/last.json + one push with the result. CLI `drill`.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .store import ET

DRILL_CLIENT = 36


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def build(positions: list[dict], cfg) -> list[dict]:
    """[(path, intent)] — the orders each emergency would send for these real positions."""
    from .accounts import LEVERAGED
    out = []
    for p in positions:
        sym = str(p.get("symbol", "")).upper()
        if float(p.get("qty") or 0) <= 0 or sym in cfg.live.long_term_funds:
            continue
        px = float(p.get("market_price") or p.get("avg_cost") or 0)
        if not px:
            continue
        base = dict(account="live", purpose="sleeve", ibkr_account=p.get("account"), symbol=sym)
        if str(p.get("sec_type")) == "OPT":
            if str(p.get("right", "")).upper()[:1] == "C":
                out.append(("shock", dict(base, type="option_close", qty=int(p["qty"]), expiry=p["expiry"],
                                          strike=float(p["strike"]), right="C", limit=round(max(0.01, px * 0.9), 2),
                                          meta={"rule": "crash", "level": "shock"})))
            continue
        q = int(p["qty"])
        sell = dict(base, type="stock_sell", qty=q, cancel_stops=True)
        out.append(("crash", dict(sell, limit=round(px * 0.99, 2), meta={"rule": "crash", "level": "crash"})))
        if sym in LEVERAGED:
            out.append(("shock", dict(sell, limit=round(px * 0.99, 2), meta={"rule": "crash", "level": "shock"})))
        out.append(("extended", dict(sell, limit=round(px * 0.985, 2), outside_rth=True, meta={"rule": "crash"})))
        out.append(("overnight", dict(sell, limit=round(px * 0.97, 2), outside_rth=True, overnight=True,
                                      meta={"rule": "night_stop"})))
        out.append(("earnings", dict(sell, limit=round(px * 0.995, 2), outside_rth=True,
                                     meta={"rule": "earnings_exit"})))
    return out


def approval(cfg, store, intent: dict) -> str | None:
    from . import standing
    return standing.rule_for(cfg, store, {"id": "drill", "status": "proposed", "intent": intent})


def what_if(cfg, items: list[tuple]) -> dict[int, str]:
    """IBKR what-if per order -> 'accepted' or the error. Nothing is placed."""
    from ib_async import IB, Stock, Option, LimitOrder
    ib = IB()
    errs: list = []
    ib.connect(cfg.live.host, int(cfg.live.port), clientId=DRILL_CLIENT, timeout=15)
    ib.errorEvent += lambda reqId, code, msg, *a: errs.append(f"{code} {msg[:120]}") if code not in (
        2104, 2106, 2107, 2108, 2158, 2119, 10167, 10168, 10349, 399, 2109) else None
    out = {}
    try:
        for i, (_path, it) in enumerate(items):
            n0 = len(errs)
            try:
                if it["type"] == "option_close":
                    c = Option(it["symbol"], str(it["expiry"]), float(it["strike"]), "C", "SMART", currency="USD")
                    q = ib.qualifyContracts(c)
                    o = LimitOrder("SELL", it["qty"], it["limit"], account=it.get("ibkr_account"), whatIf=True, tif="DAY")
                else:
                    base = ib.qualifyContracts(Stock(it["symbol"], "SMART", "USD"))[0]
                    c = Stock(it["symbol"], "OVERNIGHT", "USD", primaryExchange=base.primaryExchange) \
                        if it.get("overnight") else base
                    q = ib.qualifyContracts(c) if it.get("overnight") else [base]
                    o = LimitOrder("SELL", it["qty"], it["limit"], account=it.get("ibkr_account"), whatIf=True, tif="DAY",
                                   outsideRth=bool(it.get("outside_rth")))
                if not q:
                    out[i] = "contract not found"
                    continue
                st = ib.whatIfOrder(q[0], o)
                ib.sleep(0.3)
                e = errs[n0] if len(errs) > n0 else None
                ok = st is not None and (str(getattr(st, "initMarginChange", "") or "") not in ("", "1.7976931348623157E308")
                                         or str(getattr(st, "status", "") or "") not in ("",))
                out[i] = "accepted" if ok and not e else (e or "no answer")
            except Exception as ex:  # noqa: BLE001
                out[i] = f"error: {ex!r}"[:160]
    finally:
        ib.disconnect()
    return out


def run(bridge, remote=None, log=print, ask_ibkr: bool = True) -> dict:
    cfg = bridge.cfg
    state = Path(cfg.state_path)
    snap = _load(state / "ibkr_live_snapshot.json", {})
    pos = snap.get("all_positions") or (snap.get("account") or {}).get("positions") or []
    items = build(pos, cfg)
    ib = what_if(cfg, items) if ask_ibkr and items else {}
    rows = []
    for i, (path, it) in enumerate(items):
        rule = approval(cfg, bridge.store, it)
        rows.append(dict(path=path, symbol=it["symbol"], type=it["type"], overnight=bool(it.get("overnight")),
                         extended=bool(it.get("outside_rth")), autopilot=rule or "needs your tap",
                         ibkr=ib.get(i, "not asked")))
    bad = [r for r in rows if r["autopilot"] == "needs your tap" or (ask_ibkr and r["ibkr"] != "accepted")]
    prev_bad = bool(_load(state / "drill" / "last.json", {}).get("problems"))
    doc = dict(at=datetime.now(ET).isoformat(timespec="minutes"), rows=rows, ok=len(rows) - len(bad), problems=bad)
    (state / "drill").mkdir(parents=True, exist_ok=True)
    (state / "drill" / "last.json").write_text(json.dumps(doc, indent=1))
    head = (f"Fire drill: {len(rows) - len(bad)}/{len(rows)} emergency orders pass" +
            (" — all would go out without a tap and IBKR accepts them" if not bad else f" — {len(bad)} problem(s)"))
    if not bad and prev_bad:
        head = "All clear — " + head          # a failed drill always gets a matching all-clear push
    if remote is not None:
        try:
            remote.alert(head, "\n".join(f"{r['path']} {r['symbol']}: {r['autopilot']} · IBKR {r['ibkr']}"
                                        for r in (bad or rows))[:1500], "DRILL", "normal", "system", book="real",
                         route=False, push=bool(bad) or prev_bad)
        except Exception:  # noqa: BLE001
            pass
    log(head)
    for r in rows:
        log(f"  {r['path']:9} {r['symbol']:6} {r['type']:12} autopilot: {r['autopilot']:15} IBKR: {r['ibkr']}")
    return doc
