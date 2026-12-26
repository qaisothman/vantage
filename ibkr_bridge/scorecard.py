"""
Scorecard: grades every trade the bridge opened, and asks the only question
that matters — did it beat simply holding SPY with the same money?

For each opened trade (filled csp_open / put_spread_open / stock_buy):
  exit   = its filled close proposal, or its protective stop triggering,
           or option expiry (valued at intrinsic on the expiry close),
           or still open (marked to market, shown separately)
  P&L    = options: (credit - cost to close) x 100 x qty
           stocks:  (exit - entry) x qty
  capital = cash the trade tied up: put strike x 100, spread max loss, stock cost
  SPY    = that same capital held in SPY from entry to exit
  edge   = P&L - SPY

Fill prices come from IBKR fills; when IBKR didn't report one, the limit price
is used and the trade is marked 'assumed'. Commissions are not included.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Callable

from .exits import close_key
from .store import ET, Store

OPEN_TYPES = ("csp_open", "put_spread_open", "stock_buy", "cc_open", "option_buy", "debit_spread_open")
STRATEGY_LABEL = {"swingdesk": "Swing desk plans", "ask": "Orders you asked Claude for",
                  "claude": "Claude's own picks (rounds, alerts, desk)", "reentry": "Buy-backs after a crash sale",
                  "hedge": "Hedges (SPY puts on shock days)", "protect": "Protection (stops, exits)",
                  "csp": "Cash-secured puts", "covered_call": "Covered calls", "put_spread": "Put spreads",
                  "option": "Bought options", "stock": "Stock buys"}
BY_TYPE = {"csp_open": "csp", "cc_open": "covered_call", "put_spread_open": "put_spread", "option_buy": "option",
           "debit_spread_open": "option", "stock_buy": "stock"}
MIN_SAMPLE = 30


def label_of(strat: str | None) -> str:
    """Label of a strategy; one without a label gets a readable form of its name, so the scorecard never crashes."""
    return STRATEGY_LABEL.get(strat or "", str(strat or "other").replace("_", " ").capitalize())


def strategy_of(intent: dict) -> str | None:
    """Which strategy an opening trade belongs to (the unit results are judged by): the name on the order, else the
    order's type."""
    name = (intent.get("meta") or {}).get("strategy")
    return name if name in STRATEGY_LABEL else BY_TYPE.get(intent.get("type"))


def in_book(intent: dict, account: str) -> bool:
    return (intent.get("account") == "live") == (account == "live")


def _d(ts: str) -> date:
    return datetime.fromisoformat(ts).astimezone(ET).date()


def _exp(e: str) -> date:
    return datetime.strptime(str(e), "%Y%m%d").date()


def _open_key(it: dict) -> tuple:
    t, s = it["type"], it["symbol"].upper()
    if t == "csp_open":
        return ("option_close", s, str(it["expiry"]), float(it["strike"]), "P")
    if t == "cc_open":
        return ("option_close", s, str(it["expiry"]), float(it["strike"]), "C")
    if t == "option_buy":
        return ("option_close", s, str(it["expiry"]), float(it["strike"]), str(it["right"]).upper()[:1])
    if t == "put_spread_open":
        return ("put_spread_close", s, str(it["expiry"]), float(it["short_strike"]), float(it["long_strike"]))
    if t == "debit_spread_open":
        return ("debit_spread_close", s, str(it["expiry"]), float(it["long_strike"]), float(it["short_strike"]),
                str(it["right"]).upper()[:1])
    return ("stock_sell", s)


def _fill(store: Store, p: dict) -> tuple[float, str, bool]:
    """(price, timestamp, assumed?) — IBKR's fill price, or the limit if none was reported."""
    if "_px" in p:                                  # one leg of a roll (see _expand_rolls)
        return p["_px"], p["_ts"], p["_assumed"]
    ev = store.events_for(p["id"], "fill")
    price = (ev[-1]["detail"] or {}).get("price") if ev and isinstance(ev[-1]["detail"], dict) else None
    ts = ev[-1]["ts"] if ev else (p["submitted_at"] or p["updated_at"])
    if not price:
        return float(p["intent"]["limit"]), ts, True
    return abs(float(price)), ts, False            # IBKR reports combo credits as negative


