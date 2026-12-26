"""Market pulse: where the market stands, the prices to watch, and a push when one breaks.

Every 3 minutes, 08:30-16:20 New York on trading days (`python -m ibkr_bridge pulse`, started by the watcher):
  levels    SPY / QQQ / IWM: the previous day's high, low and close, the 20/50/200-day averages, the nearest swing
            highs and lows of the last year, the 52-week high. Each has a name, so a push says what broke.
  trend     uptrend / pullback in an uptrend / range / downtrend / bounce in a downtrend, RSI, the next support and
            resistance, the move that VIX implies for today
  VIX       its level, its change today, and its curve against the 3-month and 9-day index
  status    GO / WAIT / SELLOFF / CRASH (regime.py), saved for the order rules and published as document 'regime'
  alerts    a push when an index closes a 5-minute bar through a named level (once per level and direction a day),
            when VIX crosses a line or its curve turns over, and on a day larger than 1.5x the implied move
  briefs    09:00 before the open, 12:30 midday, 16:05 at the close
Publishes documents 'pulse' and 'regime'. Nothing here trades.
"""
from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, time
from pathlib import Path

from .store import ET

INDEX = ["SPY", "QQQ", "IWM"]
VOL = ["^VIX", "^VIX9D", "^VIX3M"]
MACRO = {"ES=F": "S&P futures", "NQ=F": "Nasdaq futures", "^TNX": "10-yr yield", "CL=F": "Oil",
         "DX-Y.NYB": "Dollar", "GC=F": "Gold", "BTC-USD": "Bitcoin"}
VIX_LINES = [15, 20, 25, 30, 40]


def _load(p: Path, d):
    try:
        return json.loads(p.read_text()) if p.exists() else d
    except Exception:  # noqa: BLE001
        return d


def _save(p: Path, o):
    p.write_text(json.dumps(o, indent=1, default=str))


def sma(xs, n):
    return sum(xs[-n:]) / n if len(xs) >= n else None


def pivots(h, l, k=5, look=250):
    n = len(h)
    hi, lo = [], []
    for i in range(max(k, n - look), n - k):
        if h[i] == max(h[i - k:i + k + 1]):
            hi.append((i, h[i]))
        if l[i] == min(l[i - k:i + k + 1]):
            lo.append((i, l[i]))
    return hi, lo


def rsi(c, n=14):
    if len(c) <= n:
        return None
    g = [max(c[i] - c[i - 1], 0) for i in range(1, len(c))]
    ls = [max(c[i - 1] - c[i], 0) for i in range(1, len(c))]
    ag, al = sum(g[:n]) / n, sum(ls[:n]) / n
    for i in range(n, len(g)):
        ag = (ag * (n - 1) + g[i]) / n
        al = (al * (n - 1) + ls[i]) / n
    return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)


def build_levels(daily: dict) -> list[dict]:
    """daily: {d, o, h, l, c} completed sessions only. -> [{name, price}] (deduped within 0.15%)."""
    h, l, c, d = daily["h"], daily["l"], daily["c"], daily["d"]
    out = [dict(name="yesterday's high", price=h[-1]), dict(name="yesterday's low", price=l[-1]),
           dict(name="yesterday's close", price=c[-1])]
    for n in (20, 50, 200):
        v = sma(c, n)
        if v:
            out.append(dict(name=f"{n}-day average", price=v))
    out.append(dict(name="52-week high", price=max(h[-252:])))
    ph, pl = pivots(h, l)
    for i, p in ph[-6:]:
        out.append(dict(name=f"swing high {d[i][5:]}", price=p))
    for i, p in pl[-6:]:
        out.append(dict(name=f"swing low {d[i][5:]}", price=p))
    out.sort(key=lambda x: x["price"])
    ded = []
    for x in out:
        if ded and abs(x["price"] / ded[-1]["price"] - 1) < 0.0015:
            ded[-1]["name"] += " + " + x["name"]
            continue
        ded.append(dict(name=x["name"], price=round(x["price"], 2)))
    return ded


def trend_state(c: list[float], price: float) -> tuple[str, float | None]:
    s20, s50, s200 = sma(c, 20), sma(c, 50), sma(c, 200)
    r = rsi(c + [price])
    if not (s50 and s200):
        return "unknown", r
    if price > s200 and s50 > s200:
        st = "uptrend" if price > s20 and price > s50 else "pullback in an uptrend"
    elif price < s200 and s50 < s200:
        st = "downtrend" if price < s20 and price < s50 else "bounce in a downtrend"
    else:
        st = "range / transition"
    return st, r


def vix_band(v: float) -> str:
    return ("calm" if v < 15 else "normal" if v < 20 else "elevated" if v < 25 else "stress" if v < 30 else "panic")


