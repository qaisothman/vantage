"""Exit rules for options: turns them into CLOSE proposals for positions already open.
It sends nothing itself. Closes go through the same propose -> approve path. Shares are sold by the swing desk's plan or
by their stop at IBKR.

Sold options (cash-secured puts, covered calls, put credit spreads):
  TAKE PROFIT  value has fallen to <= (1 - profit_take) of the credit (default: 50% captured)
  TIME         <= close_dte days to expiry (default 21): gamma risk grows fast after that
  LOSS         loss >= loss_mult x credit (default 2x), i.e. value >= 3x credit; a covered call has none
Bought options and debit spreads: +100%, -50%, or close to expiry.

Prices: IBKR's market price when it has one, otherwise a Yahoo mid (injected, so tests use fakes). Limits are mids:
re-check the live quote before approving.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable, Optional

from .models import AccountState, Position, debit_spreads, pair_puts

CLOSE_TYPES = ("option_close", "put_spread_close", "stock_sell", "option_roll", "debit_spread_close")

# Bought DEBIT spreads: closed as ONE combo, never a leg alone (a naked short leg would be uncapped). Take at
# +100% of the debit or 75% of the width captured, stop at -50% of the debit, and out with <= 10 days left (the
# short leg's pin / assignment risk).
DEBIT_TAKE, DEBIT_WIDTH_TAKE, DEBIT_STOP, DEBIT_LAST_DTE = 1.0, 0.75, -0.5, 10


def debit_reason(paid: float, value: float, width: float, dte: int) -> Optional[str]:
    if paid <= 0:
        return None
    chg = value / paid - 1
    if chg >= DEBIT_TAKE or (width and value >= DEBIT_WIDTH_TAKE * width):
        return f"take profit — up {chg:.0%} ({value:.2f} of the {width:g} width)"
    if chg <= DEBIT_STOP:
        return f"stop — down {chg:.0%} of the debit"
    if dte <= DEBIT_LAST_DTE:
        return f"{dte} DTE — close before the short leg's pin / assignment risk ({chg:+.0%})"
    return None


@dataclass
class ExitRules:
    profit_take: float = 0.50
    close_dte: int = 21
    loss_mult: float = 2.0


def _dte(expiry: str, today: date) -> int:
    return (datetime.strptime(str(expiry), "%Y%m%d").date() - today).days


def close_key(intent: dict) -> tuple:
    """Identity of the position a close targets, to avoid duplicate proposals."""
    t = intent["type"]
    if t == "debit_spread_close":
        return (t, intent["symbol"].upper(), str(intent["expiry"]), float(intent["long_strike"]),
                float(intent["short_strike"]), str(intent["right"]).upper()[:1])
    if t == "put_spread_close":
        return (t, intent["symbol"].upper(), str(intent["expiry"]), float(intent["short_strike"]),
                float(intent["long_strike"]))
    if t in ("option_close", "option_roll"):       # a roll closes the old contract
        return ("option_close", intent["symbol"].upper(), str(intent["expiry"]), float(intent["strike"]),
                str(intent["right"]).upper()[:1])
    return (t, intent["symbol"].upper())


def _px(p: Position, quote: Callable) -> Optional[float]:
    if p.market_price and p.market_price > 0:
        return float(p.market_price)
    return quote(p.symbol, p.expiry, float(p.strike), p.right)


def _credit_reason(credit: float, value: float, dte: int, r: ExitRules) -> Optional[str]:
    if credit <= 0:
        return None
    captured = (credit - value) / credit
    if captured >= r.profit_take:
        return f"take profit — {captured:.0%} of the credit captured"
    if value - credit >= r.loss_mult * credit:
        return f"loss stop — down {(value - credit) / credit:.1f}x the credit"
    if dte <= r.close_dte:
        return f"{dte} DTE — close before gamma risk ramps up (P&L {captured:+.0%} of credit)"
    return None


def plan_exits(state: AccountState, open_orders: list[dict], existing: list[dict], quote: Callable, today: date,
               rules: ExitRules = ExitRules(), kept: set | None = None) -> tuple[list[dict], list[str]]:
    """
    open_orders working orders (an exit that already rests at IBKR)
    existing    intents already proposed/approved/submitted (no duplicate closes)
    quote(sym, expiry, strike, right) -> mid or None
    kept        {(SYM, expiry, strike, right)} bought options that stay with the shares an assignment of the same
                spread left (assignrisk.kept): never sold alone while those shares are held
    Returns (close intents, notes for the human).
    """
    intents, notes = [], []
    taken = {close_key(i) for i in existing if i.get("type") in CLOSE_TYPES}
    spreads, naked = pair_puts(state)
    debits = debit_spreads(state)
    in_vertical = {id(d["long"]) for d in debits} | {id(d["short"]) for d in debits}

    def add(intent):
        k = close_key(intent)
        if k in taken:
            notes.append(f"{intent['symbol']}: close already pending — not duplicated")
            return
        taken.add(k)
        intents.append(intent)

    for d in debits:                                  # bought verticals: one combo close, never a leg alone
        lg, sh, q, r = d["long"], d["short"], d["qty"], d["right"]
        dte = _dte(lg.expiry, today)
        lv, sv = _px(lg, quote), _px(sh, quote)
        width = abs(float(sh.strike) - float(lg.strike))
        label = f"{lg.symbol} {lg.expiry} {lg.strike:g}/{sh.strike:g}{r} debit spread x{q}"
        if lv is None or sv is None:
            notes.append(f"{label}: no quote — can't evaluate"); continue
        paid = float(lg.avg_cost) - float(sh.avg_cost)
        value = max(0.0, min(width, lv - sv))
        why = debit_reason(paid, value, width, dte)
        if why:
            add(dict(type="debit_spread_close", symbol=lg.symbol, qty=q, expiry=lg.expiry, right=r,
                     long_strike=lg.strike, short_strike=sh.strike, limit=max(0.01, round(value, 2)),
                     rationale=f"{label}: {why}. Paid {paid:.2f}, now {value:.2f}.",
                     meta=dict(rule="spread_" + why.split(" ")[0], paid=round(paid, 2), value=round(value, 2), dte=dte)))
        else:
            notes.append(f"{label}: hold — {value / paid - 1 if paid > 0 else 0:+.0%}, {dte} DTE")

    for sp in spreads:
        s, l, q = sp["short"], sp["long"], sp["qty"]
        dte = _dte(s.expiry, today)
        sv, lv = _px(s, quote), _px(l, quote)
        label = f"{s.symbol} {s.expiry} {s.strike:g}/{l.strike:g}P x{q}"
        if sv is None or lv is None:
            notes.append(f"{label}: no quote — can't evaluate"); continue
        credit, value = s.avg_cost - l.avg_cost, max(0.0, sv - lv)
        why = _credit_reason(credit, value, dte, rules)
        if why:
            add(dict(type="put_spread_close", symbol=s.symbol, qty=q, expiry=s.expiry,
                     short_strike=s.strike, long_strike=l.strike, limit=max(0.01, round(value, 2)),
                     rationale=f"{label}: {why}. Opened for {credit:.2f}, now {value:.2f}.",
                     meta=dict(rule=why.split(" ")[0], credit=round(credit, 2), value=round(value, 2), dte=dte)))
        else:
            notes.append(f"{label}: hold — {(credit - value) / credit:+.0%} of credit, {dte} DTE")

    for n in naked:
        s, q = n["short"], n["qty"]
        dte = _dte(s.expiry, today)
        v = _px(s, quote)
        label = f"{s.symbol} {s.expiry} {s.strike:g}P x{q}"
        if v is None:
            notes.append(f"{label}: no quote — can't evaluate"); continue
        why = _credit_reason(s.avg_cost, v, dte, rules)
        if why:
            add(dict(type="option_close", symbol=s.symbol, qty=q, expiry=s.expiry, strike=s.strike, right="P",
                     limit=max(0.01, round(v, 2)),
                     rationale=f"{label}: {why}. Sold for {s.avg_cost:.2f}, now {v:.2f}.",
                     meta=dict(rule=why.split(" ")[0], credit=round(s.avg_cost, 2), value=round(v, 2), dte=dte)))
        else:
            notes.append(f"{label}: hold — {(s.avg_cost - v) / s.avg_cost:+.0%} of credit, {dte} DTE")

    for p in state.positions:   # calls sold on shares held
        if not (p.sec_type == "OPT" and p.right == "C" and p.qty < 0) or id(p) in in_vertical:
            continue
        q, dte = int(-p.qty), _dte(p.expiry, today)
        covered = state.stock_qty(p.symbol) >= 100 * q
        label = f"{p.symbol} {p.expiry} {p.strike:g}C x{q} ({'covered call' if covered else 'no shares behind it'})"
        v = _px(p, quote)
        if v is None:
            notes.append(f"{label}: no quote — can't evaluate"); continue
        captured = (p.avg_cost - v) / p.avg_cost if p.avg_cost > 0 else 0
        if not covered:                              # naked: same rules as a short put, incl. the loss stop
            why = _credit_reason(p.avg_cost, v, dte, rules)
        else:
            why = (f"take profit — {captured:.0%} of the credit captured" if captured >= rules.profit_take else
                   f"{dte} DTE — close or let it be assigned (P&L {captured:+.0%} of credit)" if dte <= rules.close_dte
                   else None)
        if why:
            add(dict(type="option_close", symbol=p.symbol, qty=q, expiry=p.expiry, strike=p.strike, right="C",
                     limit=max(0.01, round(v, 2)),
                     rationale=f"{label}: {why}. Sold for {p.avg_cost:.2f}, now {v:.2f}.",
                     meta=dict(rule=why.split(" ")[0], credit=round(p.avg_cost, 2), value=round(v, 2), dte=dte)))
        else:
            notes.append(f"{label}: hold — {captured:+.0%} of credit, {dte} DTE")
    for p in state.positions:   # bought calls / puts: +100% take, -50% stop, 21 days left
        if not (p.sec_type == "OPT" and p.qty > 0):
            continue
        if any(s["long"] is p for s in spreads) or id(p) in in_vertical:
            continue                                  # a leg of a put spread / debit spread is handled above
        if kept and (str(p.symbol).upper(), str(p.expiry), float(p.strike or 0), str(p.right or "")[:1].upper()) in kept:
            notes.append(f"{p.symbol} {p.expiry} {p.strike:g}{p.right}: kept with the shares its sold leg's "
                         f"assignment left — not sold alone (assignrisk.py)")
            continue
        q, dte = int(p.qty), _dte(p.expiry, today)
        label = f"{p.symbol} {p.expiry} {p.strike:g}{p.right} x{q} (bought)"
        v = _px(p, quote)
        if v is None or p.avg_cost <= 0:
            notes.append(f"{label}: no quote — can't evaluate"); continue
        chg = v / p.avg_cost - 1
        resting = [o for o in open_orders if o.get("sec_type") == "OPT" and o.get("action") == "SELL"
                   and o.get("symbol") == p.symbol and str(o.get("expiry")) == str(p.expiry)
                   and abs(float(o.get("strike") or 0) - float(p.strike)) < 1e-6
                   and str(o.get("right", "")).upper()[:1] == str(p.right).upper()[:1]]
        if resting and dte > rules.close_dte:
            notes.append(f"{label}: {chg:+.0%}, {dte} DTE — {len(resting)} exit order(s) resting at IBKR")
            continue
        why = (f"take profit — up {chg:.0%}" if chg >= 1.0 else
               f"stop — down {chg:.0%} of the premium" if chg <= -0.5 else
               f"{dte} DTE — sell before time decay speeds up ({chg:+.0%})" if dte <= rules.close_dte else None)
        if why:
            add(dict(type="option_close", symbol=p.symbol, qty=q, expiry=p.expiry, strike=p.strike, right=p.right,
                     limit=max(0.01, round(v, 2)), rationale=f"{label}: {why}. Paid {p.avg_cost:.2f}, now {v:.2f}.",
                     meta=dict(rule=why.split(" ")[0], paid=round(p.avg_cost, 2), value=round(v, 2), dte=dte)))
        else:
            notes.append(f"{label}: hold — {chg:+.0%}, {dte} DTE")
    return intents, notes


# ------------------------------------------------------------- live data
def yahoo_quote():
    """quote(sym, 'YYYYMMDD', strike, right) -> Yahoo mid, cached per chain."""
    import yfinance as yf
    cache: dict = {}

    def q(sym, expiry, strike, right):
        key = (sym, expiry)
        if key not in cache:
            try:
                e = f"{expiry[:4]}-{expiry[4:6]}-{expiry[6:]}"
                ch = yf.Ticker(sym).option_chain(e)
                cache[key] = ch
            except Exception:
                cache[key] = None
        ch = cache[key]
        if ch is None:
            return None
        df = ch.puts if right == "P" else ch.calls
        row = df[(df["strike"] - strike).abs() < 1e-6]
        if row.empty:
            return None
        b, a = float(row["bid"].iloc[0]), float(row["ask"].iloc[0])
        if a <= 0:
            return float(row["lastPrice"].iloc[0]) or None
        return (b + a) / 2
    return q
