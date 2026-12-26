"""Claude's calibration: how good its calls were, and how sure it should be.

Every Claude decision about a stock is graded 10 sessions later against SPY (cases.py): a "long" call is right when the stock
beat SPY, an "avoid" call when it lagged. Here the grades are counted per role, per verdict, per side of the market's 200-day
average, and per confidence (is "80% sure" right 80% of the time?). The result is in every deciding prompt as "YOUR GRADED
RECORD" (ruleset.py), and a specialist who is right more often weighs more (team.py).

update() runs every evening (grading.nightly) -> .state/learned/calibration.json.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

from .cases import FEATURES
from .store import ET

MIN_N = 10                  # calls before a record is shown or used
MIN_PART = 5                # and in a part of it: one verdict, one confidence, one market
PRIOR = 20                  # shrink a hit rate toward 50% as if this many calls were coin flips
WEIGHTS = (0.5, 2.0)
MARKET = FEATURES.index("marketFrom200")


def _path(state) -> Path:
    return Path(state) / "learned" / "calibration.json"


def _parts(c: dict) -> dict[str, str]:
    """The groups one call counts in: {kind: name}."""
    out = dict(verdicts=c.get("verdict") or "?",
               context="S&P 500 above its 200-day average" if c["vec"][MARKET] >= 0 else "S&P 500 under its 200-day average")
    if isinstance(c.get("conf"), (int, float)):
        k = min(4, max(0, int(float(c["conf"]) * 5))) * 20
        out["confidence"] = f"{k}-{k + 20}%"
    return out


def update(state, today: date | None = None, log=print) -> dict:
    try:
        cases = json.loads((Path(state) / "learned" / "cases.json").read_text())["cases"]
    except Exception:  # noqa: BLE001
        return dict(skipped="no cases yet")
    calls = [c for c in cases if c.get("kind") == "decision"]
    roles: dict = {}
    for c in calls:
        r = roles.setdefault(c.get("role") or "?", dict(n=0, right=0, sum=0.0, verdicts={}, confidence={}, context={}))
        r["n"] += 1
        r["right"] += c["right"]
        r["sum"] += c["excess"] if c["view"] == "long" else -c["excess"]
        for kind, name in _parts(c).items():
            part = r[kind].setdefault(name, dict(right=0, n=0))
            part["right"] += c["right"]
            part["n"] += 1
    for r in roles.values():
        r["hit"] = round(r["right"] / r["n"], 3)
        r["avgPct"] = round(r.pop("sum") / r["n"] * 100, 2)
    p = _path(state)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(dict(at=(today or datetime.now(ET).date()).isoformat(), roles=roles), indent=1))
    log(f"calibration: {len(calls)} graded calls over {len(roles)} roles")
    return dict(roles=len(roles), calls=len(calls))


def load(state) -> dict:
    try:
        return json.loads(_path(state).read_text())
    except Exception:  # noqa: BLE001
        return {}


def _records(state) -> dict:
    return {k: r for k, r in (load(state).get("roles") or {}).items() if r["n"] >= MIN_N}


def weight(state, role: str) -> float:
    """How much a specialist counts: 1 for a coin flip or no record, more or less with its hit rate."""
    r = _records(state).get(role)
    if not r:
        return 1.0
    hit = (r["right"] + 0.5 * PRIOR) / (r["n"] + PRIOR)
    low, high = WEIGHTS
    return round(min(high, max(low, 1 + 5 * (hit - 0.5))), 2)


def block(state) -> str | None:
    """'YOUR GRADED RECORD' for every deciding prompt."""
    def parts(r, kind, label=""):
        return ", ".join(f"{label}{k} {x['right']}/{x['n']}"
                         for k, x in sorted(r[kind].items(), key=lambda kv: -kv[1]["n"]) if x["n"] >= MIN_PART)
    lines = []
    for k, r in sorted(_records(state).items(), key=lambda kv: -kv[1]["n"])[:10]:
        more = [parts(r, "verdicts"), parts(r, "confidence", "said "), parts(r, "context")]
        lines.append(f"- {k}: right {r['hit']:.0%} of {r['n']}, average {r['avgPct']:+.2f}% against SPY per call"
                     + "".join(f"; {x}" for x in more if x))
    if not lines:
        return None
    return ("YOUR GRADED RECORD (every call about a stock, 10 sessions later against SPY; a 'long' call is right when the "
            "stock beat SPY, an 'avoid' call when it lagged):\n" + "\n".join(lines)
            + "\nUse it: where a role is near 50%, your view is not evidence. Lean on the facts and the rules, size "
              "smaller, and say so. Where you were surer than you were right, say less sure.")


def thesis_block(state) -> str | None:
    """What closed theses say, by type and by exit line (mind.py)."""
    try:
        from .mind import record_block
        return record_block(state)
    except Exception:  # noqa: BLE001
        return None
