"""The iPhone app and Supabase, in memory.

Only the request itself is replaced (`Remote._rpc`). Everything around it is the real code: what goes to the app, which
messages ring, and how a decision comes back through `remote.process`.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from ..remote import Remote
from .clock import real_time

# The app's buttons that work here: the bridge answers the first group. The second group only writes a page; on a server
# that is a process of its own (pages.answer). The other buttons need Claude or a log-in at IBKR.
BUTTONS, READS = ("sell_now", "control", "pause", "resume", "close_all"), ("chain",)
CHANGED = "This order changed after you opened it. Look at it again."
NOT_HERE = "Not available in the simulation."


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Inbox(Remote):
    def __init__(self, state_path=None):
        super().__init__("memory:", "", "")
        self.state_path = state_path
        self.orders: dict[str, dict] = {}                 # what the Orders screen shows
        self.docs: dict[str, dict] = {}
        self.published: dict[str, str] = {}               # document -> when it was last written
        self.alerts: list[dict] = []
        self.answers: list[dict] = []                     # what the bridge said after each decision
        self.unanswered: set[str] = set()                 # functions with no stand-in
        self.decided: dict[str, dict] = {}                # the owner's answer to each order
        self.requests: dict[str, dict] = {}               # the app's buttons
        self.tables: dict[str, list[dict]] = {}           # what the owner wrote in the app: notes, settings
        self.changed: dict[str, float] = {}               # document or order -> when it last changed (real time)
        self._decisions: dict[str, dict] = {}

    def decide(self, order_id: str, decision: str, qty: int | None = None, limit: float | None = None,
               version: str | None = None) -> None:
        """A tap in the app: 'approve' or 'reject' (decide_proposal in supabase/migrations)."""
        if decision not in ("approve", "reject"):
            raise ValueError(decision)
        if self.orders[order_id]["status"] not in ("proposed", "approved", "submitted"):
            raise ValueError(f"order {order_id} is {self.orders[order_id]['status']}")
        if decision == "approve" and version != self.orders[order_id]["version"]:
            raise ValueError(CHANGED)
        self._decisions[order_id] = self.decided[order_id] = dict(
            id=order_id, decision=decision, decided_qty=qty, decided_limit=limit, decided_at=_now(),
            decided_version=version)
        self.changed[order_id] = real_time()

    def press(self, kind: str, symbol: str = "", note: str | None = None, amount_usd: float = 0) -> dict:
        """A button in the app. -> its row, which the bridge answers"""
        row = dict(id=str(uuid.uuid4()), kind=kind, symbol=symbol, note=note, amount_usd=amount_usd, created_at=_now(),
                   status="pending", message=None)
        if kind not in BUTTONS + READS:
            row.update(status="error", message=NOT_HERE)
        self.requests[row["id"]] = row
        return row

    def waiting(self, kind: str | None = None) -> list[dict]:
        return [r for r in self.orders.values() if r["status"] == "proposed" and kind in (None, r["type"])]

    def busy(self) -> bool:
        """Is there an answer or a button the bridge hasn't handled, or an order on its way?"""
        return bool(self._decisions or self.requests_pending()
                    or any(o["status"] in ("approved", "submitted") for o in self.orders.values()))

    def _rpc(self, fn: str, body: dict):
        handler = getattr(self, f"_on_{fn}", None)
        if handler is None:
            self.unanswered.add(fn)
            return None
        return handler(**{k.removeprefix("p_"): v for k, v in body.items() if k != "p_secret"})

    def _on_bridge_sync(self, rows):
        new = [r["id"] for r in rows if r["id"] not in self.orders]
        for r in rows:
            if self.orders.get(r["id"]) != r:
                self.orders[r["id"]] = dict(r)
                self.changed[r["id"]] = real_time()
        return {"new": len(new)}

    def _on_bridge_decisions(self):
        return [dict(d) for d in self._decisions.values()]          # each one stays until the bridge answers it

    def _on_bridge_ack(self, id, status, message):
        self._decisions.pop(id, None)
        if status == "proposed":                          # it waits for a new answer
            self.decided.pop(id, None)
        self.answers.append(dict(id=id, status=status, message=message))
        if id in self.orders:
            self.orders[id].update(status=status, message=message)
            self.changed[id] = real_time()

    def _on_bridge_requests_pending(self):
        return [dict(r) for r in self.requests.values() if r["status"] == "pending" and r["kind"] not in READS]

    def reads(self) -> list[dict]:
        return [r for r in self.requests.values() if r["status"] == "pending" and r["kind"] in READS]

    def _on_bridge_request_done(self, id, status, message, proposal_id=None):
        self.requests[id].update(status=status, message=message)

    def _on_bridge_docs_ages(self):
        return dict(self.published)

    def _on_intel_recent(self):
        return self.tables.get("intel", [])

    def _on_intel_add(self, note):
        self.tables.setdefault("intel", []).append({**note, "created_at": _now()})

    def _on_bridge_sleeve_targets(self):
        return next((r.get("sleeve_targets") for r in self.tables.get("money_settings", [])), None)

    def _on_bridge_sleeve_targets_set(self, targets):
        rows = self.tables.setdefault("money_settings", [])
        if not rows:
            rows.append({})
        rows[0].update(sleeve_targets=targets, updated_at=_now())
        return targets

    def _on_bridge_publish(self, kind, doc):
        doc = json.loads(json.dumps(doc, default=str))    # a copy, as it arrives over the network
        if self.docs.get(kind) != doc:
            self.changed[kind] = real_time()
        self.docs[kind], self.published[kind] = doc, _now()

    def _on_bridge_docs_get(self, kinds):
        return {k: self.docs[k] for k in kinds if k in self.docs}

    def _on_bridge_alert(self, title, body, ticker, priority, silent=False, **more):
        self.alerts.append(dict(id=str(uuid.uuid4()), created_at=_now(), title=title, body=body, ticker=ticker,
                                priority=priority, rings=not silent, **more))
