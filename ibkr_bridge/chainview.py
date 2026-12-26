"""Option chains for the app. IBKR bills market data per login, and the server's login holds the subscription, so the
server reads the requested chain and the app shows it: one expiry at a time, strikes around the price, bid / ask /
last / IV / delta / volume / open interest for calls and puts, plus the list of expiries to pick from.

App -> bridge_requests kind 'chain' (symbol, note = expiry YYYYMMDD or '') -> live.process_requests starts
`python -m ibkr_bridge chain SYM [--expiry X] --rid ID` (own process: an IBKR read takes seconds and must not
block the watcher) -> .state/options/chains.json (last 12) -> bridge_docs 'chains' -> request done.
One IBKR options reader at a time (ibkr_lock); Yahoo (delayed, flagged) when IBKR can't answer.
"""
from __future__ import annotations

import fcntl
import json
import math
import time
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

from .ibkr_data import pick_strikes
from .store import ET

CLIENT_ID = 41
BAND = 0.20
MAX_STRIKES = 30
KEEP = 12
WAIT = 4.0                  # seconds until a batch of contracts has its prices
MAX_LINES = 90              # IBKR streams about 100 lines at once on a normal account
STREAM_FRESH_S = 300        # a quotes file older than this: the price stream holds no lines


def _ok(x) -> bool:
    return x is not None and x == x and not (isinstance(x, float) and math.isinf(x))


def _f(x, n=2):
    return round(float(x), n) if _ok(x) and float(x) >= 0 else None


def _d(e: str) -> date:
    return date(int(e[:4]), int(e[4:6]), int(e[6:8]))


@contextmanager
def ibkr_lock(state: Path, wait: float = 60):
    """One options reader at a time, across processes. Yields False when the lock is still held after `wait` seconds."""
    p = Path(state) / "options" / "ibkr.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    end = time.time() + wait
    with open(p, "w") as f:
        got = False
        while not got:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
            except OSError:
                if time.time() >= end:
                    break
                time.sleep(1)
        try:
            yield got
        finally:
            if got:
                fcntl.flock(f, fcntl.LOCK_UN)


def batch_size(state: Path) -> int:
    """How many contracts to ask for at once: the lines that the price stream leaves free."""
    try:
        d = json.loads((Path(state) / "stream" / "quotes.json").read_text())
        streamed = len(d.get("quotes") or {}) if time.time() - float(d.get("ts") or 0) < STREAM_FRESH_S else 0
    except (OSError, ValueError):
        streamed = 0
    return max(20, MAX_LINES - streamed)


def default_expiry(exps: list[str], today: date) -> str:
    """The first expiry at least a week out (the nearest one is almost gone); else the nearest."""
    later = [e for e in exps if (_d(e) - today).days >= 7]
    return later[0] if later else exps[0]


def greeks(px: float, k: float, T: float, right: str, iv: float | None, delta: float | None, mid: float | None):
    from .optmath import delta as bs_delta, solve_iv
    if iv is None and mid:
        try:
            iv = solve_iv(mid, px, k, T, right)
        except Exception:  # noqa: BLE001
            iv = None
    if delta is None and iv:
        try:
            delta = bs_delta(px, k, T, iv, right)
        except Exception:  # noqa: BLE001
            delta = None
    return (round(iv, 4) if iv else None), (round(delta, 3) if delta is not None else None)


def shape(sym: str, px: float, expiry: str, exps: list[str], legs: list[dict], source: str, today: date) -> dict:
    """legs [{strike, right, bid, ask, last, iv, delta, oi, volume}] -> rows by strike with call + put side."""
    T = max(1, (_d(expiry) - today).days) / 365
    by: dict = {}
    for l_ in legs:
        mid = (l_["bid"] + l_["ask"]) / 2 if l_.get("bid") and l_.get("ask") else (l_.get("last") or None)
        iv, de = greeks(px, l_["strike"], T, l_["right"], l_.get("iv"), l_.get("delta"), mid)
        by.setdefault(l_["strike"], {})["call" if l_["right"] == "C" else "put"] = dict(
            bid=l_.get("bid"), ask=l_.get("ask"), last=l_.get("last"), mid=_f(mid),
            iv=iv, delta=de, oi=l_.get("oi"), volume=l_.get("volume"))
    rows = [dict(strike=k, call=v.get("call"), put=v.get("put")) for k, v in sorted(by.items())]
    atm = min(by, key=lambda k: abs(k - px)) if by else None
    straddle = None
    if atm is not None:
        c, p = (by[atm].get("call") or {}).get("mid"), (by[atm].get("put") or {}).get("mid")
        straddle = round((c + p) / px, 4) if c and p else None
    return dict(symbol=sym, price=round(px, 2), expiry=expiry, dte=(_d(expiry) - today).days,
                expirations=[e for e in exps if (_d(e) - today).days <= 400][:40], rows=rows, atm=atm,
                impliedMove=straddle, source=source, asOf=datetime.now(ET).isoformat(timespec="seconds"))


