"""
App view: turns the server's raw state into small, app-ready JSON documents
(camelCase, already computed) that the phone reads from Supabase.

  account    net liq, cash, free cash, income positions (credit, value, % captured,
             DTE, distance to strike, exit flags), swing positions (stop, R),
             everything else held
  scorecard  the same numbers as .state/scorecard.md

Nothing here can place or change an order — it only describes.
"""
from __future__ import annotations

from datetime import date, datetime

from .exits import ExitRules
from .models import AccountState, pair_puts


def _iso_exp(e: str | None) -> str | None:
    return f"{e[:4]}-{e[4:6]}-{e[6:]}" if e and len(e) == 8 else e


def _dte(e: str, today: date) -> int:
    return (datetime.strptime(e, "%Y%m%d").date() - today).days


def _r2(x):
    return None if x is None else round(float(x), 2)


def build_account(state: AccountState, swing_qty: dict[str, int], open_orders: list[dict],
                  quote, closes, today: date, rules: ExitRules, sizing_capital: float | None,
                  free_cash: float, generated_at: str) -> dict:
    """quote(sym, expiry, strike, right) -> mid|None ; closes(sym) -> list of closes (oldest first)."""
    cache: dict = {}

    def last_close(sym):
        if sym not in cache:
            cache[sym] = list(closes(sym) or [])
        return float(cache[sym][-1]) if cache[sym] else None

    def px(p):
        if p.market_price and p.market_price > 0:
            return float(p.market_price)
        return quote(p.symbol, p.expiry, float(p.strike), p.right)

    spreads, naked = pair_puts(state)
    income, used = [], set()

    def flags(captured, dte, dist):
        f = []
        if captured is not None and captured >= rules.profit_take:
            f.append(f"≥{rules.profit_take:.0%} captured — close proposed")
        elif captured is not None and captured >= rules.profit_take - 0.1:
            f.append("near profit target")
        if dte <= rules.close_dte:
            f.append(f"≤{rules.close_dte} DTE — close proposed")
        if dist is not None and dist < 0:
            f.append("price BELOW short strike")
        elif dist is not None and dist < 0.02:
            f.append("within 2% of short strike")
        return f

    for sp in spreads:
        s, l, q = sp["short"], sp["long"], sp["qty"]
        used.update({id(s), id(l)})
        credit = s.avg_cost - l.avg_cost
        sv, lv = px(s), px(l)
        value = None if sv is None or lv is None else max(0.0, sv - lv)
        width = (s.strike or 0) - (l.strike or 0)
        under = last_close(s.symbol)
        dist = None if not under else (under - s.strike) / under
        captured = None if value is None or credit <= 0 else (credit - value) / credit
        d = _dte(s.expiry, today)
        income.append(dict(
            id=f"{s.symbol}-{s.expiry}-{s.strike:g}-{l.strike:g}", symbol=s.symbol, kind="spread",
            expiry=_iso_exp(s.expiry), dte=d, shortStrike=s.strike, longStrike=l.strike, qty=q,
            credit=_r2(credit), value=_r2(value), captured=_r2(captured),
            maxLoss=_r2((width - credit) * 100 * q), capital=_r2((width - credit) * 100 * q),
            pnl=None if value is None else _r2((credit - value) * 100 * q),
            underlying=_r2(under), distancePct=_r2(dist * 100) if dist is not None else None,
            flags=flags(captured, d, dist)))
    for n in naked:
        s, q = n["short"], n["qty"]
        used.add(id(s))
        v = px(s)
        under = last_close(s.symbol)
        dist = None if not under else (under - s.strike) / under
        captured = None if v is None or s.avg_cost <= 0 else (s.avg_cost - v) / s.avg_cost
        d = _dte(s.expiry, today)
        income.append(dict(
            id=f"{s.symbol}-{s.expiry}-{s.strike:g}", symbol=s.symbol, kind="csp",
            expiry=_iso_exp(s.expiry), dte=d, shortStrike=s.strike, longStrike=None, qty=q,
            credit=_r2(s.avg_cost), value=_r2(v), captured=_r2(captured),
            maxLoss=_r2((s.strike - s.avg_cost) * 100 * q), capital=_r2(s.strike * 100 * q),
            pnl=None if v is None else _r2((s.avg_cost - v) * 100 * q),
            underlying=_r2(under), distancePct=_r2(dist * 100) if dist is not None else None,
            flags=flags(captured, d, dist)))

    for p in state.positions:                       # covered calls
        if not (p.sec_type == "OPT" and p.right == "C" and p.qty < 0):
            continue
        used.add(id(p))
        q, v = int(-p.qty), px(p)
        under = last_close(p.symbol)
        room = None if not under else (p.strike - under) / under      # + = price still below the strike
        captured = None if v is None or p.avg_cost <= 0 else (p.avg_cost - v) / p.avg_cost
        d = _dte(p.expiry, today)
        f = [x for x in flags(captured, d, None) if "strike" not in x]
        if room is not None and room < 0:
            f.append("price ABOVE strike — shares likely called away")
        income.append(dict(
            id=f"{p.symbol}-{p.expiry}-{p.strike:g}C", symbol=p.symbol, kind="cc",
            expiry=_iso_exp(p.expiry), dte=d, shortStrike=p.strike, longStrike=None, qty=q,
            credit=_r2(p.avg_cost), value=_r2(v), captured=_r2(captured), maxLoss=None, capital=0.0,
            pnl=None if v is None else _r2((p.avg_cost - v) * 100 * q),
            underlying=_r2(under), distancePct=_r2(room * 100) if room is not None else None, flags=f))

    swing = []
    for sym, bought in sorted(swing_qty.items()):
        pos = next((p for p in state.positions if p.sec_type == "STK" and p.symbol == sym), None)
        if not pos:
            continue
        q = int(min(bought, pos.qty))
        used.add(id(pos))
        last = last_close(sym)
        last = float(pos.market_price) if pos.market_price else last
        stops = [o for o in open_orders if o.get("symbol") == sym and o.get("action") == "SELL"
                 and str(o.get("type", "")).startswith(("STP", "TRAIL"))]
        stop = stops[0].get("stop") if stops else None
        pnl = None if last is None else (last - pos.avg_cost) * q
        risk = (pos.avg_cost - stop) * q if stop else None
        swing.append(dict(
            symbol=sym, qty=q, entry=_r2(pos.avg_cost), last=_r2(last), stop=_r2(stop),
            pnl=_r2(pnl), r=_r2(pnl / risk) if pnl is not None and risk and risk > 0 else None,
            hasStop=bool(stops)))

    other = []
    for p in state.positions:
        if id(p) in used:
            continue
        price = float(p.market_price or p.avg_cost or 0)
        mult = 100 if p.sec_type == "OPT" else 1
        desc = (f"{p.symbol} {_iso_exp(p.expiry)} {p.strike:g}{p.right}" if p.sec_type == "OPT" else p.symbol)
        other.append(dict(symbol=p.symbol, secType=p.sec_type, qty=p.qty, last=_r2(price),
                          value=_r2(price * p.qty * mult), desc=desc))

    premium_open = sum((i["credit"] or 0) * 100 * i["qty"] for i in income)
    return dict(
        generatedAt=generated_at, accountId=state.account_id, isPaper=state.is_paper,
        netLiq=_r2(state.net_liq), cash=_r2(state.cash), freeCash=_r2(free_cash),
        sizingCapital=_r2(sizing_capital) if sizing_capital else None,
        premiumOpen=_r2(premium_open), capitalTied=_r2(sum(i["capital"] or 0 for i in income)),
        incomePnl=_r2(sum(i["pnl"] or 0 for i in income)), swingPnl=_r2(sum(s["pnl"] or 0 for s in swing)),
        income=income, swing=swing, other=other, openOrders=len(open_orders))