def _expand_rolls(store: Store, filled: list[dict]) -> list[dict]:
    """A roll = close the old contract + open a new one. The old leg is booked at its value when the
    roll was made, the new leg at that value + the net credit, so the total P&L is exact."""
    out = []
    for p in filled:
        it = p["intent"]
        if it.get("type") != "option_roll":
            out.append(p); continue
        net, ts, assumed = _fill(store, p)
        old_v = float((it.get("meta") or {}).get("old_value") or 0)
        r = str(it["right"]).upper()[:1]
        base = {k: v for k, v in it.items() if k not in ("type", "new_expiry", "new_strike", "limit")}
        close = {**p, "id": p["id"] + ":close", "_px": old_v, "_ts": ts, "_assumed": assumed,
                 "intent": {**base, "type": "option_close", "limit": old_v}}
        meta = {**(it.get("meta") or {}), "rolled_from": p["id"]}
        opened = {**p, "id": p["id"] + ":open", "_px": round(old_v + net, 4), "_ts": ts, "_assumed": assumed,
                  "created_at": p["created_at"] + "z",
                  "intent": {**base, "type": "csp_open" if r == "P" else "cc_open",
                             "expiry": it["new_expiry"], "strike": it["new_strike"], "limit": round(old_v + net, 4),
                             "meta": meta}}
        out += [close, opened]
    return out


def build_trades(store: Store, account: str = "paper") -> list[dict]:
    filled = sorted((p for p in store.list(statuses=("filled",), limit=100_000)
                     if in_book(p["intent"], account)),
                    key=lambda p: p["created_at"])
    filled = _expand_rolls(store, filled)
    closes = [p for p in filled if p["intent"].get("type") in ("option_close", "put_spread_close", "stock_sell",
                                                               "debit_spread_close")]
    used: set = set()
    trades = []
    for p in filled:
        it = p["intent"]
        if it.get("type") not in OPEN_TYPES:
            continue
        px, ts, assumed = _fill(store, p)
        strat = strategy_of(it)
        t = dict(id=p["id"], type=it["type"], strategy=strat, label=label_of(strat), symbol=it["symbol"].upper(),
                 qty=int(it["qty"]), entry=px, entry_ts=ts, assumed=assumed, intent=it, exit=None)
        key = _open_key(it)
        # A stock buy whose bracket stop already filled (or that was sold in the IBKR app) is closed by THAT
        # event —
        # a later sell of another lot of the same stock must not be matched to it.
        ended = None
        if it["type"] == "stock_buy":
            evs = store.events_for(p["id"], "stop_filled") or store.events_for(p["id"], "closed_outside")
            if evs:
                ended = evs[-1]["ts"]
        for c in closes:
            if c["id"] in used or close_key(c["intent"]) != key:
                continue
            cpx, cts, cassumed = _fill(store, c)
            if cts < ts or (ended and cts > ended):
                continue
            used.add(c["id"])
            t["exit"] = dict(px=cpx, ts=cts, how="closed", assumed=cassumed, by=c["id"],
                             rule=(c["intent"].get("meta") or {}).get("rule"))
            break
        if it["type"] == "option_buy":           # resting exits (take profit / stops) that filled at IBKR
            parts = [((e["detail"] or {}), e["ts"]) for e in store.events_for(p["id"], "exit_fill")]
            t["partials"] = [dict(qty=int(d.get("qty") or 0), px=abs(float(d["price"])) if d.get("price") else None,
                                  ts=ts, type=d.get("type")) for d, ts in parts]
            done = sum(x["qty"] for x in t["partials"])
            if t["exit"] is None and t["partials"] and done >= t["qty"]:
                last = max(t["partials"], key=lambda x: x["ts"])
                t["exit"] = dict(px=None, ts=last["ts"], how="exits at IBKR", assumed=False)
        if t["exit"] is None and it["type"] == "stock_buy":
            ev = store.events_for(p["id"], "stop_filled")
            if ev:
                sp = (ev[-1]["detail"] or {}).get("price")
                t["exit"] = dict(px=abs(float(sp)) if sp else float(it["stop"]), ts=ev[-1]["ts"], how="stopped",
                                 assumed=not sp)
            else:
                ev = store.events_for(p["id"], "closed_outside")      # sold in the IBKR app / outside the system
                if ev:
                    sp = (ev[-1]["detail"] or {}).get("price")
                    t["exit"] = dict(px=abs(float(sp)) if sp else None, ts=ev[-1]["ts"], how="closed in IBKR",
                                     assumed=not sp)
        trades.append(t)
    return trades


