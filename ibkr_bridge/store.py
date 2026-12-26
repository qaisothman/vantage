"""SQLite store for proposals and an append-only event log (the audit trail)."""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import trace

ET = ZoneInfo("America/New_York")

# proposed -> approved -> submitted -> filled | cancelled | inactive
# proposed -> rejected | expired ; any -> error
OPEN_STATUSES = ("proposed",)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def session_expiry(created: datetime) -> datetime:
    """
    A proposal is only valid until the next 16:00 ET close. Prices move; an
    unapproved idea from yesterday must be re-proposed, never sent stale.
    """
    et = created.astimezone(ET)
    close = et.replace(hour=16, minute=0, second=0, microsecond=0)
    if et >= close:
        close += timedelta(days=1)
    while close.weekday() >= 5:   # skip Saturday/Sunday
        close += timedelta(days=1)
    return close.astimezone(timezone.utc)


class Store:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(str(path), timeout=30)   # watcher + protect + jobs share it
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS proposals (
            id TEXT PRIMARY KEY, created_at TEXT, expires_at TEXT, status TEXT,
            intent TEXT, violations TEXT, order_refs TEXT, submitted_at TEXT,
            updated_at TEXT, message TEXT);
        CREATE TABLE IF NOT EXISTS events (
            ts TEXT, proposal_id TEXT, kind TEXT, detail TEXT);
        CREATE INDEX IF NOT EXISTS ix_events_pid_kind ON events (proposal_id, kind);
        CREATE INDEX IF NOT EXISTS ix_proposals_status_created ON proposals (status, created_at);
        CREATE INDEX IF NOT EXISTS ix_proposals_created ON proposals (created_at);
        """ + trace.SCHEMA)

    # ---- writes ----
    def add(self, intent: dict, violations: list[str], now: datetime | None = None) -> dict:
        now = now or now_utc()
        pid = uuid.uuid4().hex[:8]
        status = "rejected" if violations else "proposed"
        self.db.execute("INSERT INTO proposals VALUES (?,?,?,?,?,?,?,?,?,?)", (
            pid, now.isoformat(), session_expiry(now).isoformat(), status, json.dumps(intent),
            json.dumps(violations), "[]", None, now.isoformat(),
            "; ".join(violations) if violations else ""))
        self.log(pid, status, violations or intent, now)
        trace.made(self.db, pid, intent)                 # which run of Claude it came out of
        self.db.commit()
        return self.get(pid)

    def set_expiry(self, pid: str, when: datetime):
        """Keep an unapproved proposal valid past today's close (dipbuyer: an entry tapped in the evening or
        before the next open still matches the tested rule — next-open fills worked too)."""
        self.db.execute("UPDATE proposals SET expires_at=? WHERE id=?", (when.isoformat(), pid))
        self.db.commit()

    def set_intent(self, pid: str, intent: dict, now: datetime | None = None):
        """Replace a proposal's intent (only for adding exit protection to an already-held option)."""
        self.db.execute("UPDATE proposals SET intent=?, updated_at=? WHERE id=?",
                        (json.dumps(intent), (now or now_utc()).isoformat(), pid))
        self.db.commit()

    def set_status(self, pid: str, status: str, message: str = "", order_refs: list | None = None,
                   now: datetime | None = None):
        now = now or now_utc()
        cur = self.get(pid)
        refs = order_refs if order_refs is not None else cur["order_refs"]
        sub = now.isoformat() if status == "submitted" else cur["submitted_at"]
        self.db.execute("UPDATE proposals SET status=?, message=?, order_refs=?, submitted_at=?, updated_at=? "
                        "WHERE id=?", (status, message, json.dumps(refs), sub, now.isoformat(), pid))
        self.log(pid, status, message, now)
        self.db.commit()

    def log(self, pid: str, kind: str, detail, now: datetime | None = None):
        self.db.execute("INSERT INTO events VALUES (?,?,?,?)",
                        ((now or now_utc()).isoformat(), pid, kind,
                         detail if isinstance(detail, str) else json.dumps(detail)))

    def expire_stale(self, now: datetime | None = None) -> list[str]:
        now = now or now_utc()
        stale = [r["id"] for r in self.list(statuses=OPEN_STATUSES)
                 if datetime.fromisoformat(r["expires_at"]) <= now]
        for pid in stale:
            self.set_status(pid, "expired", "not approved before the session close", now=now)
        return stale

    # ---- reads ----
    def events_for(self, pid: str, kind: str | None = None) -> list[dict]:
        q, a = "SELECT * FROM events WHERE proposal_id=?", [pid]
        if kind:
            q += " AND kind=?"; a.append(kind)
        out = []
        for r in self.db.execute(q + " ORDER BY ts, rowid", a).fetchall():
            d = dict(r)
            try:
                d["detail"] = json.loads(d["detail"])
            except (TypeError, ValueError):
                pass
            out.append(d)
        return out

    def get(self, pid: str) -> dict | None:
        r = self.db.execute("SELECT * FROM proposals WHERE id=?", (pid,)).fetchone()
        return self._row(r) if r else None

    def for_request(self, rid: str) -> list[dict]:
        """The orders made for one request of the app (a button), newest first."""
        return [self._row(r) for r in self.db.execute(
            "SELECT * FROM proposals WHERE json_extract(intent, '$.meta.request')=? ORDER BY created_at DESC, rowid DESC",
            (str(rid),)).fetchall()]

    def list(self, statuses: tuple | None = None, limit: int | None = None) -> list[dict]:
        """limit: by default every order with these statuses, or the last 100 of all."""
        if limit is None:
            limit = -1 if statuses else 100
        q, args = "SELECT * FROM proposals", []
        if statuses:
            q += f" WHERE status IN ({','.join('?' * len(statuses))})"
            args = list(statuses)
        q += " ORDER BY created_at DESC, rowid ASC LIMIT ?"    # same-second rows: write order, as before the index
        return [self._row(r) for r in self.db.execute(q, args + [limit]).fetchall()]

    def orders_today(self, now: datetime | None = None) -> int:
        today = (now or now_utc()).astimezone(ET).date()
        n = 0
        for r in self.db.execute("SELECT submitted_at FROM proposals WHERE submitted_at IS NOT NULL"):
            if datetime.fromisoformat(r["submitted_at"]).astimezone(ET).date() == today:
                n += 1
        return n

    @staticmethod
    def _row(r) -> dict:
        d = dict(r)
        for k in ("intent", "violations", "order_refs"):
            d[k] = json.loads(d[k]) if d[k] else ([] if k != "intent" else {})
        return d
