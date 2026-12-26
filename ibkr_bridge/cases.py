"""Case memory: how situations like this one ended before.

Every closed real trade and every graded Claude decision is a case: what the stock and the market looked like the day before
(FEATURES), and the result. A trade's result is its R; a decision's is the stock against SPY over the next 10 sessions.
Before a decision the most similar cases are found (nearest neighbours) and summarised for Claude. With too few cases that
are close enough, nothing is said.

update() runs every evening (grading.nightly) -> .state/learned/cases.json. calib.py reads the decisions from the same file.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import fmean, pstdev

from .store import ET

HORIZON = 10            # sessions after a decision
NEED = 200              # sessions of history a case needs
KEEP_DAYS = 365
K, MIN_CASES = 10, 5
MAX_DIST = 1.0          # mean distance per feature, in standard deviations
FEATURES = ("week", "month", "quarter", "from50", "from200", "underHigh", "range", "marketMonth", "marketFrom200")


def _path(state) -> Path:
    return Path(state) / "learned" / "cases.json"


def _load(p: Path, d):
    try:
        return json.loads(p.read_text())
    except Exception:  # noqa: BLE001
        return d


def features(stock: list[float], market: list[float]) -> list[float] | None:
    """The numbers of a case, from daily closes up to the day before. None without NEED sessions of both."""
    from .dailybars import range_pct
    if len(stock) < NEED or len(market) < NEED:
        return None

    def change(v, n):
        return v[-1] / v[-1 - n] - 1

    def from_average(v, n):
        return v[-1] / fmean(v[-n:]) - 1
    out = (change(stock, 5), change(stock, 20), change(stock, 60), from_average(stock, 50), from_average(stock, 200),
           stock[-1] / max(stock) - 1, range_pct(stock) or 0.0, change(market, 20), from_average(market, 200))
    return [round(x, 5) for x in out]


def _before(closes: dict[str, float], day: str) -> list[float]:
    return [closes[d] for d in sorted(closes) if d < day]


def _fetch(symbols: list[str]) -> dict[str, dict[str, float]]:
    from .dailybars import history
    return {s: dict(zip(b["d"], b["c"])) for s, b in history(symbols).items()}


def update(state, today: date | None = None, log=print, fetch=None) -> dict:
    """Rebuild the cases from the scorecard and the decision log."""
    from .decisions import calls
    from .grading import outcome
    from .mind import case_notes
    state = Path(state)
    today = today or datetime.now(ET).date()
    trades = [t for t in _load(state / "scorecard_live.json", {}).get("trades") or []
              if t.get("status") == "closed" and t.get("R") is not None and t.get("entry_date") and t.get("symbol")]
    decided = calls(state, (today - timedelta(days=KEEP_DAYS)).isoformat())
    symbols = {str(x["symbol"]).upper() for x in trades + decided}
    if not symbols:
        return dict(skipped="nothing to learn from yet")
    closes = (fetch or _fetch)(sorted(symbols | {"SPY"}))
    spy = closes.get("SPY")
    if not spy:
        return dict(skipped="no price data")
    notes, cases = case_notes(state), []

    def case(symbol, day, **result):
        vec = features(_before(closes.get(symbol) or {}, day), _before(spy, day))
        if vec:
            cases.append(dict(symbol=symbol, day=day, vec=vec, **result))
    for t in trades:
        sym, day = str(t["symbol"]).upper(), str(t["entry_date"])[:10]
        th = next((n for n in notes.get(sym, []) if n["opened"] and n["closed"] and n["opened"] <= day <= n["closed"]), {})
        case(sym, day, kind="trade", strategy=t.get("strategy"), R=float(t["R"]), why=th.get("why"), how=th.get("how"))
    for c in decided:
        ex = outcome(closes.get(c["symbol"]) or {}, spy, c["day"], HORIZON)
        if ex is not None:
            case(c["symbol"], c["day"], kind="decision", role=c["role"], verdict=c["verdict"], view=c["view"],
                 conf=c.get("conf"), excess=round(ex, 4), right=ex > 0 if c["view"] == "long" else ex <= 0)
    spread = [pstdev(col) or 1.0 for col in zip(*(c["vec"] for c in cases))] or [1.0] * len(FEATURES)
    p = _path(state)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(dict(at=today.isoformat(), features=FEATURES, spread=spread, cases=cases)))
    n = sum(c["kind"] == "trade" for c in cases)
    log(f"cases: {n} trades and {len(cases) - n} graded decisions")
    return dict(trades=n, decisions=len(cases) - n)


def similar(state, symbol: str, vec: list[float] | None = None) -> dict | None:
    """The past cases most like `symbol` today (or like `vec`), summarised for a prompt. None when there are too few."""
    db = _load(_path(state), {})
    if not db.get("cases"):
        return None
    if vec is None:
        from .dailybars import closes, ny_day
        sym, today = str(symbol).upper(), ny_day()
        got = closes(state, [sym, "SPY"], today)
        vec = features(_before(got[sym], today.isoformat()), _before(got["SPY"], today.isoformat()))
        if vec is None:
            return None
    near = sorted(((fmean(abs(a - b) / s for a, b, s in zip(vec, c["vec"], db["spread"])), i)
                   for i, c in enumerate(db["cases"])))
    close = [db["cases"][i] for d, i in near if d <= MAX_DIST]
    trades = [c for c in close if c["kind"] == "trade"][:K]
    decided = [c for c in close if c["kind"] == "decision"][:K]
    out = {}
    if len(trades) >= MIN_CASES:
        out["trades"] = dict(
            n=len(trades), avgR=round(fmean(c["R"] for c in trades), 2), wins=sum(c["R"] > 0 for c in trades),
            examples=[f"{c['symbol']} {c['day']} {c.get('strategy')} {c['R']:+.2f}R"
                      + (f" — owned because: {c['why'][:90]}; ended: {c.get('how')}" if c.get("why") else "")
                      for c in trades[:4]])
    if len(decided) >= MIN_CASES:
        by: dict = {}
        for c in decided:
            by.setdefault(c["view"], []).append(c["right"])
        out["claudeCalls"] = {v: f"{sum(r)}/{len(r)} right" for v, r in by.items()}
    return dict(meaning="past cases whose stock and market looked most like today's", **out) if out else None
