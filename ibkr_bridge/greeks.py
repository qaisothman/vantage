"""Book Greeks: one view of the whole REAL book's exposure to price, volatility and time.

For every real position (snapshot) priced on the IBKR stream (Yahoo / IBKR mark as fallback):
  stocks / ETFs   delta $ = shares x price; SPY-equivalent = x beta (leveraged ETFs = their leverage; bond and
                  gold ETFs 0; unknown = 1)
  options         IV solved from the option price, then Black-Scholes delta, gamma, vega, theta per contract
                  x100
Totals:
  spyDelta        dollars that move like SPY (a 1% SPY move ≈ 1% of this)
  perSpyPct       $ P&L for a 1% SPY move (delta + half gamma, beta-weighted)
  vega            $ per 1 volatility point (options only)
  theta           $ per calendar day (options only; negative = the book pays time)
  gammaPct        change of the spy-delta $ for a 1% move (options)
Pure numbers, no orders. Read by Claude (agent get_greeks, ai.market `bookGreeks`) and published inside the
'heat' doc (field `greeks`).
"""
from __future__ import annotations

import json
import math
import time as _time
from datetime import date, datetime, timezone
from pathlib import Path

# what the fund does for a 1% move of its index
LEVERAGE = {"SSO": 2, "QLD": 2, "USD": 2, "UPRO": 3, "TQQQ": 3, "TNA": 3, "SPXL": 3, "UDOW": 3, "SOXL": 3, "TECL": 3,
            "SQQQ": -3, "SPXU": -3, "SDS": -2, "QID": -2, "TZA": -3, "PSQ": -1, "SH": -1}
ZERO_BETA = {"BIL", "SHV", "BND", "AGG", "GLD", "IAU"}


