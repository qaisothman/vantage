"""The report card: is anything working?

Per strategy, on paper and with real money, from the graded trades of scorecard.py: closed trades, win rate, average R,
expectancy, profit factor, the deepest fall of the closed-trade P&L, the difference to the same money in SPY, the t-stat of
the mean R, and a verdict:

  too early   under MIN_EARLY closed trades
  losing      loses per trade, t <= -1            cut: no new real-money openings (cut_reason, Bridge._check)
  promising   earns per trade, t >= 1
  proven      MIN_PROVEN closed trades, t >= 2, ahead of SPY
  unclear     everything else

run() is called after every close and publishes the document 'evidence' with how Claude's calls did (grading.py).
"""
from __future__ import annotations

import json
import math
from datetime import date
from pathlib import Path

from .files import Unreadable, read, write

MIN_EARLY = 10
MIN_PROVEN = 30
NEVER_CUT = {"protect", "hedge", None, ""}


# ------------------------------------------------------------------ strategy stats
def stats(trades: list[dict]) -> dict:
    closed = sorted([t for t in trades if t.get("status") == "closed"], key=lambda t: t.get("exit_date") or "")
    opened = [t for t in trades if t.get("status") == "open"]
    n = len(closed)
    pnl = [float(t["pnl"]) for t in closed]
    rs = [float(t["R"]) for t in closed if t.get("R") is not None]
    wins = [p for p in pnl if p > 0]
    losses = [p for p in pnl if p <= 0]
    eq = peak = dd = 0.0
    for p in pnl:
        eq += p
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    mean_r = sum(rs) / len(rs) if rs else None
    sd = (sum((r - mean_r) ** 2 for r in rs) / (len(rs) - 1)) ** 0.5 if len(rs) > 1 else None
    t = mean_r / sd * math.sqrt(len(rs)) if (sd and sd > 0) else None
    spy = sum(float(x.get("spy") or 0) for x in closed)
    out = dict(closed=n, open=len(opened), winRate=(len(wins) / n) if n else None,
               pnl=round(sum(pnl), 2), openPnl=round(sum(float(x.get("pnl") or 0) for x in opened), 2),
               expectancy=round(sum(pnl) / n, 2) if n else None,
               avgR=round(mean_r, 2) if mean_r is not None else None, tStat=round(t, 2) if t is not None else None,
               profitFactor=round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
               avgWin=round(sum(wins) / len(wins), 2) if wins else None,
               avgLoss=round(sum(losses) / len(losses), 2) if losses else None,
               maxDrawdown=round(dd, 2), edge=round(sum(pnl) - spy, 2) if n else None,
               avgDays=round(sum(float(x.get("days") or 0) for x in closed) / n, 1) if n else None)
    out["verdict"], out["why"] = verdict(out)
    out["needed"] = max(0, MIN_PROVEN - n)
    return out


def verdict(s: dict) -> tuple[str, str]:
    n, t, e = s["closed"], s.get("tStat"), s.get("expectancy")
    if n < MIN_EARLY:
        return "too early", f"{n} closed — needs {MIN_EARLY}+ before any read, {MIN_PROVEN} to trust it"
    if e is not None and e < 0 and (t is None or t <= -1):
        return "losing", f"loses ${-e:,.0f} per trade on average (t {t})"
    if n >= MIN_PROVEN and t is not None and t >= 2 and (s.get("edge") or 0) > 0:
        return "proven", f"{s['avgR']}R per trade, t {t}, ahead of SPY by ${s['edge']:,.0f}"
    if e is not None and e > 0 and t is not None and t >= 1:
        return "promising", f"+${e:,.0f}/trade, t {t} — keep running until {MIN_PROVEN} closed"
    return "unclear", f"no clear result yet (expectancy {'$%+.0f' % e if e is not None else '—'}, t {t})"


# ------------------------------------------------------------------ the report
def _by_strategy(trades: list[dict]) -> list[dict]:
    groups: dict = {}
    for t in trades:
        groups.setdefault((t.get("strategy"), t.get("label")), []).append(t)
    return sorted([dict(label=label, key=key, **stats(v)) for (key, label), v in groups.items()],
                  key=lambda r: (-r["closed"], r["label"] or ""))


