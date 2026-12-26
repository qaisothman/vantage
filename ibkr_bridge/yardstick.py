"""SPY at the account's exposure: how much of the result is the market and how much is the trading.

The results chart already compares the account with "all the money in SPY". That comparison is wrong for an account
that is partly in cash: half invested, it should lose less than SPY in a fall. This module splits the
result:

    market part, day t = (beta-weighted dollars held at the close of day t-1) x SPY's return on day t
    trading part       = actual result (realized + open, after fees) - market part

Exposure per holding at each close, rebuilt from every real IBKR fill (.state/journal/fills.json):
  stocks / ETFs   shares x close x beta (greeks.beta_of; unknown = 1)
  options         contracts x 100 x Black-Scholes delta x underlying close x the underlying's beta. IV: VIX for
                  S&P funds (x1.2 Nasdaq, x1.3 Russell), else the stock's 20-day realized vol x 1.2 (0.2-1.5)
  holdings older than the fill log come from the live snapshot (held from the start)
Known limits, said on the page: trades opened and closed inside one day carry no exposure (their whole result
counts as trading), a missing close falls back to the last fill price, and option deltas are estimates.
Pure: build(); inputs() reads the files.
"""
from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .store import ET

INDEX_IV = {"SPY": 1.0, "SPX": 1.0, "XSP": 1.0, "VOO": 1.0, "IVV": 1.0, "SPYM": 1.0, "DIA": 0.95,
            "QQQ": 1.2, "QQQM": 1.2, "NDX": 1.2, "IWM": 1.3, "RUT": 1.3}
IV_FLOOR, IV_CAP, IV_DEFAULT = 0.20, 1.50, 0.50
SECS = ("STK", "OPT")


def _num(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) < 1e300 else None


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def _ny(t) -> date:
    dt = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ET).date()


def _key(acct, sec, sym, exp=None, k=None, right=None) -> tuple:
    sec = str(sec or "STK").upper()
    sym = str(sym or "").upper()
    if sec == "STK":
        return (str(acct or ""), "STK", sym, None, None, None)
    e = str(exp or "").replace("-", "") or None
    return (str(acct or ""), "OPT", sym, e, _num(k), str(right or "").upper()[:1] or None)


def _exp_date(e) -> date | None:
    try:
        return date(int(e[:4]), int(e[4:6]), int(e[6:8]))
    except (TypeError, ValueError, IndexError):
        return None


def _px(series: dict, d: str) -> float | None:
    """Close on d, else the last close before it."""
    if not series:
        return None
    if series.get(d):
        return float(series[d])
    before = [k for k in series if k < d and series.get(k)]
    return float(series[max(before)]) if before else None


def _rvol(series: dict, d: str, n: int = 20) -> float | None:
    ks = sorted(k for k in series if k <= d and series.get(k))[-(n + 1):]
    if len(ks) < 8:
        return None
    r = [math.log(series[ks[i]] / series[ks[i - 1]]) for i in range(1, len(ks)) if series[ks[i - 1]]]
    if len(r) < 6:
        return None
    m = sum(r) / len(r)
    return math.sqrt(sum((x - m) ** 2 for x in r) / (len(r) - 1) * 252)


def _iv(sym: str, d: str, closes: dict) -> float:
    if sym in INDEX_IV:
        vix = _px(closes.get("^VIX") or {}, d)
        if vix:
            return max(IV_FLOOR, min(IV_CAP, vix / 100 * INDEX_IV[sym]))
    rv = _rvol(closes.get(sym) or {}, d)
    return max(IV_FLOOR, min(IV_CAP, rv * 1.2)) if rv else IV_DEFAULT


def bs_price(S: float, K: float, T: float, iv: float, right: str) -> float:
    """Black-Scholes value per share (r = 0)."""
    if T <= 0 or iv <= 0 or S <= 0 or K <= 0:
        return max(S - K, 0.0) if right == "C" else max(K - S, 0.0)
    from .greeks import _N
    sq = iv * math.sqrt(T)
    d1 = (math.log(S / K) + 0.5 * iv * iv * T) / sq
    d2 = d1 - sq
    if right == "C":
        return S * _N(d1) - K * _N(d2)
    return K * _N(-d2) - S * _N(-d1)


def _leg_move(leg: tuple, r: float) -> float:
    """What SPY's move r does to one holding: its price moves by beta x r; an option is re-priced at the moved
    price with the same time left and the same IV (so theta and IV changes count as trading, and a cheap
    out-of-the-money option can't lose more than it's worth)."""
    kind, q, m, s, b, k, t, iv, right = leg
    s2 = max(s * (1 + b * r), 0.0)
    if kind == "S":
        return q * (s2 - s)
    return q * m * (bs_price(s2, k, t, iv, right) - bs_price(s, k, t, iv, right))