def buzz(title: str) -> bool:
    """Which pulse rows ring the phone. The rest land in the inbox silently: index level breaks flip back and
    forth, VIX 15/20 crossings and the midday/close notes are context only.
    Push: pre-market note, big day, VIX curve inverting/normalising, VIX crossing UP through 25/30/40."""
    if title.startswith(("Pre-market", "Big day", "VIX curve")):
        return True
    m = re.match(r"VIX above (\d+)", title)
    return bool(m and int(m.group(1)) >= 25)


def crossings(levels: list[dict], prev: float, last: float, min_pct: float = 0.001) -> list[dict]:
    """Levels crossed between two 5-minute closes (must clear the level by min_pct)."""
    out = []
    for lv in levels:
        p = lv["price"]
        if prev < p and last > p * (1 + min_pct):
            out.append(dict(**lv, dir="up"))
        elif prev > p and last < p * (1 - min_pct):
            out.append(dict(**lv, dir="down"))
    return out


def next_levels(levels: list[dict], price: float) -> tuple[dict | None, dict | None]:
    below = [x for x in levels if x["price"] < price * 0.999]
    above = [x for x in levels if x["price"] > price * 1.001]
    return (below[-1] if below else None), (above[0] if above else None)


# ------------------------------------------------------------------ data
def fetch(symbols: list[str], period: str, interval: str, prepost: bool = False) -> dict:
    import yfinance as yf
    df = yf.download(symbols, period=period, interval=interval, group_by="ticker", threads=6, progress=False,
                     auto_adjust=False, prepost=prepost)
    out = {}
    for s in symbols:
        try:
            x = (df[s] if (len(symbols) > 1 or getattr(df.columns, "nlevels", 1) > 1) else df).dropna()
        except Exception:  # noqa: BLE001
            continue
        out[s] = x
    return out


def daily_cache(state: Path, today: date) -> dict:
    p = state / "daily.json"
    c = _load(p, {})
    if c.get("_date") == today.isoformat():
        return c
    c = {"_date": today.isoformat()}
    for s, x in fetch(INDEX + VOL, "2y", "1d").items():
        x = x[x.index.date < today]
        c[s] = dict(d=[i.date().isoformat() for i in x.index], o=[float(v) for v in x["Open"]], h=[float(v) for v in x["High"]],
                    l=[float(v) for v in x["Low"]], c=[float(v) for v in x["Close"]])
    _save(p, c)
    return c


# ------------------------------------------------------------------ main
def _status(remote, state_root: Path, daily: dict, inst: list[dict], vixd: dict | None, market_open: bool, now: datetime,
            st: dict, log) -> dict | None:
    """The market status (regime.py): saved, published, and pushed when it changes."""
    from . import regime as rg
    from .strategy.rules import MARKET
    days, today = daily.get(MARKET), now.astimezone(ET).date().isoformat()
    if not days:
        return None
    try:
        from .overnight import context
        night = context(state_root, now) or None              # tonight's reading only, never an old one
    except Exception:  # noqa: BLE001
        night = None
    index, v = next((i for i in inst if i["symbol"] == MARKET), {}), vixd or {}
    prev = rg.load(state_root, now)
    new = rg.overlay(rg.assess(days["h"], days["l"], days["c"]), prev, today, index.get("chg"), v.get("level"), v.get("chg"),
                     (night or {}).get("level"), market_open)
    reg, changed = rg.step(prev, {**new, "asOf": now.isoformat(timespec="minutes")})
    if changed:
        reg["since"] = now.isoformat(timespec="minutes")
    if night:
        reg["overnight"] = night
    rg.save(state_root, reg)
    if changed and prev:
        title = f"Market status: {reg['state']} (was {prev.get('state')})"
        body = " ".join([reg["action"], "Why: " + "; ".join(reg["why"]) + "."] + [w + "." for w in reg["watch"]])
        try:
            if remote:
                remote.alert(title, body, "STATUS", "high", "market")
        except Exception as e:  # noqa: BLE001
            log(f"status push failed: {e}")
        st["alerts"].append(dict(t=now.astimezone(ET).strftime("%H:%M"), title=title, body=body))
        log(f"pulse: {title}")
    if remote:
        remote.publish("regime", reg)
    return reg


