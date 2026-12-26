"""24-hour watch: what happens while the US cash market is closed.

Sessions (New York time): overnight 20:00-04:00 · pre-market 04:00-09:30 · regular 09:30-16:00 ·
after-hours 16:00-20:00 · closed Fri 20:00 -> Sun 18:00 (US futures reopen Sunday 18:00).

What it watches (Yahoo, one batch call per run):
  board    US futures (ES/NQ/RTY/YM), Japan, Korea, Hong Kong, China, Taiwan, Europe (Stoxx 50, DAX, FTSE,
           CAC), US 10-year, dollar, USD/JPY, oil, gold, bitcoin, ether
  held     every real + paper stock/ETF position, priced pre/after market vs its regular close

Triggers (OvernightConfig): US futures vs the US cash close (watch / shock / severe); a Japan, Korea or Europe index
(shock); a held stock outside regular hours (shock / severe); bitcoin, USD/JPY and the US 10-year yield (watch).
Up-moves of the same size are info pushes only. One push per trigger per night, at most max_pushes a night.

What it does:
  - pushes (kind 'market', held positions 'guard') + bridge_docs 'global' (the app's Global board)
  - .state/overnight.json {level none|watch|shock|severe, why[], futures, night}
      read by the market status (regime.py: shock = SELLOFF outside the session, severe = CRASH), the crash
      protocol and the briefs
  - SEVERE only, outside regular hours: TRIM proposals for held leveraged ETFs and stocks already down >= held_severe:
    sell trim_fraction, limit TRIM_SLIP under the extended-hours price, outside_rth=True (the stop shrinks to the
    shares that stay). Paper is placed by the autopilot; real money follows the standing approvals or waits in Orders.
  - 08:30 ET pre-market brief push (futures, Asia, Europe, held movers)
"""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .accounts import LEVERAGED
from .files import write
from .store import ET

# symbol, name, region, group, (tz, open, close) or "24h"/"fx"/"futures"
BOARD = [
    ("ES=F", "S&P 500 futures", "US", "us", "futures"),
    ("NQ=F", "Nasdaq futures", "US", "us", "futures"),
    ("RTY=F", "Russell futures", "US", "us", "futures"),
    ("YM=F", "Dow futures", "US", "us", "futures"),
    ("^N225", "Nikkei 225", "Japan", "asia", ("Asia/Tokyo", time(9, 0), time(15, 30))),
    ("^KS11", "KOSPI", "Korea", "asia", ("Asia/Seoul", time(9, 0), time(15, 30))),
    ("^HSI", "Hang Seng", "Hong Kong", "asia", ("Asia/Hong_Kong", time(9, 30), time(16, 0))),
    ("000001.SS", "Shanghai", "China", "asia", ("Asia/Shanghai", time(9, 30), time(15, 0))),
    ("^TWII", "Taiwan", "Taiwan", "asia", ("Asia/Taipei", time(9, 0), time(13, 30))),
    ("^STOXX50E", "Euro Stoxx 50", "Europe", "europe", ("Europe/Berlin", time(9, 0), time(17, 30))),
    ("^GDAXI", "DAX", "Germany", "europe", ("Europe/Berlin", time(9, 0), time(17, 30))),
    ("^FTSE", "FTSE 100", "UK", "europe", ("Europe/London", time(8, 0), time(16, 30))),
    ("^FCHI", "CAC 40", "France", "europe", ("Europe/Paris", time(9, 0), time(17, 30))),
    ("^TNX", "US 10-year yield", "US", "rates", "futures"),
    ("DX-Y.NYB", "Dollar index", "US", "rates", "fx"),
    ("USDJPY=X", "USD/JPY", "FX", "rates", "fx"),
    ("CL=F", "Oil (WTI)", "Commodities", "commod", "futures"),
    ("GC=F", "Gold", "Commodities", "commod", "futures"),
    ("BTC-USD", "Bitcoin", "Crypto", "commod", "24h"),
    ("ETH-USD", "Ether", "Crypto", "commod", "24h"),
]
FUTURES = ["ES=F", "NQ=F"]
INDEX_SHOCK = ["^N225", "^KS11", "^STOXX50E", "^GDAXI", "^FTSE", "^FCHI"]
LEVELS = ["none", "watch", "shock", "severe"]
TRIM_SLIP = 0.005          # a trim's limit under the extended-hours price


