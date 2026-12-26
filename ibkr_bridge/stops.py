"""One stop-loss policy for every position the system opens, set by how the stock moves, never a flat percentage.

  entry      stop = entry - STOP_RANGES average daily ranges (the strategy's number), at most MAX_PCT under the entry.
             It is never placed under a chart level. The stop rests at IBKR.
  size       risk dollars / (entry - stop): a stock that moves more gets a wider stop and fewer shares for the same
             risk. The caps per name and sector still apply on top.
  held       position_stop() judges a stop that rests already: too far, inside one day's noise, or fine.
"""
from __future__ import annotations

import json
from pathlib import Path

from .strategy.rules import STOP_RANGES

RANGES = STOP_RANGES
MAX_PCT = 0.15             # the widest stop of a new entry


# ------------------------------------------------------------------ inputs
def atr(h: list[float], l: list[float], c: list[float], n: int = 14) -> float | None:
    """Wilder ATR (ta.py), last value."""
    from .ta import atr as _atr
    if len(c) < 2:
        return None
    xs = _atr(h, l, c, n)
    v = next((x for x in reversed(xs) if x is not None), None)
    if v is None:                                 # short history: plain mean true range
        trs = [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, len(c))]
        v = sum(trs[-n:]) / min(n, len(trs)) if trs else None
    return v


def beta(closes: list[float], spy: list[float], n: int = 60) -> float | None:
    if not closes or not spy or len(closes) < n + 1 or len(spy) < n + 1:
        return None
    a = [closes[i] / closes[i - 1] - 1 for i in range(len(closes) - n, len(closes))]
    b = [spy[i] / spy[i - 1] - 1 for i in range(len(spy) - n, len(spy))]
    mb = sum(b) / n
    ma = sum(a) / n
    var = sum((x - mb) ** 2 for x in b)
    return round(sum((x - ma) * (y - mb) for x, y in zip(a, b)) / var, 2) if var else None


def profile(symbol: str, state_dir=None, sector: str | None = None, beta_: float | None = None) -> dict:
    """{sector, beta} of a stock, from the caches."""
    if sector is None and state_dir is not None:
        try:
            from .sectors import sector_of
            sector = sector_of(symbol, state_dir)
        except Exception:  # noqa: BLE001
            sector = None
    if beta_ is None and state_dir is not None:
        try:
            f = json.loads((Path(state_dir) / "fundamentals" / "deep.json").read_text()).get(symbol.upper()) or {}
            beta_ = f.get("beta")
        except Exception:  # noqa: BLE001
            pass
    return dict(sector=sector, beta=beta_)


# ------------------------------------------------------------------ policy
def _describe(sym: str, prof: dict, atr_pct: float) -> str:
    return f"{sym} moves {atr_pct:.1%} a day" + (f", beta {prof['beta']:.1f}" if prof.get("beta") is not None else "")


def swing(symbol: str, entry: float, atr_: float, prof: dict | None = None) -> dict:
    """The stop of a new long entry. -> {stop, atr, atrPct, mult, riskPct, basis, rule, beta, sector}"""
    prof = prof or {}
    a = max(float(atr_), entry * 0.002)
    stop, how = entry - RANGES * a, ""
    if entry - stop > MAX_PCT * entry:
        stop, how = entry * (1 - MAX_PCT), f", capped at {MAX_PCT:.0%}"
    stop = round(stop, 2)
    mult = (entry - stop) / a
    return dict(stop=stop, disaster=stop, atr=round(a, 4), atrPct=round(a / entry, 4), mult=round(mult, 2),
                riskPct=round((entry - stop) / entry, 4), rule="stop", beta=prof.get("beta"), sector=prof.get("sector"),
                basis=f"{mult:.1f} daily ranges ({_describe(symbol, prof, a / entry)}){how}")