def grade(trades: list[dict], close_on: Callable[[str, date], float | None],
          option_mid: Callable, last: Callable[[str], float | None], today: date) -> list[dict]:
    out = []
    for t in trades:
        it, q = t["intent"], t["qty"]
        d0 = _d(t["entry_ts"])
        ex = dict(t["exit"]) if t["exit"] else None
        if ex:
            ex["date"] = _d(ex["ts"])
        elif t["type"] != "stock_buy" and _exp(it["expiry"]) < today:
            S = close_on(t["symbol"], _exp(it["expiry"]))
            if S is None:
                out.append({**t, "status": "no data"}); continue
            if t["type"] == "csp_open":
                v = max(0.0, float(it["strike"]) - S)
            elif t["type"] == "cc_open":
                v = max(0.0, S - float(it["strike"]))
            elif t["type"] == "option_buy":
                k = float(it["strike"])
                v = max(0.0, S - k) if str(it["right"]).upper()[:1] == "C" else max(0.0, k - S)
            elif t["type"] == "debit_spread_open":
                lo_, sh_ = float(it["long_strike"]), float(it["short_strike"])
                v = (max(0.0, S - lo_) - max(0.0, S - sh_)) if str(it["right"]).upper()[:1] == "C" \
                    else (max(0.0, lo_ - S) - max(0.0, sh_ - S))
            else:
                v = max(0.0, float(it["short_strike"]) - S) - max(0.0, float(it["long_strike"]) - S)
            ex = dict(px=v, date=_exp(it["expiry"]), how="expired" if v == 0 else "expired ITM", assumed=False)
        else:   # still open: mark to market
            if t["type"] == "stock_buy":
                v = last(t["symbol"])
            elif t["type"] == "csp_open":
                v = option_mid(t["symbol"], str(it["expiry"]), float(it["strike"]), "P")
            elif t["type"] == "cc_open":
                v = option_mid(t["symbol"], str(it["expiry"]), float(it["strike"]), "C")
            elif t["type"] == "option_buy":
                v = option_mid(t["symbol"], str(it["expiry"]), float(it["strike"]), str(it["right"]).upper()[:1])
            elif t["type"] == "debit_spread_open":
                r_ = str(it["right"]).upper()[:1]
                a = option_mid(t["symbol"], str(it["expiry"]), float(it["long_strike"]), r_)
                b = option_mid(t["symbol"], str(it["expiry"]), float(it["short_strike"]), r_)
                v = None if a is None or b is None else max(0.0, a - b)
            else:
                a = option_mid(t["symbol"], str(it["expiry"]), float(it["short_strike"]), "P")
                b = option_mid(t["symbol"], str(it["expiry"]), float(it["long_strike"]), "P")
                v = None if a is None or b is None else max(0.0, a - b)
            ex = dict(px=v, date=today, how="open", assumed=False)
        parts = [x for x in t.get("partials") or [] if x["qty"] > 0]
        if parts:                                 # blend: legs sold at IBKR + the rest at the exit/mark
            sold = min(q, sum(x["qty"] for x in parts))
            px_known = all(x["px"] is not None for x in parts)
            if px_known:
                rest = q - sold
                if rest > 0 and ex["px"] is None:
                    out.append({**t, "status": "no data"}); continue
                tot = sum(x["qty"] * x["px"] for x in parts) + (rest * ex["px"] if rest > 0 else 0)
                ex["px"] = tot / q
                ex["legs"] = [dict(qty=x["qty"], px=x["px"], type=x["type"]) for x in parts]
                if rest == 0:
                    ex["how"], ex["date"] = "exits at IBKR", _d(max(x["ts"] for x in parts))
        if ex["px"] is None:
            out.append({**t, "status": "no data"}); continue

        if t["type"] == "stock_buy":
            pnl = (ex["px"] - t["entry"]) * q
            capital = t["entry"] * q
            risk = (t["entry"] - float(it["stop"])) * q if it.get("stop") else capital
        elif t["type"] in ("option_buy", "debit_spread_open"):
            pnl = (ex["px"] - t["entry"]) * 100 * q
            capital = t["entry"] * 100 * q
            risk = capital
        else:
            pnl = (t["entry"] - ex["px"]) * 100 * q
            if t["type"] in ("csp_open", "cc_open"):
                capital = float(it["strike"]) * 100 * q
                risk = capital
            else:
                capital = (float(it["short_strike"]) - float(it["long_strike"]) - t["entry"]) * 100 * q
                risk = capital
        s0, s1 = close_on("SPY", d0), close_on("SPY", ex["date"])
        spy = capital * (s1 / s0 - 1) if s0 and s1 else None
        out.append({**t, "status": "open" if ex["how"] == "open" else "closed", "exit": ex,
                    "exit_date": str(ex["date"]), "entry_date": str(d0), "days": (ex["date"] - d0).days,
                    "pnl": round(pnl, 2), "capital": round(capital, 2), "risk": round(risk, 2),
                    "R": round(pnl / risk, 2) if risk > 0 else None,
                    "spy": round(spy, 2) if spy is not None else None,
                    "edge": round(pnl - spy, 2) if spy is not None else None})
    return out