def run(remote, state_root: Path, now: datetime | None = None, log=print) -> dict:
    from .store import now_utc
    now = now or now_utc()
    et = now.astimezone(ET)
    today = et.date()
    sdir = state_root / "pulse"
    sdir.mkdir(parents=True, exist_ok=True)
    daily = daily_cache(sdir, today)
    intr = fetch(INDEX + VOL + list(MACRO), "1d", "5m")
    st = _load(sdir / "state.json", {})
    if st.get("day") != today.isoformat():
        st = {"day": today.isoformat(), "sent": [], "last": {}, "briefs": {}, "alerts": [], "vix_last": None, "ratio_last": None}

    def last_close(sym):
        x = intr.get(sym)
        return float(x["Close"].iloc[-1]) if x is not None and len(x) else None

    market_open = time(9, 30) <= et.time() <= time(16, 0)
    from .mcal import is_trading_day
    weekday = is_trading_day(et)
    session = ("regular" if market_open and weekday else
               "pre-market" if weekday and time(4, 0) <= et.time() < time(9, 30) else
               "after hours" if weekday and time(16, 0) < et.time() <= time(20, 0) else "closed")
    ext = {}
    if session in ("pre-market", "after hours"):     # extended-hours prints, so pre-market isn't yesterday's close
        try:
            for s_, x_ in fetch(INDEX, "1d", "5m", prepost=True).items():
                if len(x_):
                    ext[s_] = float(x_["Close"].iloc[-1])
        except Exception:  # noqa: BLE001
            pass
    inst, pushes = [], []
    for s in INDEX:
        dd = daily.get(s)
        if not dd:
            continue
        price = last_close(s) if market_open or et.time() > time(16, 0) else None
        if session == "after hours" and price:      # vs today's close, the base is yesterday's close
            price = ext.get(s) or price
        elif session == "pre-market":
            price = ext.get(s)
        price = price or dd["c"][-1]
        levels = build_levels(dd)
        state, r = trend_state(dd["c"], price)
        sup, res = next_levels(levels, price)
        chg = price / dd["c"][-1] - 1
        x = intr.get(s)
        day_hi = float(x["High"].max()) if x is not None and len(x) and market_open else None
        day_lo = float(x["Low"].min()) if x is not None and len(x) and market_open else None
        inst.append(dict(symbol=s, price=round(price, 2), chg=round(chg, 4), session=session, extended=s in ext,
                         trend=state, rsi=round(r) if r else None,
                         support=sup, resistance=res, levels=levels, high=day_hi, low=day_lo))
        # level breaks on completed 5-minute bars
        if market_open and x is not None and len(x) >= 2:
            prev = st["last"].get(s, float(x["Close"].iloc[-2]))
            cr = [c_ for c_ in crossings(levels, prev, price) if f"{s}|{c_['price']}|{c_['dir']}" not in st["sent"]]
            if cr:
                for c_ in cr:
                    st["sent"].append(f"{s}|{c_['price']}|{c_['dir']}")
                nsup, nres = next_levels(levels, price)
                main = cr[-1] if cr[-1]["dir"] == "up" else cr[0]
                verb = "broke above" if main["dir"] == "up" else "broke below"
                nxt = (f"next resistance {nres['price']} ({nres['name']})" if main["dir"] == "up" and nres else
                       f"next support {nsup['price']} ({nsup['name']})" if nsup else "")
                pushes.append((f"{s} {verb} {main['price']} — {main['name']}",
                               f"{s} {price:.2f} ({chg:+.1%}). {nxt}. Trend: {state}.", s))
            st["last"][s] = price

    # VIX
    vix, v9, v3 = last_close("^VIX"), last_close("^VIX9D"), last_close("^VIX3M")
    vprev = (daily.get("^VIX") or {}).get("c", [None])[-1]
    vix = vix or vprev
    vixd = None
    if vix:
        ratio = (vix / v3) if v3 else None
        vixd = dict(level=round(vix, 2), chg=round(vix / vprev - 1, 4) if vprev else None, band=vix_band(vix),
                    nine=round(v9, 2) if v9 else None, three=round(v3, 2) if v3 else None,
                    ratio=round(ratio, 3) if ratio else None)
        if market_open:
            lastv = st.get("vix_last") or vprev
            for line in VIX_LINES:
                key = f"VIX|{line}|{'up' if vix > line else 'down'}"
                if lastv and ((lastv < line <= vix) or (lastv > line >= vix)) and key not in st["sent"]:
                    st["sent"].append(key)
                    up = vix > line
                    pushes.append((f"VIX {'above' if up else 'back under'} {line}: {vix:.1f} ({vixd['chg']:+.0%})",
                                   f"Volatility now '{vix_band(vix)}'. VIX/3-month {ratio:.2f}"
                                    + (" — inverted, near-term fear" if ratio and ratio > 1 else "") + ".", "VIX"))
            lr = st.get("ratio_last")
            if ratio and lr and (lr <= 1.0 < ratio or lr > 1.0 >= ratio):
                key = f"TERM|{'inv' if ratio > 1 else 'norm'}"
                if key not in st["sent"]:
                    st["sent"].append(key)
                    pushes.append((("VIX curve inverted" if ratio > 1 else "VIX curve back to normal") + f" ({ratio:.2f})",
                                   ("VIX is above its 3-month index: the market prices stress in the near term."
                                    if ratio > 1 else "VIX is back under its 3-month index: near-term stress is easing."), "VIX"))
            st["vix_last"], st["ratio_last"] = vix, ratio

    # expected move (from VIX: daily 1-sigma ~ VIX/sqrt(252) for SPY)
    spy = next((i for i in inst if i["symbol"] == "SPY"), None)
    exp_move = (vix / 100 / math.sqrt(252)) if vix else None
    if spy and exp_move and market_open and abs(spy["chg"]) >= 1.5 * exp_move and f"BIGMOVE|{today}" not in st["sent"]:
        st["sent"].append(f"BIGMOVE|{today}")
        pushes.append((f"Big day: SPY {spy['chg']:+.1%}, {abs(spy['chg']) / exp_move:.1f}x the expected move",
                       f"VIX implied about ±{exp_move:.1%} today. Support {spy['support']['price'] if spy['support'] else '—'}, "
                       f"resistance {spy['resistance']['price'] if spy['resistance'] else '—'}.", "SPY"))

    macro = {}
    for k, nm in MACRO.items():
        x = intr.get(k)
        if x is not None and len(x):
            last, first = float(x["Close"].iloc[-1]), float(x["Open"].iloc[0])
            macro[nm] = dict(last=round(last, 2), chg=round(last / first - 1, 4))

    def line(i):
        sup, res = i["support"], i["resistance"]
        return (f"{i['symbol']} {i['price']} ({i['chg']:+.1%}) {i['trend']}, RSI {i['rsi']}; "
                f"S {sup['price'] if sup else '—'} / R {res['price'] if res else '—'}")

    reg = None
    try:
        reg = _status(remote, state_root, daily, inst, vixd, market_open, now, st, log)
    except Exception as e:  # noqa: BLE001 — the status must never break the pulse
        log(f"market status skipped: {e}")

    briefs = st.setdefault("briefs", {})
    t = et.time()
    slot = ("pre" if time(9, 0) <= t < time(9, 30) else "mid" if time(12, 30) <= t < time(13, 0)
            else "close" if time(16, 5) <= t < time(16, 30) else None)
    if slot and slot not in briefs and weekday:
        head = {"pre": "Pre-market", "mid": "Midday", "close": "Close"}[slot]
        fut = ""
        if slot == "pre":
            es, nq = macro.get("S&P futures"), macro.get("Nasdaq futures")
            fut = " · ".join(f"{n} {v['chg']:+.1%}" for n, v in (("ES", es), ("NQ", nq)) if v)
            try:                                         # what happened overnight (overnight.py)
                from .overnight import context as _ov_ctx
                ov = _ov_ctx(state_root, now)
                if ov and ov.get("level") not in (None, "none"):
                    fut = (fut + " · " if fut else "") + f"overnight {ov['level']}: " + "; ".join(ov["why"][:2])
            except Exception:  # noqa: BLE001
                pass
        vtxt = (f"VIX {vixd['level']} {vixd['band']}" + (f", curve {vixd['ratio']}" if vixd and vixd.get('ratio') else "")) if vixd else ""
        em = f"SPY expected range ±{exp_move:.1%}" if exp_move else ""
        stat = f"Status {reg['state']}: {reg['action']}" if reg else ""
        body = " | ".join(x for x in [stat, fut, vtxt, em] + [line(i) for i in inst if i["symbol"] in ("SPY", "QQQ")] if x)
        title = (f"{head} [{reg['state']}]: " if reg else f"{head}: ") + ", ".join(
            f"{i['symbol']} {i['trend']}" for i in inst if i["symbol"] in ("SPY", "QQQ"))
        briefs[slot] = dict(at=et.strftime("%H:%M"), title=title, body=body)
        pushes.append((title, body, "MARKET"))

    room = max(0, 14 - len(st["alerts"]))          # at most ~14 market rows a day
    for title, body, tk in pushes[:min(4, room)]:
        try:
            if remote:
                remote.alert(title[:160], body, tk, "high" if ("VIX" in title or "Big day" in title) else "normal", "market",
                             push=buzz(title))
        except Exception as e:  # noqa: BLE001
            log(f"pulse push failed: {e}")
        st["alerts"].append(dict(t=et.strftime("%H:%M"), title=title, body=body))
        log(f"pulse: {title}")
    st["alerts"] = st["alerts"][-40:]
    _save(sdir / "state.json", st)
    doc = dict(asOf=now.isoformat(timespec="minutes"), instruments=inst, vix=vixd, macro=macro, regime=reg,
               expectedMove=round(exp_move, 4) if exp_move else None, alerts=list(reversed(st["alerts"])), briefs=briefs,
               note="Levels: yesterday's range, 20/50/200-day averages, swing highs/lows and the 52-week high. "
                    "A push fires when a 5-minute close breaks one (once per level and direction per day).")
    if remote:
        remote.publish("pulse", doc)
    _save(sdir / "doc.json", doc)
    return doc