def size(risk_usd: float, entry: float, stop: float, max_value: float | None = None) -> int:
    """Risk-based quantity: risk dollars / per-share risk, capped by a max position value."""
    per = entry - stop
    if per <= 0 or risk_usd <= 0:
        return 0
    q = int(risk_usd // per)
    if max_value is not None:
        q = min(q, int(max_value // entry))
    return max(q, 0)


def meta(s: dict) -> dict:
    """The compact block every proposal carries as meta.stop (Orders shows it)."""
    return {k: s[k] for k in ("stop", "disaster", "basis", "mult", "atrPct", "riskPct", "rule") if k in s}


def from_intent(intent: dict) -> dict | None:
    """A minimal meta.stop for a stock buy that came without one (the owner's own)."""
    try:
        lim, st = float(intent["limit"]), float(intent["stop"])
    except (KeyError, TypeError, ValueError):
        return None
    m = intent.get("meta") or {}
    a = m.get("atr")
    out = dict(stop=round(st, 2), disaster=round(float(intent.get("server_stop") or st), 2),
               riskPct=round((lim - st) / lim, 4) if lim else None, rule="stop")
    if a:
        out.update(mult=round((lim - st) / float(a), 2), atrPct=round(float(a) / lim, 4),
                   basis=f"{(lim - st) / float(a):.1f} daily ranges")
    else:
        out["basis"] = f"{(lim - st) / lim:.1%} under the entry"
    return out


# ------------------------------------------------------------------ held positions (stop audit)
# A resting stop is judged on three things at once:
#   1. per cent under the cost: HELD_RANGES daily ranges, between HELD_MIN and HELD_MAX (leveraged funds: LEVERAGED_MAX,
#      because their range carries the leverage already); bought options: OPTION_MAX of the premium
#   2. dollars: the loss at the stop is at most `risk_pct` of the account, so a big position gets a tighter stop
#   3. noise: never closer than one daily range under the price, or an ordinary day would fire it
# In profit the stop trails RANGES daily ranges under the price once that is above the cost.
# Stops only ever move up. When the max-loss line is inside the noise already, the answer is "trim" or "sell",
# not a stop that an ordinary day fires.
HELD_MIN, HELD_MAX, HELD_RANGES = 0.05, 0.15, 3.0
LEVERAGED_MAX = 0.15
OPTION_MAX = 0.50
NOISE_RANGES = 1.0
POSITION_RISK = 0.01


def position_stop(symbol: str, avg: float, last: float, qty: float, net_liq: float, atr_: float | None,
                  kind: str = "stock", current: float | None = None, risk_pct: float = POSITION_RISK) -> dict:
    """Never lowers a stop: a resting stop above the recommendation is kept as it is, even when the "one daily range of room"
    rule would put it lower after a fall."""
    r = _position_stop(symbol, avg, last, qty, net_liq, atr_, kind, current, risk_pct)
    if current is not None and r.get("action") in ("tighten", "trim") and r.get("stop") is not None \
            and float(r["stop"]) <= float(current) + 0.005:
        cur = float(current)
        return dict(r, stop=round(cur, 2), action="ok", trimTo=None,
                    lossPct=round(1 - cur / float(avg), 4) if avg else None,
                    lossUsd=round((float(avg) - cur) * abs(float(qty)) * (100 if kind == "option" else 1), 2),
                    why=f"keeping your stop {cur:.2f} — the system never lowers a stop")
    return r


def _position_stop(symbol: str, avg: float, last: float, qty: float, net_liq: float, atr_: float | None,
                   kind: str = "stock", current: float | None = None, risk_pct: float = POSITION_RISK) -> dict:
    """Recommended protective stop for a position already held. -> {stop, action ok|tighten|trim|sell|none,
    why, lossPct, lossUsd, capPct, budgetUsd, trimTo}"""
    avg, last, qty = float(avg), float(last), abs(float(qty))
    if avg <= 0 or last <= 0 or qty <= 0:
        return dict(action="none", why="no price")
    budget = risk_pct * float(net_liq)
    if kind == "option":                                   # premium per contract x 100
        cap_stop = avg * (1 - OPTION_MAX)
        usd_stop = avg - budget / (qty * 100)
        stop = round(max(cap_stop, usd_stop, 0.01), 2)
        loss = (avg - stop) * qty * 100
        if last <= stop:
            return dict(stop=stop, action="sell", lossUsd=round((avg - last) * qty * 100, 2),
                        why=f"already down {1 - last / avg:.0%} — past the max loss ({OPTION_MAX:.0%} of the premium "
                            f"or ${budget:,.0f})")
        act = "tighten" if current is None or stop > float(current) + 0.01 else "ok"
        return dict(stop=stop, action=act, lossUsd=round(loss, 2), lossPct=round(1 - stop / avg, 4), capPct=OPTION_MAX,
                    budgetUsd=round(budget, 2), why=f"max loss {1 - stop / avg:.0%} of the premium (${loss:,.0f})")
    a = float(atr_) if atr_ else last * 0.03
    atr_pct = a / last
    cap = LEVERAGED_MAX if kind == "leveraged" else min(HELD_MAX, max(HELD_MIN, HELD_RANGES * atr_pct))
    cap_stop = avg * (1 - cap)
    usd_stop = avg - budget / qty
    risk_stop = max(cap_stop, usd_stop)                    # the tighter of the % cap and the dollar budget
    noise = last - NOISE_RANGES * a                           # anything above this is inside one ordinary day
    stop = risk_stop
    how = (f"{cap:.0%} max loss for {symbol} ({atr_pct:.1%}/day)" if cap_stop >= usd_stop else
           f"{risk_pct:.0%} of the account (${budget:,.0f}) on {qty:g} shares")
    trail = last - RANGES * a
    if trail > avg and trail > stop:                       # in profit: lock it with a volatility trail
        stop, how = trail, f"trailing {RANGES:g} daily ranges under the price (gain locked above your {avg:.2f} cost)"
    if current is not None and float(current) > stop and float(current) < last:
        stop, how = float(current), "your current stop is already tighter"
    out = dict(capPct=round(cap, 4), budgetUsd=round(budget, 2), atrPct=round(atr_pct, 4))
    if last <= risk_stop:
        return dict(out, stop=round(risk_stop, 2), action="sell", lossPct=round(1 - last / avg, 4),
                    lossUsd=round((avg - last) * qty, 2),
                    why=f"already {1 - last / avg:.0%} under your {avg:.2f} cost — past the max-loss line "
                        f"{risk_stop:.2f} ({how})")
    if stop > noise:                                       # max-loss line sits inside the daily noise
        safe = noise
        trim = int(budget // max(avg - safe, 0.01)) if avg > safe else int(qty)
        return dict(out, stop=round(safe, 2), action="trim" if trim < qty else "tighten",
                    trimTo=trim if trim < qty else None, lossPct=round(1 - safe / avg, 4),
                    lossUsd=round((avg - safe) * qty, 2),
                    why=(f"the {how.split(' for ')[0] if ' for ' in how else 'max-loss'} line {stop:.2f} is inside one "
                         f"day's move ({a:.2f}); stop at {safe:.2f} (one daily range of room)"
                         + (f" and trim to {trim} shares to keep the loss near ${budget:,.0f}" if trim < qty else "")))
    stop = round(stop, 2)
    act = "tighten" if current is None or stop > float(current) * 1.005 else "ok"
    return dict(out, stop=stop, action=act, lossPct=round(1 - stop / avg, 4), lossUsd=round((avg - stop) * qty, 2),
                why=how)