def summarize(graded: list[dict], today: date) -> dict:
    groups = {}
    for g in graded:
        if g.get("status") not in ("open", "closed"):
            continue
        k = groups.setdefault(g["label"], dict(closed=0, open=0, wins=0, pnl=0.0, spy=0.0, open_pnl=0.0,
                                               week_pnl=0.0, week_spy=0.0, week_n=0))
        if g["status"] == "open":
            k["open"] += 1; k["open_pnl"] += g["pnl"]; continue
        k["closed"] += 1; k["wins"] += g["pnl"] > 0; k["pnl"] += g["pnl"]; k["spy"] += g["spy"] or 0
        if date.fromisoformat(g["exit_date"]) > today - timedelta(days=7):
            k["week_n"] += 1; k["week_pnl"] += g["pnl"]; k["week_spy"] += g["spy"] or 0
    tot = {f: sum(v[f] for v in groups.values()) for f in
           ("closed", "open", "wins", "pnl", "spy", "open_pnl", "week_pnl", "week_spy", "week_n")}
    return dict(groups=groups, total=tot, enough=tot["closed"] >= MIN_SAMPLE)


def render(summary: dict, graded: list[dict], today: date) -> str:
    t = summary["total"]
    md = [f"# Vantage scorecard — {today}", ""]
    if not graded:
        return "\n".join(md + ["No trades yet. The first one appears here once an approved order fills."])
    verdict = ("" if summary["enough"] else
               f"**Only {t['closed']} closed trade{'s' if t['closed'] != 1 else ''} — under {MIN_SAMPLE}, so this "
               f"is noise, not evidence. Keep paper trading.**")
    md += [f"Closed: **{t['closed']}** · win rate {t['wins'] / t['closed']:.0%} · P&L **${t['pnl']:+,.0f}** "
           f"vs same money in SPY ${t['spy']:+,.0f} → edge **${t['pnl'] - t['spy']:+,.0f}**"
           if t["closed"] else "Closed: 0", "",
           f"This week: {t['week_n']} closed, ${t['week_pnl']:+,.0f} vs SPY ${t['week_spy']:+,.0f}  ·  "
           f"Open: {t['open']} trade{'s' if t['open'] != 1 else ''}, ${t['open_pnl']:+,.0f} unrealised", ""]
    if verdict:
        md += [verdict, ""]
    md += ["| Strategy | Closed | Win | P&L | SPY same $ | Edge | Open (unrealised) |", "|---|---|---|---|---|---|---|"]
    for name, g in summary["groups"].items():
        win = f"{g['wins'] / g['closed']:.0%}" if g["closed"] else "—"
        md.append(f"| {name} | {g['closed']} | {win} | ${g['pnl']:+,.0f} | ${g['spy']:+,.0f} | "
                  f"${g['pnl'] - g['spy']:+,.0f} | {g['open']} (${g['open_pnl']:+,.0f}) |")
    md += ["", "## Trades", "", "| Opened | Trade | Exit | Days | P&L | R | vs SPY |", "|---|---|---|---|---|---|---|"]
    for g in sorted(graded, key=lambda x: x.get("entry_date", ""), reverse=True):
        if g.get("status") not in ("open", "closed"):
            md.append(f"| ? | {g['symbol']} {g['type']} | no price data | | | | |"); continue
        it = g["intent"]
        if g["type"] in ("csp_open", "cc_open"):
            right = "P" if g["type"] == "csp_open" else "C"
            what = f"{g['symbol']} {it['expiry']} {float(it['strike']):g}{right} @ {g['entry']:.2f}"
        elif g["type"] == "put_spread_open":
            what = (f"{g['symbol']} {it['expiry']} {float(it['short_strike']):g}/"
                    f"{float(it['long_strike']):g}P @ {g['entry']:.2f}")
        else:
            what = f"{g['qty']} {g['symbol']} @ {g['entry']:.2f}"
        ex = g["exit"]
        how = ex["how"] + (f" ({ex['rule']})" if ex.get("rule") else "") + (" *" if ex.get("assumed") or g["assumed"] else "")
        r = "—" if g["R"] is None else g["R"]
        edge = "" if g["edge"] is None else f"${g['edge']:+,.0f}"
        md.append(f"| {g['entry_date']} | {what} | {how} @ {ex['px']:.2f} | {g['days']} | ${g['pnl']:+,.0f} | "
                  f"{r} | {edge} |")
    md += ["", "\\* price assumed (limit/stop level) because IBKR didn't report a fill price. "
               "Commissions not included. SPY column = the same capital held in SPY over the same days."]
    return "\n".join(md)


