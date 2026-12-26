"""Claude's calls against what happened next.

A review verdict is compared with the stock's next 10 sessions against SPY:
  ok     right when the stock beat SPY
  skip   right when it lagged
  fix    right when it lagged: a lower price or waiting was the better call
grade_claude() makes the 'claude' part of the evidence document for the report card. nightly() refreshes the records that go
back into Claude's prompts: case memory (cases.py), calibration (calib.py), trust (trust.py) and the closed theses (mind.py).
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

HORIZON = 10
LOOKBACK_DAYS = 90
SMALL_GAP = 0.02


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def outcome(closes: dict[str, float], spy: dict[str, float], day: str, horizon: int = HORIZON) -> float | None:
    """Excess return vs SPY from the close of `day` (or the next trading day) over `horizon` trading days."""
    ds = sorted(d for d in closes if d >= day and d in spy)
    if len(ds) <= horizon:
        return None
    a, b = ds[0], ds[horizon]
    return (closes[b] / closes[a] - 1) - (spy[b] / spy[a] - 1)


def score(calls: list[dict], closes_of) -> dict:
    """calls: [{symbol, verdict, day}]; closes_of(sym) -> {date: close}."""
    spy = closes_of("SPY")
    by: dict = {}
    recent = []
    for c in calls:
        v = c["verdict"]
        if v not in ("ok", "skip", "fix"):
            continue
        ex = outcome(closes_of(c["symbol"]), spy, c["day"])
        if ex is None:
            continue
        right = ex > 0 if v == "ok" else ex <= 0
        b = by.setdefault(v, dict(n=0, right=0, excess=0.0))
        b["n"] += 1
        b["right"] += int(right)
        b["excess"] += ex
        recent.append(dict(symbol=c["symbol"], verdict=v, day=c["day"], excess=round(ex, 4), right=right))
    for b in by.values():
        b["hitRate"] = round(b["right"] / b["n"], 2)
        b["avgExcess"] = round(b["excess"] / b["n"], 4)
        del b["excess"]
    n = sum(b["n"] for b in by.values())
    right = sum(b["right"] for b in by.values())
    line = (f"Claude's calls: {right}/{n} right ({right / n:.0%}) over {HORIZON} trading days vs SPY"
            if n else f"Claude's calls: none old enough yet (graded after {HORIZON} trading days)")
    return dict(line=line, n=n, byVerdict=by, recent=sorted(recent, key=lambda r: r["day"], reverse=True)[:30],
                horizon=HORIZON)


def grade_claude(state: Path, today: date, closes_of=None) -> dict:
    reviews = _load(Path(state) / "ai" / "reviews.json", {})
    cut = (today - timedelta(days=LOOKBACK_DAYS)).isoformat()
    calls, seen = [], set()
    for v in reviews.values():
        day = str(v.get("at", ""))[:10]
        sym = str(v.get("symbol") or "").upper()
        if not sym or day < cut or v.get("reused"):
            continue
        key = (sym, v.get("verdict"), day)
        if key in seen:
            continue
        seen.add(key)
        calls.append(dict(symbol=sym, verdict=v.get("verdict"), day=day))
    from .decisions import calls as decision_calls
    dcalls = decision_calls(state, cut)                  # every other role: desk, dispatcher, crash protocol, last check
    if closes_of is None:
        from .dailybars import closes
        names = {c["symbol"] for c in calls + dcalls if c["symbol"].replace("-", "").isalpha()}      # no option symbols
        got = closes(state, sorted(names | {"SPY"}), today)
        closes_of = lambda s: got.get(s) or {}  # noqa: E731
    out = score(calls, closes_of)
    out["byRole"] = score_roles(dcalls, closes_of)
    if out["byRole"]:
        out["roleLine"] = " · ".join(f"{r} {b['right']}/{b['n']}" for r, b in sorted(out["byRole"].items()))
    out["asOf"] = today.isoformat()
    if calls and not out["n"] and not closes_of("SPY"):
        out["line"] = "Claude's calls: not graded — no S&P prices came back (a data problem, not a missing record)"
    from .trust import current
    t = current(state)
    if t.get("separation") is not None:    # did the names it approved beat the names it refused?
        out["separation"] = t["separation"]
        out["line"] += " · " + separation_text(t)
    return out


def nightly(state: Path, today: date | None = None, log=print) -> dict:
    """After the close: grade every decision whose 10 sessions are over and rebuild the records. One that fails keeps its
    file of the day before."""
    from . import calib, cases, mind, trust
    out = {}
    for name, step in (("cases", cases.update), ("calibration", calib.update), ("theses", mind.update),
                       ("trust", trust.update)):
        try:
            out[name] = step(state, today=today, log=log)
        except Exception as e:  # noqa: BLE001
            out[name] = dict(error=str(e)[:200])
            log(f"{name}: failed ({e})")
    return out


def separation_text(t: dict) -> str:
    """Plain words for trust.py's separation (average of the OK'd names minus average of the refused ones)."""
    s = float(t["separation"])
    n, m = (t.get("long") or {}).get("n"), (t.get("avoid") or {}).get("n")
    how = ("no real difference" if abs(s) < SMALL_GAP else
           "the OK'd names did better" if s > 0 else "the REFUSED names did better")
    return f"OK'd {n} vs refused {m} names: {s:+.1%} apart ({how})"


def score_roles(calls: list[dict], closes_of) -> dict:
    """decisions.calls rows -> {role: {n, right, hitRate, avgExcess, long, avoid}}: long right when the stock beat
    SPY over the next HORIZON trading days, avoid right when it lagged."""
    if not calls:
        return {}
    spy = closes_of("SPY")
    by: dict = {}
    for c in calls:
        ex = outcome(closes_of(c["symbol"]), spy, c["day"])
        if ex is None:
            continue
        right = ex > 0 if c["view"] == "long" else ex <= 0
        b = by.setdefault(c["role"], dict(n=0, right=0, excess=0.0, long=0, avoid=0))
        b["n"] += 1
        b["right"] += int(right)
        b["excess"] += ex if c["view"] == "long" else -ex
        b[c["view"]] += 1
    for b in by.values():
        b["hitRate"] = round(b["right"] / b["n"], 2)
        b["avgExcess"] = round(b["excess"] / b["n"], 4)       # positive = the call helped
        del b["excess"]
    return by
