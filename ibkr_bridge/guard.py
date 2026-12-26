"""Market guard: watches the market and every position every 2 minutes in US market hours, so a fast fall doesn't wait
for the daily exit run.

  market   SPY down >= market_drop on the day, or VIX up >= vix_jump on the day -> phone alert
  options  a bought option down >= option_day_drop today, or >= option_total_drop from what it cost
  stocks   a stock down >= stock_day_drop today
  short options (puts/calls sold) whose value reached short_option_mult x the credit -> alert

What happens:
  - every trigger sends ONE push (per position per level per day)
  - IBKR positions also get a ready CLOSE order: on the paper account it is placed automatically, on the real one it
    waits in Orders for your tap
  - an option the guard closed stays on a watch: one push if it recovers above the exit price
The long-term funds are left alone.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from pathlib import Path

from .config import LONG_TERM_FUNDS

STOCK_SLIP, OPTION_SLIP = 0.01, 0.05       # how far the closing limit gives way from the last price
OCC = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])(\d{8})$")


def occ(sym: str, expiry: str, right: str, strike: float) -> str:
    """Yahoo / OCC option symbol: SPY261023C00600000."""
    return f"{sym.upper()}{str(expiry)[2:8]}{right.upper()[:1]}{int(round(strike * 1000)):08d}"


def pretty(sym: str) -> str:
    """SPY261113P00600000 -> 'SPY 600P 13 Nov'; anything else unchanged."""
    m = OCC.match(sym.upper())
    if not m:
        return sym
    root, ymd, right, k = m.group(1), m.group(2), m.group(3), int(m.group(4)) / 1000
    return f"{root} {k:g}{right} {datetime.strptime(ymd, '%y%m%d'):%-d %b}"


def underlying(sym: str) -> str:
    m = OCC.match(sym.upper())
    return m.group(1) if m else sym


def _expired(occ_sym: str) -> bool:
    m = OCC.match(occ_sym.upper())
    if not m:
        return False
    try:
        return datetime.strptime(m.group(2), "%y%m%d").date() < date.today()
    except ValueError:
        return False


def watch_list(paper_pos: list[dict], live_pos: list[dict]) -> list[dict]:
    """Everything to watch: [{key, symbol (Yahoo), kind: stock|long_opt|short_opt, qty, cost, book, close}]"""
    out = []
    from .models import vertical_leg_keys
    for book, pos in (("paper", paper_pos), ("live", live_pos)):
        legs = vertical_leg_keys(pos)          # debit-spread legs are exited as one combo (exits.py)
        for p in pos:
            if p.get("sec_type") == "OPT" and (str(p.get("symbol", "")).upper(), str(p.get("expiry")),
                                               float(p.get("strike") or 0), str(p.get("right") or "").upper()[:1]) in legs:
                continue
            pin = {"ibkr_account": p["account"]} if book == "live" and p.get("account") else {}
            book_key = f"{book}{'-' + str(p['account'])[-3:] if pin else ''}"
            if p.get("sec_type") == "STK":
                if str(p.get("symbol") or "").upper() in LONG_TERM_FUNDS:
                    continue
                if not p.get("qty") or p["qty"] <= 0:
                    continue                   # ib.positions() can return a closed (qty 0) row
                whole = int(p["qty"])         # IBKR's order API takes whole shares only
                out.append(dict(key=f"{book_key}:{p['symbol']}", symbol=p["symbol"], kind="stock", qty=p["qty"],
                                cost=p.get("avg_cost"), book=book,        # under one share: no close order
                                close=dict(type="stock_sell", symbol=p["symbol"], qty=whole, cancel_stops=True, **pin)
                                if whole >= 1 else None))
            elif p.get("sec_type") == "OPT" and p.get("expiry") and p.get("strike"):
                y = occ(p["symbol"], p["expiry"], p["right"], float(p["strike"]))
                long_ = p["qty"] > 0
                out.append(dict(key=f"{book_key}:{y}", symbol=y, kind="long_opt" if long_ else "short_opt",
                                qty=p["qty"], cost=p.get("avg_cost"), book=book,
                                close=dict(type="option_close", symbol=p["symbol"], qty=int(abs(p["qty"])),
                                           expiry=p["expiry"], strike=float(p["strike"]), right=p["right"], **pin)))
    return out


def evaluate(quotes: dict, items: list[dict], cfg, sent: dict, today: date,
             protected: dict | None = None) -> tuple[list[dict], list[dict]]:
    """
    quotes: {symbol: (last, previous_close)}. sent: {key: level} already alerted today.
    -> (alerts [{key, title, body, ticker, priority, level}], closes [{item, why}])
    """
    alerts, closes = [], []

    def once(key, level, title, body, ticker, priority="high", book=None):
        if sent.get(key, 0) >= level:
            return False
        sent[key] = level
        alerts.append(dict(key=key, title=title, body=body, ticker=ticker, priority=priority, level=level, book=book))
        return True

    spy, vix = quotes.get("SPY"), quotes.get("^VIX")
    if spy and spy[1]:
        d = spy[0] / spy[1] - 1
        if d <= -cfg.market_drop * 2:
            once("market:SPY", 2, f"Market falling hard: SPY {d:+.1%}",
                 "Check open positions — guard closes are in Orders.", "SPY")
        elif d <= -cfg.market_drop:
            if once("market:SPY", 1, f"Market weak: SPY {d:+.1%} today",
                    "Guard is watching every position every 2 minutes.", "SPY", "normal"):
                alerts[-1]["push"] = False          # the market-status change (SELL-OFF) already rang
    if vix and vix[1] and vix[0] / vix[1] - 1 >= cfg.vix_jump:
        if once("market:VIX", 1, f"VIX {vix[0] / vix[1] - 1:+.0%} to {vix[0]:.1f}",
                "Volatility jumped — option prices move fast.", "VIX"):
            alerts[-1]["push"] = False          # same: pulse/market status cover it

    for it in items:
        q = quotes.get(it["symbol"])
        if not q or not q[0]:
            continue
        last, prev = q
        day = (last / prev - 1) if prev else None
        cost = it.get("cost")
        total = (last / cost - 1) if cost else None
        name = it.get("name") or pretty(it["symbol"])
        why = None
        if it["kind"] == "long_opt":
            if day is not None and day <= -cfg.option_day_drop:
                why = f"{name} down {abs(day):.0%} today"
            elif total is not None and total <= -cfg.option_total_drop:
                why = f"{name} down {abs(total):.0%} from what it cost"
        elif it["kind"] == "short_opt":
            if cost and last >= cost * cfg.short_option_mult:
                why = f"{name} sold for {cost:.2f}, now {last:.2f} — loss is {last / cost:.1f}x the credit"
        elif it["kind"] == "stock":
            if day is not None and day <= -cfg.stock_day_drop:
                why = f"{name} down {abs(day):.1%} today"
        if not why:
            continue
        prot = (protected or {}).get(it["key"])
        if prot:                                   # its stop already rests at IBKR: the plan handles it, no panic close
            where = f"{'Real' if it['book'] == 'live' else 'Paper'}: {prot} — no close needed."
        elif it["book"] in ("paper", "live") and not it.get("close"):
            where = (f"{'real account' if it['book'] == 'live' else 'paper account'} — under one share: the system can't "
                     f"sell a fraction, sell it in the IBKR app if you want out")
        else:
            where = {"paper": "paper account — closing it", "live": "real account — tap Close in Orders"}[it["book"]]
        if once(it["key"], 1, f"Guard: {why}", where, underlying(it["symbol"]),
                book={"paper": "paper", "live": "real"}.get(it["book"], "real")):
            if it.get("close") and not prot:
                closes.append(dict(item=it, why=why, last=last))
                if it["book"] == "live":            # the "Real: close X to review" push says it; this row = inbox
                    alerts[-1]["push"] = False
    return alerts, closes


def close_intent(c: dict) -> dict:
    it, last = c["item"], c["last"]
    base = dict(c["item"]["close"])
    if base["type"] == "stock_sell":
        base["limit"] = round(last * (1 - STOCK_SLIP), 2)
    else:
        # bought option: sell a little under; sold option: buy back a little over
        base["limit"] = round(max(0.01, last * (1 - OPTION_SLIP if it["kind"] == "long_opt" else 1 + OPTION_SLIP)), 2)
    base["rationale"] = f"GUARD: {c['why']} — close now."
    base["meta"] = {"rule": "guard", "guard_price": last}
    if it["book"] == "live":
        base.update(account="live", purpose="sleeve")
    return base


def fetch_quotes(symbols: list[str], state=None) -> dict:
    """{sym: (last, previous close)}. The IBKR stream (quotes.json, refreshed every 2 s) has both numbers and is used
    first: downloading 5 days of Yahoo history is slow for a guard pass that runs every 2 minutes."""
    import yfinance as yf
    out = {}
    syms = sorted(set(symbols))
    if not syms:
        return out
    try:
        from . import mcal
        regular = mcal.regular(datetime.now(timezone.utc))
    except Exception:  # noqa: BLE001
        regular = False
    if state is not None and regular:
        try:
            import time as _t
            d = json.loads((Path(state) / "stream" / "quotes.json").read_text())
            if _t.time() - float(d.get("ts") or 0) <= 30:
                q = d.get("quotes") or {}
                for s in list(syms):
                    r = q.get(s) or q.get({"^VIX": "VIX"}.get(s, "")) or {}
                    if r.get("last") and r.get("prevClose"):
                        out[s] = (float(r["last"]), float(r["prevClose"]))
                syms = [s for s in syms if s not in out]
        except Exception:  # noqa: BLE001 — no stream: Yahoo for all
            pass
    if not syms:
        return out
    df = yf.download(syms, period="5d", interval="1d", auto_adjust=False, group_by="ticker", threads=6, progress=False)
    for s in syms:
        try:
            c = (df[s] if (len(syms) > 1 or getattr(df.columns, "nlevels", 1) > 1) else df)["Close"].dropna()
            if len(c) >= 2:
                out[s] = (float(c.iloc[-1]), float(c.iloc[-2]))
            elif len(c) == 1:
                out[s] = (float(c.iloc[-1]), None)
        except Exception:  # noqa: BLE001
            continue
    return out


def run(bridge, remote, now: datetime, log=print) -> dict:
    """One guard pass. State in <state>/guard.json (alerts sent today, re-entry watch)."""
    from .store import ET
    cfg = bridge.cfg.guard
    state_p = bridge.cfg.state_path / "guard.json"
    st = json.loads(state_p.read_text()) if state_p.exists() else {}
    today = now.astimezone(ET).date().isoformat()
    if st.get("day") != today:
        st = {"day": today, "sent": {}, "reentry": st.get("reentry", []), "log": st.get("log", [])}
    st["reentry"] = [r for r in st.get("reentry", []) if not _expired(str(r.get("symbol", "")).upper())]
    paper = json.loads((bridge.cfg.state_path / "ibkr_snapshot.json").read_text())["account"]["positions"] \
        if (bridge.cfg.state_path / "ibkr_snapshot.json").exists() else []
    _ls = json.loads((bridge.cfg.state_path / "ibkr_live_snapshot.json").read_text()) \
        if (bridge.cfg.state_path / "ibkr_live_snapshot.json").exists() else {}
    live = _ls.get("all_positions") or (_ls.get("account") or {}).get("positions") or []
    items = watch_list(paper, live)
    quotes = fetch_quotes(["SPY", "^VIX"] + [i["symbol"] for i in items] + [r["symbol"] for r in st["reentry"]],
                          bridge.cfg.state_path)
    from . import protection
    prot = protection.of(bridge.cfg.state_path, bridge.store)
    protected = {i["key"]: prot[(i["book"] == "live", i["symbol"].upper())]["why"] for i in items
                 if i["kind"] == "stock" and i["book"] in ("paper", "live")
                 and (i["book"] == "live", i["symbol"].upper()) in prot
                 and (i["book"] != "live" or protection.at_ibkr(prot[(True, i["symbol"].upper())]))}
    alerts, closes = evaluate(quotes, items, cfg, st["sent"], now.date(), protected)
    for a in alerts:
        remote.alert(a["title"], a["body"], a["ticker"], a["priority"],
                     "market" if a["key"].startswith("market:") else "guard", book=a.get("book"), push=a.get("push"))
        log(f"GUARD alert: {a['title']}")
        st["log"] = (st.get("log", []) + [dict(at=now.isoformat(timespec="minutes"), title=a["title"],
                                               body=a["body"])])[-40:]
    st["checked_at"], st["watching"] = now.isoformat(timespec="seconds"), len(items)
    state_p.write_text(json.dumps(st, indent=1))        # alerts are recorded even if IBKR is down below
    made = []
    from .optprotect import protected
    active = str(getattr(bridge.cfg.live, "account", "") or "")
    shielded = {(f"live-{str(p['intent'].get('ibkr_account') or active)[-3:]}:" if bridge.is_live(p["intent"]) else "paper:")
                + occ(p['intent']['symbol'], str(p['intent']['expiry']), str(p['intent']['right']).upper()[:1],
                      float(p['intent']['strike']))
                for p in bridge.store.list(statuses=("filled",), limit=5000)
                if protected(p["intent"]) and not bridge.store.events_for(p["id"], "exits_done")}
    for c in closes:
        if c["item"]["key"] in shielded:       # its exits already rest at IBKR: alert only
            log(f"GUARD {c['item']['symbol']}: exits rest at IBKR, no extra close")
            continue
        try:
            p = bridge.propose(close_intent(c), now=now)
        except Exception as e:  # noqa: BLE001 — Gateway down: the alert already went out; don't repeat it
            log(f"GUARD close for {c['item']['symbol']} not prepared: {e!r}")
            continue
        made.append(p)
        if c["item"]["kind"] == "stock":
            continue
        st["reentry"] = [r for r in st["reentry"] if r["symbol"] != c["item"]["symbol"]]   # one watch per symbol
        st["reentry"].append(dict(symbol=c["item"]["symbol"], exit=c["last"], at=today, why=c["why"],
                                  book="paper" if c["item"]["book"] == "paper" else "real"))
    # options: recovered above the guard exit price -> one push, then drop it
    keep, pinged = [], set()
    for r in st["reentry"][-30:]:
        if r["symbol"] in pinged:                       # one push per symbol
            continue
        q = quotes.get(r["symbol"])
        if q and q[0] and q[0] > r["exit"] * (1 + cfg.reentry_bounce) and r["at"] != today:
            pinged.add(r["symbol"])
            title = f"Re-entry? {pretty(r['symbol'])} recovered to {q[0]:.2f}"
            st["log"] = (st.get("log", []) + [dict(at=now.isoformat(timespec="minutes"), title=title, body="")])[-40:]
            remote.alert(title, f"Guard closed it at {r['exit']:.2f} ({r['why']}). Check the plan before re-entering.",
                         underlying(r["symbol"]), "normal", "reentry", book=r.get("book"))
        elif not any(k["symbol"] == r["symbol"] for k in keep):
            keep.append(r)
    st["reentry"] = keep
    state_p.write_text(json.dumps(st, indent=1))
    return dict(alerts=alerts, closes=made)
