"""The Strategies page: every strategy and every protection in one list.

For each one: what it does, on or off (Controls switches, report-card cuts), its real results and its paper record (the
'evidence' document), what it holds now and how many of its orders wait for the owner.
-> bridge_docs 'strategies'.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .scorecard import label_of, strategy_of

GROUPS = [
    ("swing", "Swings", "Days to weeks, every buy has a stop"),
    ("income", "Income", "Options sold for their premium"),
    ("options", "Bought options", "The whole premium can be lost"),
    ("protect", "Protection", "Limits losses on what you hold"),
]

# strategy -> (group, what it does, its page in the app). The titles are the scorecard's.
INFO = {
    "swingdesk": ("swing", "Finds the breakouts of the strategy twice a day. Claude judges them, you tap.", "swing"),
    "ask": ("swing", "Orders you asked Claude for in the chat.", None),
    "claude": ("swing", "Buys Claude prepares in the daily rounds or after an alert.", None),
    "reentry": ("swing", "Buys back what the crash protocol sold, at the levels Claude planned.", "protection"),
    "csp": ("income", "Puts sold against cash, when you ask for them.", None),
    "covered_call": ("income", "Calls sold on shares you hold, when you ask for them.", None),
    "put_spread": ("income", "Put spreads sold when you ask for them.", None),
    "option": ("options", "Calls, puts and spreads you asked for.", None),
    "hedge": ("protect", "Index puts bought against your stocks.", "protection"),
}


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def _waiting(store) -> dict[str, int]:
    out: dict[str, int] = {}
    if store is None:
        return out
    try:
        rows = store.db.execute("SELECT intent FROM proposals WHERE status = 'proposed'").fetchall()
    except Exception:  # noqa: BLE001
        return out
    for (intent,) in rows:
        try:
            it = json.loads(intent or "{}")
        except Exception:  # noqa: BLE001
            continue
        m = it.get("meta") or {}
        if it.get("account") != "live" or m.get("desk_pending"):
            continue
        k = strategy_of(it)
        if k:
            out[k] = out.get(k, 0) + 1
    return out


def build(state, store=None, cfg=None, now: datetime | None = None) -> dict:
    state = Path(state)
    now = now or datetime.now(timezone.utc)
    from .sysctl import controls_doc
    ctl = controls_doc(state, store, cfg)
    modules = {r["key"]: r for r in ctl.get("modules") or []}
    guards = {k: r for k, r in modules.items() if r.get("group") == "protect"}
    switches = {r["key"]: r for r in (ctl.get("strategies") or []) + (ctl.get("features") or [])}
    ev = _load(state / "evidence" / "doc.json", {})
    paper = {r.get("key"): r for r in ev.get("strategies") or [] if r.get("key")}
    real = {r.get("key"): r for r in ev.get("realStrategies") or [] if r.get("key")}
    holds: dict[str, list] = {}
    try:
        from .holdingplan import build as hp
        for h in hp(state, store, now).get("stocks") or []:
            k = h.get("owner")
            if k:
                holds.setdefault(k, []).append(h["symbol"])
    except Exception:  # noqa: BLE001
        pass
    wait = _waiting(store)
    out = []
    for k in dict.fromkeys([*INFO, *guards, *switches, *real]):
        c = switches.get(k) or modules.get(k) or {}
        if k == "protect" or not k:
            continue                                     # the stops and exits themselves: the protection rows below
        group, what, page = INFO.get(k) or ("protect" if k in guards else "swing", c.get("what") or "",
                                            "protection" if k in guards else None)
        on, r, p = c.get("on", True), real.get(k), paper.get(k)
        status = ("Cut by the report card" if c.get("cut") else
                  f"Off — by {c.get('by') or 'Owner'}" if not on else "Running")
        row = dict(key=k, group=group, title=c.get("title") if k in guards else label_of(k), what=what,
                   page=page, on=on, switchable=bool(c), by=c.get("by"), why=c.get("why"), cut=bool(c.get("cut")),
                   status=status, holding=sorted(holds.get(k) or []), waiting=wait.get(k, 0))
        if r:
            row["real"] = {f: r.get(f) for f in ("closed", "open", "winRate", "pnl", "openPnl", "avgR")}
        if p:
            row["paper"] = {f: p.get(f) for f in ("closed", "pnl", "avgR", "verdict")}
        out.append(row)
    gi = {g[0]: i for i, g in enumerate(GROUPS)}
    out.sort(key=lambda x: (gi.get(x["group"], 9), not x["on"], -len(x["holding"]),
                            -((x.get("real") or {}).get("closed") or 0), x["title"]))
    running = sum(1 for x in out if x["on"] and not x["cut"])
    return dict(at=now.isoformat(timespec="seconds"), groups=[dict(key=a, title=b, what=c) for a, b, c in GROUPS],
                strategies=out, headline=f"{running} running · {len(out) - running} off")


def publish(state, store, remote, now=None) -> dict:
    cfg = None
    try:
        from .config import load_config
        cfg = load_config()
    except Exception:  # noqa: BLE001
        pass
    doc = build(state, store, cfg, now)
    try:
        remote.publish("strategies", doc)
    except Exception as e:  # noqa: BLE001
        print(f"strategies doc: {e}")
    return doc