# ------------------------------------------------------------------ sessions
def session(now: datetime) -> str:
    """closed | overnight | pre | regular | after (US equities, New York time)."""
    et = now.astimezone(ET)
    wd, t = et.weekday(), et.time()
    if wd == 5 or (wd == 6 and t < time(18, 0)) or (wd == 4 and t >= time(20, 0)):
        return "closed"
    from .mcal import is_trading_day, session_day, close_time, ext_end
    if wd != 6 and not is_trading_day(session_day(now)):
        return "closed"                         # a holiday: no overnight, pre, regular or after session
    if wd == 6 and not is_trading_day(et.date() + timedelta(days=1)):
        return "closed"                         # Sunday night before a Monday holiday
    if wd != 6 and is_trading_day(et):
        c, x = close_time(et.date()), ext_end(et.date())
        if c and c < time(16, 0) and t >= c:    # early close (13:00): after hours until 17:00, then quiet
            return "after" if t < x else "closed"
    if wd == 6:
        return "overnight"                      # Sunday evening: futures and Asia are trading
    if t < time(4, 0) or t >= time(20, 0):
        return "overnight"
    if t < time(9, 30):
        return "pre"
    if t < time(16, 0):
        return "regular"
    return "after"


def next_open_day(now: datetime) -> date:
    """The US session the current night leads into (today during pre/regular hours)."""
    et = now.astimezone(ET)
    d = et.date()
    if et.time() >= time(16, 0):
        d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def night_key(now: datetime) -> str:
    """One key per 'night' (16:00 -> next 09:30 open), so a trigger pushes once per night, not per session."""
    return next_open_day(now).isoformat()


def last_us_close(now: datetime) -> datetime:
    """The most recent 16:00 ET cash close strictly before now (weekends skipped)."""
    et = now.astimezone(ET)
    c = et.replace(hour=16, minute=0, second=0, microsecond=0)
    if c >= et:
        c -= timedelta(days=1)
    while c.weekday() >= 5:
        c -= timedelta(days=1)
    return c


def market_open(spec, now: datetime) -> bool:
    if spec == "24h":
        return True
    if spec == "fx":
        return session(now) != "closed"
    if spec == "futures":
        et = now.astimezone(ET)
        return session(now) != "closed" and not (et.weekday() < 5 and time(17, 0) <= et.time() < time(18, 0))
    tz, o, c = spec
    loc = now.astimezone(ZoneInfo(tz))
    return loc.weekday() < 5 and o <= loc.time() < c


# ------------------------------------------------------------------ pure numbers
def ref_before(bars: list[tuple[datetime, float]], cutoff: datetime) -> float | None:
    """Close of the last bar that ended at/before cutoff (bars are (start, close), 5/15/30-minute)."""
    best = None
    for ts, c in bars:
        if ts < cutoff:
            best = c
    return best


def pct(a, b):
    return (a / b - 1) if a and b else None


