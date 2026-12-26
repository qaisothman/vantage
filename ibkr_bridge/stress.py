"""The whole-book test: how the full real account reacts to a large index move.

One question for the real account, asked of everything it holds together:
  what does it GAIN if the Nasdaq-100 rises 20%, what does it LOSE if it falls 20%, and what does a 5% drop
  in ONE day cost, with NO help from stops (a gap goes through a stop, so a stop is not a cap on the loss).

Shape = gain(+20%) / loss(-20%):
  > 1.1  convex   the book gains more from a rally than it loses in the same-size fall (bought options,
                  cash)
  ~ 1    linear   plain stock / funds
  < 0.9  concave  sold options, or leveraged funds whose fall is bigger than their rise: the fragile side

How a position moves with the index
  stock / fund   beta to the S&P (fundamentals cache; 1.0 if unknown) x the S&P's share of
                 the Nasdaq move (QQQ_TO_SPY). Leveraged index funds use their leverage; QQQ-based ones
                 move with QQQ directly. Bond and gold funds: 0.
  option         re-priced with Black-Scholes at the shocked underlying, with the usual volatility reaction
                 and the days the scenario takes, so a bought call loses at most what it is worth. An
                 option that expires before the move is done doesn't count as protection: bought = lost,
                 sold = what it owes.

Read-only. It measures; it refuses nothing. Published inside the 'heat' doc (field `stress`) and given to
Claude (ai.market `bookTest`). CLI: `python -m ibkr_bridge stress`.
"""
from __future__ import annotations

import json
import time as _time
from datetime import date, datetime, timezone
from pathlib import Path

from .greeks import LEVERAGE, ZERO_BETA, _betas, beta_of
from .optmath import bs, solve_iv

QQQ_TO_SPY = 0.8                    # the S&P's usual move for a 1% Nasdaq-100 move
QQQ_BASED = {"QLD", "TQQQ", "SQQQ", "PSQ", "QID", "TECL", "SOXL"}
# (key, label, index move, IV multiplier, days the move takes)
SCENARIOS = (
    ("day5", "Nasdaq -5% in one day", -0.05, 1.25, 1),
    ("down20", "Nasdaq -20%", -0.20, 1.50, 30),
    ("up20", "Nasdaq +20%", +0.20, 0.85, 30),
)
CONVEX, CONCAVE = 1.1, 0.9
MAX_FALL = -0.95                    # a stock can't lose more than (almost) everything