def _fmt(x: float) -> str:
    return f"{'+' if x >= 0 else '−'}${abs(x):,.0f}"


def build(fills: list[dict], snapshot: dict | None, closes: dict, spy: dict, today: date,
          betas: dict | None = None) -> dict:
    """Pure. fills = journal fills (only real STK/OPT used); snapshot = ibkr_live_snapshot.json (None = no
    pre-log holdings); closes = {SYM | '^VIX': {ISO day: close}} for the traded names; spy = SPY closes incl. today;
    -> {byDay {d: cumulative market part}, days [...], weeks [...], avgUsd, maxUsd, gaps, method}."""
    from .greeks import beta_of, bs_greeks
    betas = betas or {}
    real = [f for f in fills or [] if f.get("book") != "paper" and str(f.get("sec") or "").upper() in SECS
            and f.get("t") and _num(f.get("qty"))]
    if not real:
        return dict(byDay={}, days=[], weeks=[], avgUsd=None, gaps=[], method=METHOD)
    real.sort(key=lambda f: str(f["t"]))
    by_day: dict[str, list[dict]] = {}
    for f in real:
        by_day.setdefault(_ny(f["t"]).isoformat(), []).append(f)
    start = min(by_day)
    # holdings the fills don't explain (bought before the log) = held from the start
    net: dict[tuple, float] = {}
    mult: dict[tuple, float] = {}
    last_fill_px: dict[str, list[tuple[str, float]]] = {}
    for f in real:
        k = _key(f.get("acct"), f.get("sec"), f.get("sym"), f.get("exp"), f.get("k"), f.get("right"))
        q = float(f["qty"]) * (1 if str(f.get("side")).upper().startswith("B") else -1)
        net[k] = net.get(k, 0.0) + q
        mult[k] = _num(f.get("mult")) or (100.0 if k[1] == "OPT" else 1.0)
        if k[1] == "STK" and _num(f.get("px")):
            last_fill_px.setdefault(k[2], []).append((_ny(f["t"]).isoformat(), float(f["px"])))
    held: dict[tuple, float] = {}
    gaps: list[str] = []
    for p in (snapshot or {}).get("all_positions") or []:
        q = _num(p.get("qty"))
        if not q:
            continue
        sec = "OPT" if str(p.get("sec_type") or "STK").upper() == "OPT" else "STK"
        k = _key(p.get("account"), sec, p.get("symbol"), p.get("expiry"), p.get("strike"), p.get("right"))
        before = q - net.get(k, 0.0)
        if abs(before) > 1e-6:
            held[k] = before
            mult.setdefault(k, 100.0 if sec == "OPT" else 1.0)
            gaps.append(f"{k[2]}: {before:g} held before the fill log — counted from the start")
    days_out, cum, prev_legs, prev_d = [], 0.0, None, None
    spy_days = sorted(d for d in spy if d >= start and spy.get(d) and d <= today.isoformat())
    unpriced: set[str] = set()
    fill_days = sorted(by_day)
    fi = 0
    for d in spy_days:
        while fi < len(fill_days) and fill_days[fi] <= d:     # every fill up to and including this day's close
            for f in by_day[fill_days[fi]]:
                k = _key(f.get("acct"), f.get("sec"), f.get("sym"), f.get("exp"), f.get("k"), f.get("right"))
                q = float(f["qty"]) * (1 if str(f.get("side")).upper().startswith("B") else -1)
                held[k] = held.get(k, 0.0) + q
                if abs(held[k]) < 1e-9:
                    held.pop(k)
            fi += 1
        part = 0.0
        if prev_legs is not None and spy.get(prev_d):
            r = spy[d] / spy[prev_d] - 1
            part = sum(_leg_move(leg, r) for leg in prev_legs)
        cum += part
        # what was held at this close (moved by the NEXT day's SPY return); today's close may not exist yet
        legs, e = [], 0.0
        for k, q in held.items():
            sym = k[2]
            s = _px(closes.get(sym) or {}, d)
            if s is None and k[1] == "STK":
                fp = [px for dd, px in last_fill_px.get(sym, []) if dd <= d]
                s = fp[-1] if fp else None
            if s is None:
                unpriced.add(sym)
                continue
            b = beta_of(sym, betas)
            if k[1] == "STK":
                legs.append(("S", q, 1.0, s, b, None, None, None, None))
                e += q * s * b
                continue
            ed = _exp_date(k[3] or "")
            if not ed or not k[4] or k[5] not in ("C", "P"):
                unpriced.add(sym)
                continue
            dd = date.fromisoformat(d)
            if ed < dd:
                continue                                       # expired: no exposure after the expiry
            t_years = max((ed - dd).days + 0.25, 0.25) / 365
            iv = _iv(sym, d, closes)
            m = mult.get(k, 100.0)
            legs.append(("O", q, m, s, b, k[4], t_years, iv, k[5]))
            e += q * m * bs_greeks(s, k[4], t_years, iv, k[5])["delta"] * s * b
        days_out.append(dict(d=d, exposure=round(e, 2), market=round(part, 2), cum=round(cum, 2)))
        prev_legs, prev_d = legs, d
    for s in sorted(unpriced):
        gaps.append(f"{s}: no price on some days — left out of the exposure there")
    weeks: dict[str, dict] = {}
    for r in days_out:
        dd = date.fromisoformat(r["d"])
        wk = (dd - timedelta(days=dd.weekday())).isoformat()
        w = weeks.setdefault(wk, dict(week=wk, market=0.0, exp=[], spy=None))
        w["market"] += r["market"]
        w["exp"].append(r["exposure"])
    wk_rows = []
    for wk in sorted(weeks):
        w = weeks[wk]
        ds = [d for d in spy_days if wk <= d < (date.fromisoformat(wk) + timedelta(days=7)).isoformat()]
        before = [d for d in spy_days if d < wk]
        base = spy[before[-1]] if before else (spy[ds[0]] if ds else None)
        wk_rows.append(dict(week=wk, market=round(w["market"], 2),
                            avgExposure=round(sum(w["exp"]) / len(w["exp"]), 0) if w["exp"] else None,
                            spyPct=round(spy[ds[-1]] / base - 1, 4) if ds and base else None))
    exp_days = [r["exposure"] for r in days_out[:-1]] or [r["exposure"] for r in days_out]
    return dict(byDay={r["d"]: r["cum"] for r in days_out}, days=days_out, weeks=wk_rows,
                avgUsd=round(sum(exp_days) / len(exp_days), 0) if exp_days else None,
                maxUsd=round(max(exp_days), 0) if exp_days else None,
                gaps=gaps[:12], method=METHOD)