def board_rows(data: dict, now: datetime) -> list[dict]:
    """data[symbol] = {'bars': [(ts, close)], 'prev': prior daily close}. US futures are measured against the
    16:00 ET cash close (what a stock holder feels at the open); everything else against its own prior close."""
    cut = last_us_close(now)
    out = []
    for sym, name, region, group, spec in BOARD:
        d = data.get(sym) or {}
        bars = d.get("bars") or []
        if not bars:
            continue
        last = bars[-1][1]
        if sym in ("ES=F", "NQ=F", "RTY=F", "YM=F"):
            prev = ref_before(bars, cut) or d.get("prev")
        else:
            prev = d.get("prev")
        try:                         # did this market trade AFTER the last US close? (an Asian index's Friday fall,
            fresh = bars[-1][0] > cut  # printed before Friday's US session, must not hold the weekend at "shock")
        except TypeError:
            fresh = True
        row = dict(symbol=sym, name=name, region=region, group=group, last=round(last, 4), fresh=fresh,
                   open=market_open(spec, now), spark=[round(c, 4) for _, c in bars[-60::3]])
        if sym == "^TNX":
            row["chg"] = round(pct(last, prev) or 0, 4)
            row["bp"] = round((last - prev) * 100, 1) if prev else None     # ^TNX is the yield in percent
        else:
            row["chg"] = round(pct(last, prev), 4) if prev else None
        out.append(row)
    return out


def held_rows(positions: list[dict], ext: dict, now: datetime) -> list[dict]:
    """positions: [{symbol, qty, book, account?}] stock/ETF only; ext[symbol] = [(ts, close)] with pre/post bars."""
    cut = last_us_close(now) if session(now) != "after" else \
        now.astimezone(ET).replace(hour=16, minute=0, second=0, microsecond=0)
    out = []
    for p in positions:
        bars = ext.get(p["symbol"]) or []
        if not bars:
            continue
        close = ref_before(bars, cut)
        last = bars[-1][1]
        if not close or bars[-1][0] < cut:          # no print since the close
            continue
        out.append(dict(symbol=p["symbol"], book=p["book"], qty=p["qty"], account=p.get("account"),
                        close=round(close, 2), ext=round(last, 2), chg=round(last / close - 1, 4),
                        session=session(now)))
    return sorted(out, key=lambda r: r["chg"])


