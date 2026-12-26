"""One plain-words plan per real holding.

Built from positions.build (what is really at IBKR + what each rule wants), Claude's last decision on the name
(decisions log) and hands-off. Published as bridge_docs 'holdings' (remote.publish_docs) -> the app's ticker page ("The
plan for <symbol>"), which shows in advance why the system would sell.

Per holding: stop at IBKR (price, shares, distance), what sells it (each rule in one line), who owns it, Claude's last
call, problems.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .positions import FUND

LAST_CALL_DAYS = 14        # Claude's last decision on a name is shown for this long


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def _f(x, d=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def _px(x: float) -> str:
    return f"{x:,.2f}"


def _drop(spy: float, qqq: float) -> str:
    return f"SPY {spy:.0%} or QQQ {qqq:.0%}"


def _owner_label(owner: str | None) -> str:
    if not owner or owner == "system":
        return "The system bought it"
    if owner == "yours":
        return "You opened it"
    try:
        from .scorecard import label_of
        return f"Bought by {label_of(owner)}"
    except Exception:  # noqa: BLE001
        return f"Bought by {owner}"


def build(state, store=None, now: datetime | None = None) -> dict:
    from . import positions
    from .crash import QQQ_CRASH, QQQ_SHOCK, SPY_CRASH, SPY_SHOCK
    from .room import BREATH_CLOSES
    state = Path(state)
    now = now or datetime.now(timezone.utc)
    board = positions.build(state, store, now)
    since = (now - timedelta(days=LAST_CALL_DAYS)).isoformat()
    last_call: dict[str, dict] = {}
    try:
        from .decisions import load as dload
        for d in dload(state, since):
            s = str(d.get("symbol") or "").upper()
            if s:
                last_call[s] = d                 # log is in time order -> the last one wins
    except Exception:  # noqa: BLE001
        pass

    rows = []
    for r in board.get("stocks") or []:
        sym = r["symbol"]
        qty, avg, last = _f(r.get("qty")), _f(r.get("avg")), _f(r.get("last"))
        stop = r.get("stopAtIBKR")
        quiet = r.get("kind") == FUND
        plan: dict = dict(symbol=sym, qty=qty, avg=avg, last=last, pnlPct=r.get("pnlPct"),
                          pnlUsd=round((last - avg) * qty, 2) if avg else None,
                          kind=r.get("kind"), owner=r.get("owner"), ownerLabel=_owner_label(r.get("owner")))
        if stop:
            plan["stop"] = dict(price=stop, qty=r.get("stopQty"), pct=round((stop / last - 1) * 100, 1) if last else None,
                                lossUsd=round((stop - avg) * _f(r.get("stopQty")), 2) if avg else None,
                                note="Rests at IBKR — in regular hours it sells even if the server is down")
        elif not quiet:
            plan["stop"] = None
        # what moves the stop next
        plan["next"] = [dict(now=False, does=f"new position: no automatic raise toward cost for its first {BREATH_CLOSES} "
                                             "closes, only emergencies, Claude or your word")] \
            if r.get("room") and not quiet and not r.get("handsOff") else []
        # what sells it
        sells = []
        if stop:
            n = _f(r.get("stopQty"))
            sells.append(dict(rule="stop", line=f"Trades under {_px(stop)} → IBKR's stop sells "
                                                 f"{n:g} share{'s' if n != 1 else ''}"))
        for w in r.get("wanted") or []:
            rule = w.get("rule")
            if rule == "earnings gap guard":
                sells.append(dict(rule="earnings", line=f"{w['action'].capitalize()} → {w['why']}"))
            if rule == "shock / crash protocol":
                sells.append(dict(rule="shock", line=f"Shock day ({_drop(SPY_SHOCK, QQQ_SHOCK)}) → sold first"))
        if not quiet:
            sells.append(dict(rule="crash", line=f"Crash day ({_drop(SPY_CRASH, QQQ_CRASH)}) → Claude decides: "
                                                  "hold, trim or sell"))
        if r.get("handsOff"):
            sells.insert(0, dict(rule="hands off", line="Hands off: no automatic sells or stop moves — only "
                                                         "emergencies and your tap"))
        plan["sellsIf"] = sells
        d = last_call.get(sym)
        if d:
            plan["claude"] = dict(at=d.get("at"), role=d.get("role"), verdict=d.get("verdict"),
                                  why=str(d.get("why") or "")[:300])
        probs = [p for p in r.get("problems") or [] if p.get("severity") in ("danger", "warn")]
        if probs:
            plan["problems"] = [p.get("what") for p in probs]
        if r.get("handsOff"):
            plan["handsOff"] = True
        rows.append(plan)

    opts = []
    for o in board.get("options") or []:
        ex = o.get("restingExits") or []
        opts.append(dict(contract=o.get("contract"), qty=o.get("qty"), avg=o.get("avg"),
                         exits=[f"{e.get('type')} {e.get('stop') or e.get('limit')} × {_f(e.get('qty')):g}" for e in ex],
                         line=("Exit rests at IBKR" if ex else "Exits watched by the system (no order resting)")))
    return dict(at=now.isoformat(timespec="seconds"), headline=board.get("headline"), stocks=rows, options=opts)


def publish(state, store, remote, now=None) -> dict:
    doc = build(state, store, now)
    try:
        remote.publish("holdings", doc)
    except Exception as e:  # noqa: BLE001
        print(f"holdings doc: {e}")
    return doc