def build(paper: list[dict], live: list[dict], today: date) -> dict:
    paper, live = ([t for t in ts if t.get("status") in ("open", "closed")] for ts in (paper, live))
    rows, real = _by_strategy(paper), _by_strategy(live)
    n = {v: sum(1 for r in rows + real if r["verdict"] == v) for v in ("proven", "promising", "losing")}
    head = (f"{sum(r['closed'] for r in rows)} closed paper trades, {sum(r['closed'] for r in real)} real: "
            f"{n['proven']} proven, {n['promising']} promising, {n['losing']} losing")
    return dict(asOf=today.isoformat(), headline=head, real=stats(live) if live else None, strategies=rows,
                realStrategies=real, cut=cuts(rows, real))


def cuts(paper_rows: list[dict], real_rows: list[dict]) -> list[dict]:
    """The strategies whose record is losing, on paper or with real money."""
    out = {}
    for book, rows in (("paper", paper_rows), ("real", real_rows)):
        for r in rows:
            if r["verdict"] == "losing" and r["key"] not in NEVER_CUT:
                out[r["key"]] = dict(strategy=r["key"], label=r["label"], book=book, why=f"{book}: {r['why']}",
                                     closed=r["closed"])
    return list(out.values())


def save_cuts(state_dir, doc: dict, remote=None, log=print):
    """.state/evidence/cut.json {strategy: {why, since}} — Bridge._check refuses new real-money openings for them."""
    p = Path(state_dir) / "evidence" / "cut.json"
    try:
        old = read(p, {})
    except Unreadable:                    # every cut is decided again here: a damaged file is replaced
        old = {}
    new = {c["strategy"]: {**c, "since": old.get(c["strategy"], {}).get("since") or doc["asOf"]}
           for c in doc.get("cut") or []}
    write(p, json.dumps(new, indent=1))
    added = [k for k in new if k not in old]
    back = [k for k in old if k not in new]
    if remote is not None and (added or back):
        lines = [f"CUT {new[k]['label']}: {new[k]['why']}" for k in added] + \
                [f"BACK {old[k]['label']}: its record is no longer losing" for k in back]
        try:
            remote.alert("Report card: strategies " + ("cut" if added else "back"), "\n".join(lines), "EVIDENCE",
                         "normal", "review", book="real", route=False)
        except Exception as e:  # noqa: BLE001
            log(f"cut push failed: {e}")
    return new


def cut_reason(state_dir, intent: dict) -> str | None:
    """New real-money opening of a strategy the report card cut -> reason; exits, hedges and the owner's asks never."""
    if intent.get("account") != "live" or intent.get("type") not in ("stock_buy", "option_buy", "csp_open",
                                                                    "put_spread_open", "cc_open"):
        return None
    m = intent.get("meta") or {}
    if m.get("hedge") or m.get("asked"):
        return None
    c = read(Path(state_dir) / "evidence" / "cut.json", {}).get(m.get("strategy"))
    return f"strategy cut by the report card — {c['why']}" if c else None


def run(state_dir, paper: list[dict], live: list[dict] | None, today: date, remote=None, log=print) -> dict:
    sdir = Path(state_dir) / "evidence"
    sdir.mkdir(parents=True, exist_ok=True)
    doc = build(paper, live or [], today)
    try:
        save_cuts(state_dir, doc, remote, log)
    except Exception as e:  # noqa: BLE001
        log(f"evidence: cuts skipped ({e})")
    try:
        from .grading import grade_claude
        doc["claude"] = grade_claude(Path(state_dir), today)
    except Exception as e:  # noqa: BLE001
        log(f"evidence: Claude grading skipped ({e})")
    write(sdir / "doc.json", json.dumps(doc, default=str, indent=1))
    if remote is not None:
        remote.publish("evidence", doc)
    log(f"evidence: {doc['headline']}")
    return doc