def assess(board: list[dict], held: list[dict], cfg) -> tuple[str, list[dict]]:
    """-> (level, triggers[{key, level, title, body, ticker, kind, priority}]). Pure."""
    by = {r["symbol"]: r for r in board}
    trig, level = [], "none"

    def bump(lv):
        nonlocal level
        if LEVELS.index(lv) > LEVELS.index(level):
            level = lv

    fut = [(s, by[s]["chg"]) for s in FUTURES if by.get(s) and by[s].get("chg") is not None]
    if fut:
        worst = min(c for _, c in fut)
        txt = ", ".join(f"{'ES' if s == 'ES=F' else 'NQ'} {c:+.1%}" for s, c in fut)
        for lv, th in (("severe", cfg.futures_severe), ("shock", cfg.futures_shock), ("watch", cfg.futures_watch)):
            if worst <= -th:
                bump(lv)
                trig.append(dict(key=f"fut-{lv}", level=lv, ticker="ES",
                                 title=f"US futures {'falling hard' if lv == 'severe' else 'down'}: {txt}",
                                 body=f"vs the US close. Status {lv.upper()}: " + {
                                     "watch": "heads-up only.",
                                     "shock": "new buys at half size until the open.",
                                     "severe": "leveraged ETFs and names in free fall get a trim order."}[lv],
                                 kind="market", priority="high" if lv != "watch" else "normal"))
                break
        best = max(c for _, c in fut)
        if best >= cfg.futures_shock:
            trig.append(dict(key="fut-up", level="none", ticker="ES", title=f"US futures up strongly: {txt}",
                             body="vs the US close — info only.", kind="market", priority="normal"))
    for s in INDEX_SHOCK:
        r = by.get(s)
        if r and r.get("chg") is not None and r["chg"] <= -cfg.index_shock and r.get("fresh", True):
            bump("shock")
            trig.append(dict(key=f"idx-{s}", level="shock", ticker=r["region"].upper()[:6],
                             title=f"{r['name']} {r['chg']:+.1%}",
                             body=f"{r['region']} is selling off — expect pressure on the US open.",
                             kind="market", priority="high"))
    r = by.get("BTC-USD")
    if r and r.get("chg") is not None and r["chg"] <= -cfg.btc_drop:
        bump("watch")
        trig.append(dict(key="btc", level="watch", ticker="BTC", title=f"Bitcoin {r['chg']:+.1%}",
                         body="Crypto is selling off — crypto funds open lower.", kind="market", priority="normal"))
    r = by.get("USDJPY=X")
    if r and r.get("chg") is not None and abs(r["chg"]) >= cfg.usdjpy_move:
        bump("watch")
        trig.append(dict(key="jpy", level="watch", ticker="USDJPY", title=f"USD/JPY {r['chg']:+.1%}",
                         body="Big yen move — carry-trade unwinds hit risk assets fast.", kind="market", priority="high"))
    r = by.get("^TNX")
    if r and r.get("bp") is not None and r["bp"] >= cfg.yield_jump_bp:
        bump("watch")
        trig.append(dict(key="tnx", level="watch", ticker="TNX",
                         title=f"US 10-year yield +{r['bp']:.0f}bp to {r['last']:.2f}%",
                         body="Rates jumping — pressure on growth stocks.", kind="market", priority="normal"))
    for h in held:
        when = {"pre": "pre-market", "after": "after hours"}.get(h["session"], "overnight")
        if h["chg"] <= -cfg.held_severe:
            lv = "severe"
        elif h["chg"] <= -cfg.held_shock:
            lv = "shock"
        elif h["chg"] >= cfg.held_shock:
            trig.append(dict(key=f"held-up-{h['symbol']}" + ("" if h.get("book") == "live" else f"-{h.get('book')}"),
                             level="none", ticker=h["symbol"],
                             title=f"{h['symbol']} {h['chg']:+.1%} {when}",
                             body=f"{h['ext']:.2f} vs the {h['close']:.2f} close ({h['book']}).",
                             kind="guard", priority="normal"))
            continue
        else:
            continue
        trig.append(dict(key=f"held-{lv}-{h['symbol']}" + ("" if h.get("book") == "live" else f"-{h.get('book')}"),
                         level=lv, ticker=h["symbol"],
                         title=f"{h['symbol']} {h['chg']:+.1%} {when}",
                         body=f"{h['ext']:.2f} vs the {h['close']:.2f} close ({h['book']})."
                              + (" Trim order ready to tap." if lv == "severe" else
                                 " Its stop order works from 09:30; until then the system watches its emergency line."),
                         kind="guard", priority="high"))
    return level, trig


def trims(held: list[dict], level: str, cfg, sess: str, core: set[str] | None = None) -> list[dict]:
    """Outside regular hours: trim_fraction of each stock already down >= held_severe, and on a SEVERE night of each
    leveraged ETF held."""
    if level != "severe" and not any(h["chg"] <= -cfg.held_severe for h in held):
        return []
    if sess not in ("pre", "after", "overnight"):
        return []
    from .crash import INVERSE                     # short / volatility funds gain in a fall
    core = core or set()
    out = []
    for h in held:
        if h["symbol"] in core or h["qty"] <= 0:
            continue
        lev = h["symbol"] in LEVERAGED - INVERSE and level == "severe"
        crash = h["chg"] <= -cfg.held_severe
        if not (lev or crash):
            continue
        q = max(1, int(h["qty"] * cfg.trim_fraction))
        keep = int(h["qty"]) - q
        it = dict(type="stock_sell", symbol=h["symbol"], qty=q, limit=round(h["ext"] * (1 - TRIM_SLIP), 2),
                  outside_rth=True, keep_qty=keep, overnight=sess == "overnight",
                  rationale=(f"OVERNIGHT TRIM: {h['symbol']} {h['chg']:+.1%} "
                             f"{'pre-market' if sess == 'pre' else 'after hours'}"
                             + (" — leveraged ETF on a severe futures sell-off" if lev else " — severe drop")
                             + f". Sell {q}, keep {keep}."),
                  meta={"rule": "overnight_trim", "ext_price": h["ext"], "close": h["close"]})
        if h["book"] == "live":
            it.update(account="live", purpose="sleeve")
            if h.get("account"):
                it["ibkr_account"] = h["account"]
        out.append(it)
    return out


