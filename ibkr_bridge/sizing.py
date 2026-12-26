"""Engine sizing for orders the owner asks Claude for. Claude picks WHAT and WHERE (symbol, bid levels, a stop
idea); the engine picks HOW MUCH and the real stop:

  stop      stops.swing() from the deepest bid (never placed under a level; Claude's stop idea is not used for the
            price) — a stop inside one day's noise gets widened, and the size shrinks to match.
  risk $    net liq of the Active account x the strategy's RISK_SHARE x market status (SELLOFF = half). Claude can only
            lower it (conviction "low" = half).
  qty       risk $ / (average bid - stop), capped at live.name_max_pct of the account per name, split evenly over the
            bids; steps that round to 0 are dropped.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import stops as sp


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def active_net_liq(state: Path, live_cfg=None) -> float | None:
    snap = _load(Path(state) / "ibkr_live_snapshot.json", {})
    want = str(getattr(live_cfg, "account", "") or "")
    for a in snap.get("accounts") or []:
        if (want and str(a.get("account")) == want) or a.get("role") == "active":
            if a.get("net_liq"):
                return float(a["net_liq"])
    acct = snap.get("account") or {}
    return float(acct["net_liq"]) if acct.get("net_liq") else None


def free_cash(state, store=None) -> float | None:
    """The cash of the active account minus the buys already sent to IBKR: what a new buy can still use. None when the
    account was not read."""
    snap = _load(Path(state) / "ibkr_live_snapshot.json", {})
    account = next((a for a in snap.get("accounts") or [] if a.get("role") == "active"), snap.get("account") or {})
    if account.get("cash") is None:
        return None
    sent = 0.0
    for p in store.list(statuses=("approved", "submitted"), limit=400) if store is not None else []:
        it = p["intent"]
        if it.get("account") == "live" and it.get("type") in ("stock_buy", "option_buy", "debit_spread_open"):
            sent += float(it.get("qty") or 0) * float(it.get("limit") or 0) * (1 if it["type"] == "stock_buy" else 100)
    return round(float(account["cash"]) - sent, 2)


def daily_bars(symbol: str, period: str = "6mo") -> dict | None:
    import yfinance as yf
    df = yf.download(symbol, period=period, interval="1d", auto_adjust=False, progress=False, threads=False)
    if df is None or not len(df):
        return None
    if getattr(df.columns, "nlevels", 1) > 1:
        df = df[symbol] if symbol in df.columns.get_level_values(0) else df.droplevel(1, axis=1)
    df = df.dropna()
    return dict(h=[float(x) for x in df["High"]], l=[float(x) for x in df["Low"]], c=[float(x) for x in df["Close"]])


def _recent_review(state: Path, sym: str, days: int = 3) -> str | None:
    """'skip' / 'smaller' when Claude reviewed this symbol that way in the last few days, else None."""
    from datetime import datetime, timedelta, timezone
    cut = datetime.now(timezone.utc) - timedelta(days=days)
    for r in (_load(Path(state) / "ai" / "reviews.json", {}) or {}).values():
        if not isinstance(r, dict) or str(r.get("symbol", "")).upper() != sym:
            continue
        try:
            if datetime.fromisoformat(str(r.get("at"))) < cut:
                continue
        except ValueError:
            continue
        if r.get("verdict") == "skip":
            return "skip"
        if "size: smaller" in str(r.get("note", "")).lower() or r.get("sizing") == "smaller":
            return "size smaller"
    return None


def split(total: int, n: int) -> list[int]:
    """Shares per bid, top bid first. The remainder goes to the deeper bids."""
    return [total // n + (1 if i >= n - total % n else 0) for i in range(n)]


def ladder(state: Path, symbol: str, limits: list[float], stop_hint: float | None = None, live_cfg=None,
           conviction_hint: str | None = None, net_liq: float | None = None, bars: dict | None = None,
           factor: float | None = None) -> dict:
    """-> {qtys (per limit, same order), stop, disaster, riskUsd, riskPct, why} or {error}."""
    sym = symbol.upper()
    limits = sorted({round(float(x), 2) for x in limits if x}, reverse=True)
    if not limits:
        return dict(error="no bid prices")
    nl = net_liq if net_liq is not None else active_net_liq(state, live_cfg)
    if not nl:
        return dict(error="no account value yet (real account snapshot missing)")
    try:
        b = bars if bars is not None else daily_bars(sym)
    except Exception as e:  # noqa: BLE001
        b, _err = None, e
    a = sp.atr(b["h"], b["l"], b["c"]) if b and len(b.get("c") or []) >= 15 else None
    deepest = limits[-1]
    if not a:
        a = deepest * 0.03                                   # no history: assume a 3%/day name
    prof = sp.profile(sym, state)
    pol = sp.swing(sym, deepest, a, prof)

    from . import regime
    from .strategy.rules import RISK_SHARE
    share, reasons = RISK_SHARE, []
    review = _recent_review(state, sym)
    if review:
        reasons.append(f"Claude's review: {review}")
    if review or str(conviction_hint or "").lower() == "low":
        share /= 2
    f = factor if factor is not None else regime.size_factor(Path(state))
    risk_usd = nl * share * f
    avg = sum(limits) / len(limits)
    total = sp.size(risk_usd, avg, pol["stop"], nl * float(getattr(live_cfg, "name_max_pct", 0.15) or 0.15))
    n = len(limits)
    while n > 1 and total < n:                           # too few shares for every bid: keep the top ones
        n -= 1
    qtys = split(total, n) + [0] * (len(limits) - n) if total else [0] * len(limits)
    why = (f"Sized by the engine: {share * f:.2%} of ${nl:,.0f} = ${risk_usd:,.0f} at risk; stop {pol['stop']:.2f} "
           f"({pol['basis']}); {total} shares total")
    if stop_hint and abs(float(stop_hint) - pol["stop"]) > 0.01:
        why += f" (Claude's stop idea {float(stop_hint):.2f} not used: the engine places the stop)"
    return dict(qtys=qtys, limits=limits, stop=pol["stop"], disaster=pol["disaster"], riskUsd=round(risk_usd, 2),
                riskPct=round(share * f, 4), total=total, policy=pol, why=why, reasons=reasons)
