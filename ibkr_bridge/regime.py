"""Market status: one word that decides whether new real-money buys are allowed, and at what size.

  GO       the strategy's market filter is open: new buys at normal size
  WAIT     the filter is closed, or there is too little history to say: no new buys

  judged on finished daily closes; a change is taken over at once. On top of it, today's prices:

  SELLOFF  a hard down day: new buys at half size
  CRASH    a crash day: no new buys. It never goes back to SELLOFF within the day

Exits, protective stops and hedges are never held back by the status.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .files import read, write
from .owner import desk_plan, owner_ask
from .store import ET
from .strategy.rules import MARKET, MARKET_DAYS, Bars, market_open

SIZE = {"GO": 1.0, "WAIT": 0.0, "SELLOFF": 0.5, "CRASH": 0.0}      # share of the normal size
TODAY = ("SELLOFF", "CRASH")                                        # last until the end of their day

SELLOFF_DROP, SELLOFF_VIX = -0.02, 0.25          # SPY's change today; VIX's rise today
CRASH_DROP, CRASH_VIX = -0.04, 40.0              # SPY's change today; VIX's level
CALM_DROP, CALM_VIX = -0.01, 0.10                # a sell-off is over once both are back inside these

ACTION = {"GO": "New trades at normal size.",
          "WAIT": "No new real-money buys. Exits and hedges always run.",
          "SELLOFF": "Hard down day: new buys at half size. Exits and hedges always run.",
          "CRASH": "Crash day: no new buys. Exits and hedges always run."}
OPENING = ("stock_buy", "csp_open", "put_spread_open", "cc_open", "option_buy", "debit_spread_open")


def average(xs: list[float], n: int) -> float | None:
    return sum(xs[-n:]) / n if len(xs) >= n else None


def assess(high: list[float], low: list[float], close: list[float]) -> dict:
    """The status from finished daily sessions of the market fund. (pure)"""
    opened = market_open(Bars(tuple(high), tuple(low), tuple(close)))
    state = "GO" if opened else "WAIT"
    line = average(close, MARKET_DAYS)
    if line is None:
        why, watch = [f"too little history of {MARKET} for its {MARKET_DAYS}-day average"], []
    else:
        why = [f"{MARKET} closed at {close[-1]:.2f}, {'above' if opened else 'under'} its {MARKET_DAYS}-day average {line:.2f}"]
        watch = [f"Changes on a close {'under' if opened else 'above'} {line:.2f}"]
    return dict(state=state, why=why, watch=watch, action=ACTION[state], version=1)


def overlay(base: dict, prev: dict | None, day: str, change: float | None, vix: float | None, vix_change: float | None,
            overnight: str | None = None, session: bool = True) -> dict:
    """Today's prices on top of the daily status. (pure)"""
    ch, vc = change or 0.0, vix_change or 0.0
    before = prev["state"] if prev and prev.get("overlayDay") == day and prev.get("state") in TODAY else None
    state = None
    if ch <= CRASH_DROP or (vix or 0) >= CRASH_VIX or overnight == "severe" or before == "CRASH":
        state = "CRASH"
    elif ch <= SELLOFF_DROP or vc >= SELLOFF_VIX or (overnight == "shock" and not session):
        state = "SELLOFF"
    elif before and not (ch > CALM_DROP and vc < CALM_VIX):
        state = before
    if state is None:
        return base
    why = [f"{MARKET} {ch:+.1%} today"] if change is not None else []
    if vix:
        why.append(f"VIX {vix:.1f} ({vc:+.0%})")
    if overnight in ("shock", "severe"):
        why.append(f"overnight markets: {overnight}")
    why.append(f"daily status {base['state']}: {'; '.join(base.get('why') or [])}")
    watch = [f"A sell-off is over with {MARKET} above {CALM_DROP:+.0%} on the day and VIX up less than {CALM_VIX:.0%}"]
    return {**base, "state": state, "base": base["state"], "why": why, "action": ACTION[state], "watch": watch,
            "overlayDay": day}


def step(prev: dict | None, new: dict) -> tuple[dict, bool]:
    """-> (the record to keep, did the state change?). (pure)"""
    was = (prev or {}).get("state")
    if new["state"] == was:
        return {**new, "since": prev.get("since")}, False
    return {**new, "since": None, "previous": was}, True


def _path(state_dir) -> Path:
    return Path(state_dir) / "pulse" / "regime.json"


def load(state_dir, now: datetime | None = None) -> dict | None:
    try:
        r = json.loads(_path(state_dir).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(r, dict):
        return None
    if r.get("state") in TODAY and r.get("overlayDay"):               # yesterday's crash day: back to the daily status
        if r["overlayDay"] != (now or datetime.now(ET)).astimezone(ET).date().isoformat():
            r = {**r, "state": r.get("base") or r["state"], "staleOverlay": r["state"]}
    return r


def save(state_dir, rec: dict):
    p = _path(state_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    write(p, json.dumps(rec, indent=1, default=str))


def current(state_dir) -> str | None:
    r = load(state_dir)
    return r.get("state") if r else None


def violation(state_dir, intent: dict) -> str | None:
    """Holds the system's own new real-money buys in WAIT and CRASH. Not held: exits, hedges, puts bought on a
    falling market, a plan the owner taps, the owner's own orders."""
    if intent.get("account") != "live" or intent.get("purpose") != "sleeve" or intent.get("type") not in OPENING:
        return None
    m = intent.get("meta") or {}
    if m.get("hedge") or m.get("claude_decided") or desk_plan(m) or owner_ask(m):
        return None
    if intent["type"] in ("option_buy", "debit_spread_open") and str(intent.get("right", "")).upper()[:1] == "P":
        return None
    read(_path(state_dir), {})                                        # a damaged file raises: load() would say "no status"
    r = load(state_dir)
    if r and SIZE.get(r.get("state"), 1.0) == 0:
        return f"market status is {r['state']} ({'; '.join(r.get('why') or [])[:160]}) — new real-money buys are held"
    return None


def size_factor(state_dir) -> float:
    """Half size in a sell-off. WAIT and CRASH are held by violation(), so an order that is let through keeps its size."""
    return SIZE.get(current(state_dir), 1.0) or 1.0