# ------------------------------------------------------------------ state
def _path(state_dir) -> Path:
    return Path(state_dir) / "overnight.json"


def load(state_dir) -> dict:
    p = _path(state_dir)
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except Exception:  # noqa: BLE001
        return {}


def level(state_dir) -> str:
    return load(state_dir).get("level") or "none"


def context(state_dir, now: datetime | None = None) -> dict | None:
    """Small block for the regime doc / briefs: {level, futures, why, session, text}."""
    st = load(state_dir)
    if not st:
        return None
    if now is not None and st.get("night") != night_key(now):
        return None
    fut = st.get("futures")
    text = None
    if fut is not None and abs(fut) >= 0.003:
        text = f"Futures {fut:+.1%} overnight"
    if st.get("level") in ("shock", "severe"):
        text = (text + " · " if text else "") + f"overnight {st['level']}"
    return dict(level=st.get("level"), futures=fut, why=st.get("why") or [], text=text)


def brief(board: list[dict], held: list[dict]) -> tuple[str, str]:
    by = {r["symbol"]: r for r in board}

    def f(s, n):
        r = by.get(s)
        return f"{n} {r['chg']:+.1%}" if r and r.get("chg") is not None else None
    fut = " ".join(x for x in (f("ES=F", "ES"), f("NQ=F", "NQ")) if x)
    asia = ", ".join(x for x in (f("^N225", "Japan"), f("^KS11", "Korea"), f("^HSI", "HK")) if x)
    eu = ", ".join(x for x in (f("^STOXX50E", "Europe"), f("^GDAXI", "DAX"), f("^FTSE", "FTSE")) if x)
    movers = ", ".join(f"{h['symbol']} {h['chg']:+.1%}" for h in sorted(held, key=lambda h: -abs(h["chg"]))[:4]
                       if abs(h["chg"]) >= 0.01)
    title = f"Overnight: {fut or 'futures n/a'}"
    body = " | ".join(x for x in (f"Asia: {asia}" if asia else "", f"Europe: {eu}" if eu else "",
                                  " ".join(x for x in (f("BTC-USD", "BTC"), f("CL=F", "Oil"), f("USDJPY=X", "USD/JPY"))
                                           if x),
                                  f"Your movers: {movers}" if movers else "") if x)
    return title, body


# ------------------------------------------------------------------ data (Yahoo)
def _frames(symbols: list[str], period: str, interval: str, prepost: bool) -> dict:
    import yfinance as yf
    if not symbols:
        return {}
    df = yf.download(symbols, period=period, interval=interval, group_by="ticker", threads=6, progress=False,
                     auto_adjust=False, prepost=prepost)
    out = {}
    for s in symbols:
        try:
            x = (df[s] if (len(symbols) > 1 or getattr(df.columns, "nlevels", 1) > 1) else df).dropna()
        except Exception:  # noqa: BLE001
            continue
        if len(x):
            out[s] = x
    return out


def fetch_board(now: datetime) -> dict:
    syms = [b[0] for b in BOARD]
    intra = _frames(syms, "5d", "15m", True)
    daily = _frames(syms, "10d", "1d", False)
    out = {}
    for s in syms:
        x = intra.get(s)
        if x is None:
            continue
        bars = [(ts.to_pydatetime(), float(c)) for ts, c in zip(x.index, x["Close"])]
        prev = None
        d = daily.get(s)
        if d is not None and len(d):
            last_day = x.index[-1].date()                      # exchange-local date of the last print
            past = [float(c) for ts, c in zip(d.index, d["Close"]) if ts.date() < last_day]
            prev = past[-1] if past else None
        out[s] = dict(bars=bars, prev=prev)
    return out