def build_scorecard(sc: dict) -> dict:
    """From .state/scorecard.json (as written by scorecard.run)."""
    s, t = sc.get("summary", {}), sc.get("summary", {}).get("total", {})
    groups = [dict(name=k, closed=g["closed"], wins=g["wins"], pnl=_r2(g["pnl"]), spy=_r2(g["spy"]),
                   edge=_r2(g["pnl"] - g["spy"]), open=g["open"], openPnl=_r2(g["open_pnl"]))
              for k, g in s.get("groups", {}).items()]
    trades = []
    for g in sorted(sc.get("trades", []), key=lambda x: x.get("entry_date", ""), reverse=True)[:60]:
        if g.get("status") not in ("open", "closed"):
            continue
        it, ex = g["intent"], g["exit"]
        if g["type"] == "csp_open":
            desc = f"{g['symbol']} {it['expiry']} {float(it['strike']):g}P @ {g['entry']:.2f}"
        elif g["type"] == "put_spread_open":
            desc = f"{g['symbol']} {it['expiry']} {float(it['short_strike']):g}/{float(it['long_strike']):g}P @ {g['entry']:.2f}"
        else:
            desc = f"{g['qty']} {g['symbol']} @ {g['entry']:.2f}"
        trades.append(dict(id=g["id"], opened=g["entry_date"], label=g["label"], desc=desc,
                           exit=f"{ex['how']} @ {ex['px']:.2f}", days=g["days"], pnl=_r2(g["pnl"]),
                           r=g.get("R"), edge=_r2(g.get("edge")), status=g["status"]))
    return dict(asOf=sc.get("as_of"), enough=bool(s.get("enough")), closed=t.get("closed", 0),
                open=t.get("open", 0), wins=t.get("wins", 0), pnl=_r2(t.get("pnl", 0)), spy=_r2(t.get("spy", 0)),
                edge=_r2(t.get("pnl", 0) - t.get("spy", 0)), openPnl=_r2(t.get("open_pnl", 0)),
                weekN=t.get("week_n", 0), weekPnl=_r2(t.get("week_pnl", 0)), weekSpy=_r2(t.get("week_spy", 0)),
                groups=groups, trades=trades)