def run(store: Store, state_dir, close_on, option_mid, last, today: date, live: bool = False) -> dict:
    """Grades the paper trades, and the real ones when `live`. Writes the files the app reads."""
    graded = grade(build_trades(store), close_on, option_mid, last, today)
    summary = summarize(graded, today)
    md = render(summary, graded, today)
    (state_dir / "scorecard.md").write_text(md + "\n")
    (state_dir / "scorecard.json").write_text(json.dumps(dict(as_of=str(today), summary=summary,
                                                               trades=graded), indent=2, default=str))
    live_graded = None
    if live:
        live_graded = grade(build_trades(store, "live"), close_on, option_mid, last, today)
        (state_dir / "scorecard_live.json").write_text(json.dumps(dict(            # real money, for the app
            as_of=str(today), summary=summarize(live_graded, today), trades=live_graded), indent=2, default=str))
    return dict(summary=summary, trades=graded, md=md, live_trades=live_graded)


def yahoo_prices():
    """(close_on, last) backed by Yahoo daily closes, cached per symbol."""
    import yfinance as yf
    cache: dict = {}

    def hist(sym):
        if sym not in cache:
            try:
                h = yf.Ticker(sym).history(period="2y", auto_adjust=False)["Close"].dropna()
                h.index = [i.date() for i in h.index]
                cache[sym] = h
            except Exception:
                cache[sym] = None
        return cache[sym]

    def close_on(sym, d):
        h = hist(sym)
        if h is None:
            return None
        h = h[[i <= d for i in h.index]]
        return float(h.iloc[-1]) if len(h) else None

    def last(sym):
        # Mark open positions at the live price first (IBKR stream / Yahoo pre+post); the daily close is only a
        # fallback,
        # because it is wrong after hours.
        try:
            from . import ai
            q = ai.quotes([sym]).get(sym) or {}
            if q.get("last"):
                return float(q["last"])
        except Exception:  # noqa: BLE001
            pass
        h = hist(sym)
        return float(h.iloc[-1]) if h is not None and len(h) else None

    return close_on, last