def read_ibkr(cfg, sym: str, expiry: str | None, today: date, batch: int = 80) -> dict:
    from ib_async import Option
    from . import ibkr_data as idt
    ib = idt.connect(cfg, client_id=CLIENT_ID)
    try:
        und = idt.underlying(ib, sym)
        px = idt.spot(ib, und)
        if not px:
            raise RuntimeError("no price")
        params = ib.reqSecDefOptParams(und.symbol, "", und.secType, und.conId)
        want_tc = "SPXW" if sym == "SPX" else sym
        p = [x for x in params if x.tradingClass == want_tc and x.exchange == "SMART"] or \
            [x for x in params if x.exchange == "SMART"] or params
        if not p:
            raise RuntimeError("no listed options")
        p = max(p, key=lambda x: len(x.expirations))
        exps = sorted(e for e in p.expirations if _d(e) >= today)
        e = expiry if expiry in exps else default_expiry(exps, today)
        ks = pick_strikes(sorted(p.strikes), px, BAND, MAX_STRIKES)
        cons = [Option(und.symbol, e, k, r, "SMART", tradingClass=p.tradingClass) for k in ks for r in "CP"]
        q = [c for c in ib.qualifyContracts(*cons) if c is not None and getattr(c, "conId", 0)]
        legs = []
        for i in range(0, len(q), batch):
            b = q[i:i + batch]
            tk = [ib.reqMktData(c, "100,101,106", False, False) for c in b]
            ib.sleep(WAIT)
            for c, t in zip(b, tk):
                g = t.modelGreeks
                oi = t.callOpenInterest if c.right == "C" else t.putOpenInterest
                legs.append(dict(strike=float(c.strike), right=c.right[:1], bid=_f(t.bid), ask=_f(t.ask), last=_f(t.last),
                                 iv=float(g.impliedVol) if g and _ok(g.impliedVol) else None,
                                 delta=float(g.delta) if g and _ok(g.delta) else None,
                                 oi=int(oi) if _ok(oi) else None, volume=int(t.volume) if _ok(t.volume) else None))
                ib.cancelMktData(c)
        return shape(sym, px, e, exps, legs, "IBKR live", today)
    finally:
        ib.disconnect()


def read_yahoo(sym: str, expiry: str | None, today: date) -> dict:
    import yfinance as yf
    tk = yf.Ticker("^SPX" if sym == "SPX" else sym)
    exps = [e.replace("-", "") for e in (tk.options or [])]
    if not exps:
        raise RuntimeError("no listed options")
    e = expiry if expiry in exps else default_expiry(exps, today)
    h = tk.history(period="5d")["Close"].dropna()
    px = float(h.iloc[-1])
    ch = tk.option_chain(f"{e[:4]}-{e[4:6]}-{e[6:]}")
    allk = sorted(set(ch.calls.strike) | set(ch.puts.strike))
    keep = set(pick_strikes(allk, px, BAND, MAX_STRIKES))
    legs = []
    for r_, df in (("C", ch.calls), ("P", ch.puts)):
        for x in df.itertuples():
            if float(x.strike) not in keep:
                continue
            iv = _f(x.impliedVolatility)
            legs.append(dict(strike=float(x.strike), right=r_, bid=_f(x.bid), ask=_f(x.ask), last=_f(x.lastPrice),
                             iv=iv if _ok(iv) and iv > 0.01 else None,
                             delta=None, oi=int(x.openInterest) if _ok(x.openInterest) else None,
                             volume=int(x.volume) if _ok(x.volume) else None))
    return shape(sym, px, e, exps, legs, "Yahoo (delayed ~15 min — IBKR didn't answer)", today)


def read(cfg, sym: str, expiry: str | None = None, log=print) -> dict:
    sym = sym.upper().strip()
    if not sym or len(sym) > 10 or not sym.replace("-", "").replace(".", "").isalnum():
        raise ValueError(f"'{sym}' isn't a ticker")
    expiry = (expiry or "").replace("-", "").strip() or None
    today = datetime.now(ET).date()
    state = Path(cfg.state_path)
    doc = None
    try:
        with ibkr_lock(state, wait=60) as got:
            if got:
                doc = read_ibkr(cfg, sym, expiry, today, batch_size(state))
            else:
                log(f"chain {sym}: IBKR busy — Yahoo")
    except Exception as e:  # noqa: BLE001
        log(f"chain {sym}: IBKR failed ({e}) — Yahoo")
    if doc is None or not doc.get("rows"):
        doc = read_yahoo(sym, expiry, today)
    return doc


def save(state: Path, doc: dict, remote=None) -> dict:
    p = Path(state) / "options" / "chains.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        all_ = json.loads(p.read_text()) if p.exists() else {}
    except Exception:  # noqa: BLE001
        all_ = {}
    all_[doc["symbol"]] = doc
    all_ = dict(sorted(all_.items(), key=lambda kv: kv[1].get("asOf", ""))[-KEEP:])
    p.write_text(json.dumps(all_, default=str))
    out = {"asOf": doc["asOf"], "chains": list(all_.values())}
    if remote is not None:
        remote.publish("chains", out)
    return out


def summary(doc: dict) -> str:
    src = "live" if doc["source"].startswith("IBKR") else "delayed"
    return (f"{doc['symbol']} {doc['price']} · {doc['expiry'][4:6]}/{doc['expiry'][6:]} ({doc['dte']}d) · "
            f"{len(doc['rows'])} strikes · {src}")