def _N(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _n(x):
    return math.exp(-0.5 * x * x) / math.sqrt(2 * math.pi)


def bs_greeks(S: float, K: float, T: float, iv: float, right: str) -> dict:
    """Per share: delta, gamma, vega (per 1 vol point), theta (per calendar day). (pure, r = 0)"""
    if T <= 0 or iv <= 0 or S <= 0 or K <= 0:
        itm = (S > K) if right == "C" else (S < K)
        return dict(delta=(1.0 if right == "C" else -1.0) if itm else 0.0, gamma=0.0, vega=0.0, theta=0.0)
    sq = iv * math.sqrt(T)
    d1 = (math.log(S / K) + 0.5 * iv * iv * T) / sq
    delta = _N(d1) if right == "C" else _N(d1) - 1
    gamma = _n(d1) / (S * sq)
    vega = S * _n(d1) * math.sqrt(T) / 100
    theta = -(S * _n(d1) * iv) / (2 * math.sqrt(T)) / 365
    return dict(delta=delta, gamma=gamma, vega=vega, theta=theta)


def _load(p, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def _betas(state: Path) -> dict:
    out = {}
    deep = _load(state / "fundamentals" / "deep.json", {})
    for s, v in (deep.items() if isinstance(deep, dict) else []):
        b = (v or {}).get("beta") if isinstance(v, dict) else None
        if b:
            out[str(s).upper()] = float(b)
    return out


def beta_of(sym: str, betas: dict) -> float:
    s = str(sym).upper()
    if s in LEVERAGE:
        return float(LEVERAGE[s])
    if s in ZERO_BETA:
        return 0.0
    b = betas.get(s)
    return max(-1.0, min(3.0, float(b))) if b else 1.0


def compute(state, snap: dict | None = None, quotes: dict | None = None, today: date | None = None) -> dict:
    state = Path(state)
    snap = snap if snap is not None else _load(state / "ibkr_live_snapshot.json", {})
    if quotes is None:
        q = _load(state / "stream" / "quotes.json", {})
        quotes = {str(k).upper(): v for k, v in (q.get("quotes") or {}).items()} \
            if _time.time() - float(q.get("ts") or 0) < 900 else {}
    today = today or date.today()
    betas = _betas(state)
    rows, tot = [], dict(spyDelta=0.0, perSpyPct=0.0, vega=0.0, theta=0.0, gammaPct=0.0)
    under_px = {}
    for p in snap.get("all_positions") or []:
        if str(p.get("sec_type") or "STK") == "STK" and float(p.get("qty") or 0):
            s = str(p.get("symbol", "")).upper()
            under_px[s] = float((quotes.get(s) or {}).get("last") or p.get("market_price") or p.get("avg_cost") or 0)
    for p in snap.get("all_positions") or []:
        qty = float(p.get("qty") or 0)
        if not qty:
            continue
        sym = str(p.get("symbol", "")).upper()
        b = beta_of(sym, betas)
        if str(p.get("sec_type") or "STK") == "STK":
            px = under_px.get(sym) or 0.0
            d = qty * px
            rows.append(dict(symbol=sym, kind="stock", qty=qty, price=round(px, 2), deltaUsd=round(d, 0),
                             spyDeltaUsd=round(d * b, 0), beta=round(b, 2)))
            tot["spyDelta"] += d * b
            tot["perSpyPct"] += d * b * 0.01
            continue
        if str(p.get("sec_type")) != "OPT" or not p.get("expiry") or not p.get("strike"):
            continue
        r = str(p.get("right") or "").upper()[:1]
        K = float(p["strike"])
        try:
            T = max(0.0, (datetime.strptime(str(p["expiry"]), "%Y%m%d").date() - today).days) / 365
        except ValueError:
            continue
        key = f"{sym} {p['expiry']} {K:g}{r}"
        oq = quotes.get(key.upper()) or {}
        opx = float(oq.get("mid") or oq.get("last") or p.get("market_price") or 0)
        S = under_px.get(sym) or float((quotes.get(sym) or {}).get("last") or 0)
        if not S:
            rows.append(dict(symbol=key, kind="option", qty=qty, note="no underlying price"))
            continue
        from .optmath import solve_iv
        iv = solve_iv(opx, S, K, max(T, 1 / 365), r) if opx > 0 else None
        g = bs_greeks(S, K, max(T, 1 / 365), iv or 0.0, r)
        m = qty * 100
        d_usd = g["delta"] * S * m
        gam = 0.5 * g["gamma"] * (0.01 * S) ** 2 * m              # $ from gamma on a 1% move
        rows.append(dict(symbol=key, kind="option", qty=qty, price=round(opx, 2), iv=round(iv, 3) if iv else None,
                         delta=round(g["delta"], 3), deltaUsd=round(d_usd, 0), spyDeltaUsd=round(d_usd * b, 0),
                         vega=round(g["vega"] * m, 1), theta=round(g["theta"] * m, 1)))
        tot["spyDelta"] += d_usd * b
        tot["perSpyPct"] += (d_usd * 0.01 + gam) * b
        tot["vega"] += g["vega"] * m
        tot["theta"] += g["theta"] * m
        tot["gammaPct"] += g["gamma"] * (0.01 * S) * S * m * b
    nl = 0.0
    try:
        nl = float((snap.get("account") or {}).get("net_liq") or 0) or sum(
            float(a.get("net_liq") or a.get("netLiq") or 0) for a in snap.get("accounts") or [])
    except Exception:  # noqa: BLE001
        nl = 0.0
    tot = {k: round(v, 0 if k in ("spyDelta", "perSpyPct", "gammaPct") else 1) for k, v in tot.items()}
    line = (f"Book moves like ${tot['spyDelta']:,.0f} of SPY ({tot['spyDelta'] / nl:.0%} of the account)" if nl else
            f"Book moves like ${tot['spyDelta']:,.0f} of SPY") + \
        f" · a 1% SPY move ≈ ${tot['perSpyPct']:+,.0f}" + \
        (f" · options: vega ${tot['vega']:+,.0f}/vol pt, theta ${tot['theta']:+,.0f}/day"
         if tot["vega"] or tot["theta"] else "")
    return dict(at=datetime.now(timezone.utc).isoformat(timespec="seconds"), totals=tot, netLiq=nl or None,
                line=line, rows=sorted(rows, key=lambda r: -abs(r.get("spyDeltaUsd") or 0)))