def fetch_ext(symbols: list[str]) -> dict:
    out = {}
    for s, x in _frames(sorted(set(symbols)), "2d", "5m", True).items():
        out[s] = [(ts.to_pydatetime(), float(c)) for ts, c in zip(x.index, x["Close"])]
    return out


def positions(state_dir) -> list[dict]:
    """Stock/ETF positions held (paper + every real account), from the snapshots the watcher keeps."""
    sd = Path(state_dir)
    out = []
    try:
        paper = json.loads((sd / "ibkr_snapshot.json").read_text())["account"]["positions"]
    except Exception:  # noqa: BLE001
        paper = []
    try:
        ls = json.loads((sd / "ibkr_live_snapshot.json").read_text())
        live = ls.get("all_positions") or (ls.get("account") or {}).get("positions") or []
    except Exception:  # noqa: BLE001
        live = []
    for book, pos in (("paper", paper), ("live", live)):
        for p in pos:
            if p.get("sec_type") == "STK" and float(p.get("qty") or 0) >= 1:     # whole shares only (order API)
                out.append(dict(symbol=p["symbol"], qty=int(p["qty"]), book=book, account=p.get("account")))
    return out


# ------------------------------------------------------------------ run
def run(bridge, remote, now: datetime, alert: bool = True, log=print) -> dict:
    cfg = bridge.cfg.overnight
    sd = bridge.cfg.state_path
    sess = session(now)
    et = now.astimezone(ET)
    st = load(sd)
    key = night_key(now)
    if st.get("night") != key and sess != "regular":
        st = dict(night=key, level="none", why=[], sent=[], pushes=0, alerts=[], futures=None)
    data = fetch_board(now) if sess != "closed" else {}
    board = board_rows(data, now)
    held = []
    pos = positions(sd) if sess in ("pre", "after", "overnight") else []
    if pos:
        try:
            held = held_rows(pos, fetch_ext([p["symbol"] for p in pos]), now)
        except Exception as e:  # noqa: BLE001
            log(f"overnight: held prices skipped ({e})")
    made = []
    if sess in ("overnight", "pre", "after") and st.get("night") == key:
        lv, trig = assess(board, held, cfg)
        by = {r["symbol"]: r for r in board}
        fut = [by[s]["chg"] for s in FUTURES if by.get(s) and by[s].get("chg") is not None]
        st["futures"] = min(fut) if fut else st.get("futures")
        if LEVELS.index(lv) >= LEVELS.index(st.get("level") or "none"):       # the night's worst level sticks
            if lv != st.get("level"):
                st["since"] = now.isoformat(timespec="minutes")
            st["level"] = lv
            st["why"] = [t["title"] for t in trig if t["level"] == lv][:4] or st.get("why", [])
        sent = set(st.get("sent") or [])
        for t in trig:
            paper = t["key"].endswith("-paper")      # paper copies never use the night's cap
            if t["key"] in sent or (not paper and st.get("pushes", 0) >= cfg.max_pushes):
                continue
            sent.add(t["key"])
            if not paper:
                st["pushes"] = st.get("pushes", 0) + 1
            st.setdefault("alerts", []).append(dict(t=et.strftime("%a %H:%M"), title=t["title"], body=t["body"],
                                                     level=t["level"]))
            if alert and remote is not None:
                try:
                    # ring only for US futures shock/severe, anything severe, or a real holding; the rest (Asia,
                    # Europe, BTC, yen, 'watch') is in the 08:30 overnight brief
                    ring = t["level"] == "severe" or (t["key"].startswith("fut-") and t["level"] == "shock") \
                        or not t["key"].startswith(("fut", "idx-", "btc", "jpy", "tnx"))
                    if paper:                          # the inbox only: no ring, not Claude's dispatcher
                        remote.alert(t["title"][:160], t["body"], t["ticker"], t["priority"], t["kind"],
                                     book="paper", push=False, route=False)
                    else:
                        remote.alert(t["title"][:160], t["body"], t["ticker"], t["priority"], t["kind"], push=ring)
                except Exception as e:  # noqa: BLE001
                    log(f"overnight push failed: {e}")
            log(f"overnight: {t['title']}")
        st["sent"] = sorted(sent)
        # severe: trim what can trade outside regular hours (once per symbol per night)
        done = set(st.get("trimmed") or [])
        try:                                 # the owner's own fresh buys (last 20 h) keep their stop, no trim (room.py)
            from .room import fresh_manual
            mine = fresh_manual(Path(bridge.cfg.state_path), now)
        except Exception:  # noqa: BLE001
            mine = set()
        from .sysctl import module_on as _mod_on
        trim_on = _mod_on(Path(bridge.cfg.state_path), "overnight_trim")   # Controls screen switch
        for it in (trims(held, st["level"], cfg, sess, core={s.upper() for s in bridge.cfg.live.long_term_funds})
                   if trim_on else []):
            k = f"{'live' if it.get('account') == 'live' else 'paper'}:{it['symbol']}"
            if k in done or (it.get("account") == "live" and it["symbol"] in mine):
                continue
            try:
                p = bridge.propose(it, now=now)
                made.append(p)
                done.add(k)
                log(f"overnight trim {k} -> {p['status']}")
            except Exception as e:  # noqa: BLE001 — gateway down: the push already went out
                log(f"overnight trim {k} not prepared: {e!r}")
        st["trimmed"] = sorted(done)
        # 08:30 pre-market brief
        if sess == "pre" and et.time() >= time(8, 30) and not st.get("briefed"):
            title, body = brief(board, held)
            st["briefed"] = et.strftime("%H:%M")
            st.setdefault("alerts", []).append(dict(t=et.strftime("%a %H:%M"), title=title, body=body, level="none"))
            if alert and remote is not None:
                try:
                    remote.alert(title, body, "MARKET", "normal", "brief")
                except Exception as e:  # noqa: BLE001
                    log(f"overnight brief push failed: {e}")
    st["at"] = now.isoformat(timespec="minutes")
    write(_path(sd), json.dumps(st, indent=1, default=str))
    if sess in ("overnight", "pre", "after"):          # crash protocol around the clock (crash.py)
        try:
            from .crash import run as crash_run
            crash_run(bridge, remote, now, log=log)
        except Exception as e:  # noqa: BLE001
            log(f"crash protocol skipped: {e!r}")
    if sess == "overnight":                            # stops don't work 20:00-04:00 (gapguard.py)
        try:
            from .gapguard import night
            night(bridge, remote, now, log=log)
        except Exception as e:  # noqa: BLE001
            log(f"night stops skipped: {e!r}")
    doc = dict(asOf=now.isoformat(timespec="minutes"), session=sess, board=board,
               held=[{k: h[k] for k in ("symbol", "book", "close", "ext", "chg", "session")} for h in held],
               level=st.get("level") or "none", why=st.get("why") or [], futures=st.get("futures"),
               alerts=list(reversed(st.get("alerts") or []))[:20], night=st.get("night"),
               trims=[dict(symbol=p["intent"]["symbol"], qty=p["intent"]["qty"], status=p["status"]) for p in made])
    if remote is not None:
        try:
            remote.publish("global", doc)
        except Exception as e:  # noqa: BLE001
            log(f"overnight publish failed: {e}")
    if made and remote is not None:
        try:
            from .remote import push
            push(bridge, remote, now)
        except Exception as e:  # noqa: BLE001
            log(f"overnight proposals push failed: {e}")
    return doc
