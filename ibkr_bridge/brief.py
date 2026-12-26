"""Daily brief at the US close: one push and a card in the app.

  P&L        paper and real, per strategy: open trades, unrealised P&L, what closed today, the change since the last brief
  did        what the system did today: orders placed, filled, refused
  alerts     the guard's alerts of today
  waiting    real-money orders that wait for the owner's tap
  tomorrow   what holds new trades back: the pause switch, the brake

Built from files already on disk; state: <state>/brief.json, and brief_hist.json for the change since the last brief.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

from .store import ET


def _side_totals(graded: list[dict], today: date) -> dict:
    t = dict(open=0, open_pnl=0.0, realised=0.0, closed_today=0, realised_today=0.0, by={})
    for g in graded:
        if g.get("status") not in ("open", "closed"):
            continue
        b = t["by"].setdefault(g["label"], dict(open=0, openPnl=0.0, closedToday=0, realisedToday=0.0, realised=0.0))
        if g["status"] == "open":
            t["open"] += 1; t["open_pnl"] += g["pnl"]; b["open"] += 1; b["openPnl"] += g["pnl"]
        else:
            t["realised"] += g["pnl"]; b["realised"] += g["pnl"]
            if g.get("exit_date") == today.isoformat():
                t["closed_today"] += 1; t["realised_today"] += g["pnl"]
                b["closedToday"] += 1; b["realisedToday"] += g["pnl"]
    return t


def _round(d):
    if isinstance(d, float):
        return round(d, 2)
    if isinstance(d, dict):
        return {k: _round(v) for k, v in d.items()}
    if isinstance(d, list):
        return [_round(v) for v in d]
    return d


def build(bridge, paper_graded: list[dict], live_graded: list[dict] | None, now: datetime) -> dict:
    from . import brake, control
    sp = bridge.cfg.state_path
    today = now.astimezone(ET).date()
    sides = {"paper": _side_totals(paper_graded, today)}
    if live_graded is not None and bridge.live_factory is not None:
        sides["live"] = _side_totals(live_graded, today)
    hist_p = sp / "brief_hist.json"
    hist = json.loads(hist_p.read_text()) if hist_p.exists() else {}
    prev = hist.get(max((k for k in hist if k < today.isoformat()), default=""), {})
    for name, s in sides.items():
        total = s["realised"] + s["open_pnl"]
        s["change"] = total - prev[name] if name in prev else None
        hist.setdefault(today.isoformat(), {})[name] = round(total, 2)
    hist_p.write_text(json.dumps(dict(sorted(hist.items())[-60:]), indent=1))

    did = []
    for p in bridge.store.list(limit=500):
        if datetime.fromisoformat(p["updated_at"]).astimezone(ET).date() != today:
            continue
        it, st = p["intent"], p["status"]
        if st in ("submitted", "filled", "rejected", "error"):
            side = "LIVE " if bridge.is_live(it) else ""
            did.append(f"{side}{st}: {(it.get('rationale') or it.get('type'))[:110]}"
                       + (f" — {p['message'][:80]}" if st in ("rejected", "error") and p.get("message") else ""))
    g = json.loads((sp / "guard.json").read_text()) if (sp / "guard.json").exists() else {}
    alerts = [a["title"] for a in g.get("log", []) if str(a.get("at", "")).startswith(today.isoformat())]
    waiting = [p["intent"].get("rationale", "")[:120] for p in bridge.store.list(statuses=("proposed",))
               if bridge.is_live(p["intent"])]
    ctl = control.load(sp)
    tomorrow = []
    for side in ("paper", "live"):
        if (ctl.get(side) or {}).get("paused"):
            tomorrow.append(f"{side.upper()} new trades PAUSED (kill switch) — resume in Controls")
    if brake.on(sp):
        tomorrow.append("The brake is ON: no new real trades until you resume in Controls")

    def money(x):
        return f"{'+' if x >= 0 else '−'}${abs(x):,.0f}"
    head = " · ".join(f"{n} {money(s['change'] if s['change'] is not None else s['realised_today'])} today"
                      for n, s in sides.items())
    body = []
    for n, s in sides.items():
        body.append(f"{n.title()}: {s['open']} open ({money(s['open_pnl'])}), {s['closed_today']} closed today "
                    f"({money(s['realised_today'])})")
    if waiting:
        body.append(f"{len(waiting)} live order(s) wait for your tap")
    if alerts:
        body.append(f"{len(alerts)} guard alert(s) today")
    doc = dict(date=today.isoformat(), headline=f"Day close: {head}", lines=body,
               sides={n: dict(open=s["open"], openPnl=s["open_pnl"], realised=s["realised"],
                              closedToday=s["closed_today"], realisedToday=s["realised_today"], change=s["change"],
                              strategies=[dict(label=k, **v) for k, v in sorted(s["by"].items())])
                      for n, s in sides.items()},
               did=did[:25], alerts=alerts, waiting=waiting, tomorrow=tomorrow)
    doc = _round(doc)
    (sp / "brief.json").write_text(json.dumps(doc, indent=1, default=str))
    return doc


def send(remote, doc: dict, state: Path | None = None):
    """One ring per day: reruns of the end-of-day block update the card, not the phone."""
    mark = Path(state) / f"brief-sent-{doc['date']}" if state else None
    if mark is not None and mark.exists():
        return
    remote.alert(doc["headline"][:160], "\n".join(doc["lines"]), "BRIEF", "normal", "brief")
    if mark is not None:
        mark.write_text(doc["headline"])
        for old in sorted(Path(state).glob("brief-sent-*"))[:-5]:
            old.unlink(missing_ok=True)