METHOD = ("Market part = what SPY's move each day did to what you held at the previous close: each holding moves by "
          "its beta x SPY's move, options re-priced at that price (same time left, same IV). Option decay, IV "
          "changes, stock-specific moves, timing and fees are the trading part. Trades opened and closed the same "
          "day carry no market part.")


def compare(actual_total: float | None, yard: dict, net_liq: float | None) -> dict:
    """The one-line answer: how much was the market, how much the trading."""
    if actual_total is None or not yard.get("byDay"):
        return {}
    market = list(yard["byDay"].values())[-1]
    trading = actual_total - market
    avg = yard.get("avgUsd")
    out = dict(actual=round(actual_total, 2), market=round(market, 2), trading=round(trading, 2), avgUsd=avg,
               avgPct=round(avg / net_liq, 3) if avg is not None and net_liq else None)
    held = f" (about ${avg:,.0f} held on average, beta-weighted)" if avg is not None else ""
    out["line"] = (f"SPY at your exposure{held}: {_fmt(market)} · your trading added {_fmt(trading)}"
                   if trading >= 0 else
                   f"SPY at your exposure{held}: {_fmt(market)} · your trading cost {_fmt(trading)[1:]} more")
    return out


def inputs(state, spy: dict, today: date, fills: list[dict] | None = None, snapshot: dict | None = None,
           allow_fetch: bool = True) -> dict:
    """Closes for every real traded name + VIX (corrisk's daily cache; a missing name is fetched at most once a
    day there). allow_fetch=False reads the cache only."""
    state = Path(state)
    if fills is None:
        j = _load(state / "journal" / "fills.json", {})
        fills = list(j.values()) if isinstance(j, dict) else list(j or [])
    if snapshot is None:
        snapshot = _load(state / "ibkr_live_snapshot.json", None)
    syms = sorted({str(f.get("sym") or "").upper() for f in fills
                   if f.get("book") != "paper" and str(f.get("sec") or "").upper() in SECS and f.get("sym")}
                  | {str(p.get("symbol") or "").upper() for p in (snapshot or {}).get("all_positions") or []})
    syms = [s for s in syms if s] + ["^VIX"]
    closes: dict = {}
    try:
        if allow_fetch:
            from .corrisk import closes as _closes
            closes = _closes(state, syms, today) or {}
        else:
            from .pnlbook import _local_closes
            closes = _local_closes(state)
    except Exception:  # noqa: BLE001
        closes = {}
    t = today.isoformat()
    closes = {s: {d: v for d, v in (ser or {}).items() if d < t} for s, ser in closes.items()}  # never an intraday bar
    from .greeks import _betas
    return dict(fills=fills, snapshot=snapshot, closes=closes, betas=_betas(state))
