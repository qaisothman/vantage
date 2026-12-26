"""What the order card shows about a real-money order: what it is for, who can send it, and a small score.

attach(intent, state), called by Bridge.propose, adds:
  meta.kind    Long-term | Swing | Income | Option | Hedge | Protect | Exit
  meta.tier    auto (a standing rule may send it) | approve (waits for the owner's tap), from standing.risk_tier
  meta.score   {value 0-100, grade A-D, reasons} for an order that opens a position

The score starts at START. Each check below adds or takes POINTS, and names itself in the reasons; a check without data adds
nothing. It decides one thing: a system idea over a soft limit needs overlimit.MIN_SCORE to reach the owner.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from .store import ET

KIND = {"long": "Long-term", "swing": "Swing", "income": "Income", "options": "Option", "hedge": "Hedge"}
EXITS = ("stock_sell", "option_close", "put_spread_close", "debit_spread_close", "option_roll")
OPENINGS = ("stock_buy", "option_buy", "csp_open", "cc_open", "put_spread_open", "debit_spread_open")
START, POINTS = 50, 10
GOOD_REWARD = 2.0                       # the target is this many times as far away as the stop
GOOD_BUSINESS, WEAK_BUSINESS = 60, 40   # fundamentals.score, 0-100
REPORT_DAYS = 7
GRADES = ((70, "A"), (60, "B"), (50, "C"))


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return d


def kind(it: dict) -> str:
    t = it.get("type")
    if t == "stock_stop":
        return "Protect"
    if t in EXITS:
        return "Exit"
    from .sleeves import classify_intent
    return KIND.get(classify_intent(it) or "", "Swing")


# ------------------------------------------------------------------ the checks: (points: -1 | 0 | 1, reason) or None
def _reward(it: dict, state: Path, now: datetime):
    m = it.get("meta") or {}
    limit, stop = float(it.get("limit") or 0), float(it.get("stop") or (m.get("stop") or {}).get("stop") or 0)
    if it.get("type") != "stock_buy" or not 0 < stop < limit:
        return None
    if not m.get("target"):
        return 0, f"risk to the stop {1 - stop / limit:.1%}"
    r = (float(m["target"]) - limit) / (limit - stop)
    return (1 if r >= GOOD_REWARD else -1), f"reward {r:.1f} times the risk to {float(m['target']):.2f}"


def _market(it: dict, state: Path, now: datetime):
    from .regime import SIZE, current
    s = (it.get("meta") or {}).get("regime") or current(state)
    return ((1 if SIZE[s] == 1 else -1), f"market status {s}") if s in SIZE else None


def _report(it: dict, state: Path, now: datetime):
    from . import events
    sym, day = str(it.get("symbol", "")).upper(), now.astimezone(ET).date()
    near = [e for e in events.near(events.load(state), sym, day, day + timedelta(days=REPORT_DAYS)) if e.get("symbol")]
    return (-1, f"reports on {near[0]['date']}") if near else None


def _business(it: dict, state: Path, now: datetime):
    from . import fundamentals
    b = fundamentals.score(fundamentals.load_cache(state).get(str(it.get("symbol", "")).upper()) or {})["business"]
    if b is None:
        return None
    return (1 if b >= GOOD_BUSINESS else -1 if b < WEAK_BUSINESS else 0), f"business {b:.0f}/100"


def _news(it: dict, state: Path, now: datetime):
    from . import newsmind
    bad = [n for n in newsmind.recent(state, str(it.get("symbol", "")).upper(), 36, now) if n.get("direction") == "bearish"]
    return (-1, f"news: {bad[-1].get('why') or bad[-1].get('title')}"[:120]) if bad else None


def _claude(it: dict, state: Path, now: datetime):
    """The grade of a swing desk plan, else Claude's newest review of this stock from today."""
    grade = (it.get("meta") or {}).get("grade")
    if grade in ("A", "B", "C"):
        return {"A": 1, "B": 0, "C": -1}[grade], f"Claude's grade {grade}"
    sym, today = str(it.get("symbol", "")).upper(), now.astimezone(ET).date().isoformat()
    seen = [r for r in _load(state / "ai" / "reviews.json", {}).values() if isinstance(r, dict)
            and str(r.get("symbol", "")).upper() == sym and str(r.get("at", ""))[:10] == today]
    verdict = max(seen, key=lambda r: r["at"]).get("verdict") if seen else None
    if verdict not in ("ok", "fix", "skip"):
        return None
    return {"ok": 1, "fix": 0, "skip": -1}[verdict], f"Claude's review: {verdict}"


CHECKS = (_reward, _market, _report, _business, _news, _claude)


def score(it: dict, state: Path, now: datetime | None = None) -> dict | None:
    if it.get("type") not in OPENINGS:
        return None
    now, state = now or datetime.now(ET), Path(state)
    value, reasons = START, []
    for check in CHECKS:
        try:
            r = check(it, state, now)
        except Exception:  # noqa: BLE001 — a check that can't be made adds nothing
            r = None
        if r:
            value += r[0] * POINTS
            reasons.append(("−", "·", "+")[r[0] + 1] + " " + r[1])
    value = max(0, min(100, value))
    return dict(value=value, grade=next((g for least, g in GRADES if value >= least), "D"), reasons=reasons)


def attach(it: dict, state: Path) -> dict:
    from .standing import risk_tier
    m = dict(it.get("meta") or {}, kind=kind(it), tier=risk_tier(it))
    s = score(it, state)
    if s:
        m["score"] = s
    return {**it, "meta": m}