def _load(p, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def move_of(sym: str, m: float, betas: dict) -> float:
    """The move of one stock / fund when the Nasdaq-100 moves m."""
    s = str(sym).upper()
    if s in ZERO_BETA:
        return 0.0
    if s in ("QQQ", "QQQM"):
        return m
    if s in LEVERAGE:
        return max(MAX_FALL, LEVERAGE[s] * (m if s in QQQ_BASED else m * QQQ_TO_SPY))
    return max(MAX_FALL, beta_of(s, betas) * m * QQQ_TO_SPY)


def compute(state, snap: dict | None = None, quotes: dict | None = None, today: date | None = None,
            betas: dict | None = None) -> dict:
    state = Path(state)
    snap = snap if snap is not None else _load(state / "ibkr_live_snapshot.json", {})
    if quotes is None:
        q = _load(state / "stream" / "quotes.json", {})
        quotes = {str(k).upper(): v for k, v in (q.get("quotes") or {}).items()} \
            if _time.time() - float(q.get("ts") or 0) < 900 else {}
    today = today or date.today()
    betas = betas if betas is not None else _betas(state)
    pos = [p for p in snap.get("all_positions") or [] if float(p.get("qty") or 0)]
    under = {}
    for p in pos:
        if str(p.get("sec_type") or "STK") == "STK":
            s = str(p.get("symbol", "")).upper()
            under[s] = float((quotes.get(s) or {}).get("last") or p.get("market_price") or p.get("avg_cost") or 0)
    nl = 0.0
    try:
        nl = float((snap.get("account") or {}).get("net_liq") or 0) or sum(
            float(a.get("net_liq") or a.get("netLiq") or 0) for a in snap.get("accounts") or [])
    except Exception:  # noqa: BLE001
        nl = 0.0
    out, unknown, expiring, sunk = {}, [], [], {}
    for key, label, m, ivx, days in SCENARIOS:
        rows, total = [], 0.0
        for p in pos:
            qty = float(p["qty"])
            sym = str(p.get("symbol", "")).upper()
            if str(p.get("sec_type") or "STK") == "STK":
                px = under.get(sym) or 0.0
                pnl = qty * px * move_of(sym, m, betas)
                name = sym
            elif str(p.get("sec_type")) == "OPT" and p.get("expiry") and p.get("strike"):
                r = str(p.get("right") or "").upper()[:1]
                K = float(p["strike"])
                try:
                    dte = (datetime.strptime(str(p["expiry"]), "%Y%m%d").date() - today).days
                except ValueError:
                    continue
                name = f"{sym} {p['expiry']} {K:g}{r}"
                oq = quotes.get(name.upper()) or {}
                opx = float(oq.get("mid") or oq.get("last") or p.get("market_price") or 0)
                S = under.get(sym) or float((quotes.get(sym) or {}).get("last") or 0)
                T = max(dte, 1) / 365
                iv = solve_iv(opx, S, K, T, r) if (opx > 0 and S > 0) else None
                if not S or not iv:
                    if name not in unknown:
                        unknown.append(name)
                    continue
                S2 = S * (1 + move_of(sym, m, betas))
                if dte < days:
                    # it expires before the move is done: a bought option is counted as lost (it can't be relied
                    # on), a sold one at what it would owe at the shocked price (the worst of the two)
                    new = 0.0 if qty > 0 else max(0.0, (S2 - K) if r == "C" else (K - S2))
                    if name not in expiring:
                        expiring.append(name)
                    if qty > 0:
                        sunk[key] = sunk.get(key, 0.0) + opx * qty * 100
                else:
                    new = bs(S2, K, (dte - days) / 365, iv * ivx, r)
                pnl = (new - opx) * qty * 100
            else:
                continue
            total += pnl
            if abs(pnl) >= 1:
                rows.append(dict(symbol=name, usd=round(pnl, 0)))
        rows.sort(key=lambda r: r["usd"] if m < 0 else -r["usd"])
        out[key] = dict(label=label, usd=round(total, 0), pct=round(total / nl, 4) if nl else None, top=rows[:5])
    # the shape is judged without bought options that expire first: their cost is the same either way (a fixed
    # cost, not curvature) — it is in the dollar numbers and named apart
    up = out["up20"]["usd"] + round(sunk.get("up20", 0.0), 0)
    down = -(out["down20"]["usd"] + round(sunk.get("down20", 0.0), 0))
    ratio = round(up / down, 2) if down > 0 else None
    shape = ("no exposure" if not up and not down else "convex" if ratio is None or ratio > CONVEX
             else "concave" if ratio < CONCAVE else "linear")
    pc = lambda k: f" ({out[k]['pct']:+.1%})" if out[k]["pct"] is not None else ""
    line = (f"Whole-book test, no help from stops: Nasdaq -5% in a day ≈ ${out['day5']['usd']:+,.0f}{pc('day5')}; "
            f"-20% ≈ ${out['down20']['usd']:+,.0f}{pc('down20')}; +20% ≈ ${out['up20']['usd']:+,.0f}{pc('up20')}. "
            + {"convex": "Shape: convex — it gains more from the rally than it loses in the fall.",
               "linear": "Shape: linear — it gains about what it would lose.",
               "concave": "Shape: concave — it loses more in the fall than it gains in the rally (fragile).",
               "no exposure": "No market exposure."}[shape]
            + (f" (${sunk['down20']:,.0f} of bought options expire before a 20% move is done and count as lost.)"
               if sunk.get("down20") else ""))
    return dict(at=datetime.now(timezone.utc).isoformat(timespec="seconds"), netLiq=nl or None, scenarios=out,
                ratio=ratio, shape=shape, line=line, notPriced=unknown, expiresFirst=expiring,
                assumptions=dict(qqqToSpy=QQQ_TO_SPY, stops="ignored", unknownBeta=1.0))
