"""The cost check: refuses a real stock buy whose fees and spread eat too much of what it risks.

The cost is stated in R, the dollar risk to the stop: the round trip (entry fee + exit fee + one bid/ask spread) as a share
of it. A trade that costs 0.15R has to earn 0.15R to break even. Above COST_R_MAX it is refused with "costs: ...".

  fee per order   IBKR Tiered: $0.0035 a share, at least $0.35, at most 1% of the trade value, x 1.3 for the exchange,
                  clearing and regulatory fees on top
  spread          the stream's bid/ask when it is fresh and the market is in its regular session, else DEFAULT_SPREAD_BPS

A later bid of an order at several prices shares the exit of the first bid while that one is still waiting or working: it is
judged on its entry fee and half the spread. Not judged: the owner's own orders (asked in the chat, a stop they named, the
trade-check page), hedges, and everything that isn't a stock buy. Bridge.propose calls it after all sizing steps, and
Claude's desk calls it again when it shrinks an order (desk.apply_take).
"""
from __future__ import annotations

import json
import math
from datetime import datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
COST_R_MAX = 0.10            # the round trip may eat at most a tenth of the dollar risk
PER_SHARE, MIN_FEE, MAX_FEE_PCT, FEE_MARKUP = 0.0035, 0.35, 0.01, 1.3
DEFAULT_SPREAD_BPS = 10.0     # no fresh regular-hours quote: assume 10 bps
QUOTE_AGE_S = 120


def _num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def fee(qty: float, px: float) -> float:
    """One order's commission + fees (IBKR Tiered, US stocks). (pure)"""
    if qty <= 0 or px <= 0:
        return 0.0
    c = max(MIN_FEE, PER_SHARE * qty)
    c = min(c, MAX_FEE_PCT * qty * px)
    return round(c * FEE_MARKUP, 4)


def _regular(now: datetime) -> bool:
    try:
        from .mcal import regular
        return bool(regular(now))
    except Exception:  # noqa: BLE001
        et = now.astimezone(ET)
        return et.weekday() < 5 and time(9, 30) <= et.time() <= time(16, 0)


def spread_bps(state, sym: str, now: datetime) -> tuple[float, str]:
    """(full bid/ask spread in bps, where it came from)."""
    if _regular(now):
        try:
            d = json.loads((Path(state) / "stream" / "quotes.json").read_text())
            q = (d.get("quotes") or {}).get(str(sym).upper()) or {}
            b, a = _num(q.get("bid")), _num(q.get("ask"))
            if b and a and a > b > 0 and abs(now.timestamp() - (_num(d.get("ts")) or 0)) < QUOTE_AGE_S:
                return (a - b) / ((a + b) / 2) * 1e4, "live bid/ask"
        except Exception:  # noqa: BLE001 — a bad file means "no quote", never "no check"
            pass
    return DEFAULT_SPREAD_BPS, "assumed"


def exempt(intent: dict) -> bool:
    m = intent.get("meta") or {}
    from .owner import owner_ask
    return bool(owner_ask(m) or m.get("owner_word") or m.get("check") and not m.get("auto")
                or m.get("hedge") or m.get("strategy") == "hedge")


def check(state, intent: dict, now: datetime | None = None) -> tuple[dict, str | None]:
    """-> (intent with meta.cost, the refusal text or None)."""
    if intent.get("type") != "stock_buy" or exempt(intent):
        return intent, None
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    lim, qty, stop = _num(intent.get("limit")), _num(intent.get("qty")), _num(intent.get("stop"))
    if not lim or not qty or qty < 1 or not stop:            # R = to the order's stop, as every strategy is graded
        return intent, None
    if stop >= lim:
        return intent, None
    risk = (lim - stop) * qty
    notional = lim * qty
    bps, src = spread_bps(state, str(intent.get("symbol") or ""), now)
    fees = 2 * fee(qty, lim)                                 # the buy and its exit
    spread = bps / 1e4 * notional
    cost = fees + spread
    r = cost / risk if risk > 0 else float("inf")
    m = dict(intent.get("meta") or {})
    m["cost"] = {"usd": round(cost, 2), "fees": round(fees, 2), "spread": round(spread, 2),
                 "spreadBps": round(bps, 1), "spreadFrom": src, "risk": round(risk, 2), "r": round(r, 3)}
    out = dict(intent, meta=m)
    if r <= COST_R_MAX:
        return out, None
    return out, (f"costs: the round trip ≈ ${cost:,.2f} (fees ${fees:,.2f} + spread ${spread:,.2f}, {bps:.0f} bps "
                 f"{src}) is {r:.2f}R of the ${risk:,.0f} at risk — it must make {r:.2f}R just to break even "
                 f"(max {COST_R_MAX:.2f}R). Bigger risk per trade, a tighter spread or no trade")
