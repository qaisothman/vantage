"""Audit trail off the trading server.

Every event of every REAL-money order (proposed, reviewed, approved — by whom —, submitted, filled, stopped,
cancelled, resized, Claude said no…) lives in the server's sqlite store (events table). That answers "why did X
happen" only while the server is alive. The watcher ships new rows (outbox pattern: by sqlite rowid,
at-least-once, the RPC ignores duplicates) to Supabase `audit_events` (RPC bridge_audit_add, owner-only RLS, 180
days kept), so the record survives the server and the app / Claude can read it from anywhere. Paper events stay
local (noise).
State .state/audit/shipped.json {rowid}.
"""
from __future__ import annotations

import json
import time as _time
from pathlib import Path

BATCH = 400
EVERY_S = 60
_LAST = {"t": 0.0}


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def _by(kind: str, detail) -> str | None:
    text = detail if isinstance(detail, str) else json.dumps(detail, default=str)
    if kind in ("approved", "override", "resized", "repriced") or "by " in text[:200]:
        for who in ("Owner", "standing approval", "Claude", "kill switch", "autopilot"):
            if who.lower() in text.lower():
                return who
    return None


def pending(store, after: int, limit: int = BATCH) -> list[dict]:
    """New events (rowid > after) of REAL-money proposals, oldest first."""
    rows = store.db.execute(
        "SELECT e.rowid, e.ts, e.proposal_id, e.kind, e.detail, p.intent FROM events e "
        "LEFT JOIN proposals p ON p.id = e.proposal_id WHERE e.rowid > ? ORDER BY e.rowid LIMIT ?",
        (int(after), int(limit))).fetchall()
    out = []
    for rowid, ts, pid, kind, detail, intent in rows:
        try:
            it = json.loads(intent) if intent else {}
        except Exception:  # noqa: BLE001
            it = {}
        try:
            det = json.loads(detail) if detail and str(detail)[:1] in "[{\"" else detail
        except Exception:  # noqa: BLE001
            det = detail
        live = it.get("account") == "live"
        out.append(dict(rowid=rowid, at=ts, pid=pid, kind=kind, live=live, symbol=it.get("symbol"),
                        type=it.get("type"), account=it.get("ibkr_account") or ("live" if live else "paper"),
                        by=_by(kind, det), detail=det if isinstance(det, (dict, list)) else {"text": str(det)[:2000]}))
    return out


def ship(store, remote, state, force: bool = False, log=print) -> int:
    """Watcher: push new real-money events to Supabase. -> rows sent."""
    if remote is None or (not force and _time.time() - _LAST["t"] < EVERY_S):
        return 0
    _LAST["t"] = _time.time()
    p = Path(state) / "audit" / "shipped.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    st = _load(p, {})
    after = int(st.get("rowid") or 0)
    if not after:                                    # first run: start from the last 3 days, not the whole history
        try:
            r = store.db.execute("SELECT min(rowid) FROM events WHERE ts >= datetime('now', '-3 days')").fetchone()
            after = max(0, int(r[0] or 1) - 1)
        except Exception:  # noqa: BLE001
            after = 0
    rows = pending(store, after)
    if not rows:
        return 0
    live = [{k: v for k, v in r.items() if k != "live"} for r in rows if r["live"]]
    if live:
        remote._rpc("bridge_audit_add", {"p_secret": remote.secret, "p_rows": live})
    st["rowid"] = rows[-1]["rowid"]
    st["at"] = rows[-1]["at"]
    st["sent"] = int(st.get("sent") or 0) + len(live)
    p.write_text(json.dumps(st))
    return len(live)
