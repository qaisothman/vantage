"""The server the iPhone app talks to in a simulated run.

It answers the requests the app sends to Supabase: read a table with filters, write a row, call a function. It listens
on this computer only. Orders, documents and messages come from the `Inbox`; an approval goes back into it and takes
the same way through the bridge as a real one. Everything else the app saves (notes, settings) is kept in
memory until the run ends.
"""
from __future__ import annotations

import json
import re
import socketserver
import threading
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

from .clock import real_time
from .inbox import Inbox

PORT, KEY = 8747, "simulation"                     # the same as in VantageShared.swift
OWNER = str(uuid.UUID(int=1))
MAX_ROWS = 1000
_ISO = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)")
_NOT_COLUMNS = ("select", "order", "limit", "offset", "on_conflict", "columns")


class BadRequest(ValueError):
    pass


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def _value(v) -> str:
    return "null" if v is None else str(v).lower() if isinstance(v, bool) else str(v)


def _order_of(a, b: str):
    """The pair to compare: as times, as numbers, or as text."""
    for read in (lambda x: datetime.fromisoformat(str(x).replace("Z", "+00:00")), float):
        try:
            x, y = read(a), read(b)
            return (x, y) if not isinstance(x, datetime) or (x.tzinfo is None) == (y.tzinfo is None) else (str(a), b)
        except ValueError:
            continue
    return str(a), b


def matches(row: dict, column: str, test: str) -> bool:
    """One filter as the app writes it: `eq.MSFT`, `in.(a,"b")`, `gte.2026-12-22T00:00:00Z`."""
    name, _, want = test.partition(".")
    have = row.get(column)
    if name in ("eq", "is"):
        return _value(have) == want
    if name == "neq":
        return _value(have) != want
    if name == "in":
        return _value(have) in [x.strip().strip('"') for x in want.strip("()").split(",")]
    if name in ("gt", "gte", "lt", "lte"):
        if have is None:
            return False
        a, b = _order_of(have, want)
        return {"gt": a > b, "gte": a >= b, "lt": a < b, "lte": a <= b}[name]
    raise BadRequest(f"the simulation doesn't know the filter {column}={test}")


def select(rows: list[dict], query: list[tuple[str, str]]) -> list[dict]:
    options = dict(query)
    for column, test in query:
        if column not in _NOT_COLUMNS:
            rows = [r for r in rows if matches(r, column, test)]
    for part in reversed(options.get("order", "").split(",") if options.get("order") else []):
        column, *how = part.split(".")
        rows = sorted(rows, key=lambda r: (r.get(column) is not None, _value(r.get(column))), reverse="desc" in how)
    rows = rows[:min(int(options.get("limit", MAX_ROWS)), MAX_ROWS)]
    columns = [c for c in options.get("select", "*").replace(" ", "").split(",") if c]
    return rows if "*" in columns or not columns else [{c: r.get(c) for c in columns} for r in rows]


class Server:
    """`lock` is held while the app is answered and while the simulated day moves."""

    def __init__(self, inbox: Inbox, now, port: int):
        self.inbox, self._now, self.lock = inbox, now, threading.RLock()
        self.problems: list[str] = []
        self.status: dict = dict(ready=False, clock="", day="", moves=[],
                                 result=None)      # what the app shows about the run
        self.chosen: str | None = None
        outer = self

        class Handler(_Handler):
            server_of = outer
        self._http = _Local(("127.0.0.1", port), Handler)
        self.port = self._http.server_address[1]
        self._thread = threading.Thread(target=self._http.serve_forever, name="app-server", daemon=True)

    def __enter__(self) -> "Server":
        self._thread.start()
        return self

    def __exit__(self, *_) -> None:
        self._http.shutdown()
        self._http.server_close()
        self._thread.join()

    def offer(self, moves: dict[str, str]) -> None:
        """What the price can do next: buttons in the app."""
        self.status["moves"] = [dict(key=k, label=v) for k, v in moves.items()]

    # ---------------------------------------------------------------- what the app reads
    def on_phone_time(self, rows):
        """The phone shows ages and countdowns with its own clock: "now" in the simulation becomes the phone's now."""
        ahead = timedelta(seconds=real_time() - self._now().timestamp())

        def move(m: re.Match) -> str:
            try:
                return (datetime.fromisoformat(m[0].replace("Z", "+00:00")) + ahead).astimezone(timezone.utc).isoformat()
            except ValueError:
                return m[0]
        return json.loads(_ISO.sub(move, json.dumps(rows, default=str)))

    def rows(self, table: str) -> list[dict]:
        box = self.inbox
        if table == "bridge_docs":
            return [dict(kind=k, updated_at=_iso(box.changed[k]), doc=doc) for k, doc in box.docs.items()]
        if table == "bridge_proposals":
            answer = dict(decision=None, decided_at=None)
            rows = [{**o, **{k: box.decided.get(i, answer)[k] for k in answer}} for i, o in box.orders.items()]
            return [dict(r, updated_at=_iso(box.changed[r["id"]])) for r in self.on_phone_time(rows)]
        if table == "trade_notifications":
            return self.on_phone_time([dict(
                id=a["id"], ticker=a["ticker"], notification_type="simulation", kind=a.get("kind"), book=a.get("book"),
                title=a["title"], body=a["body"], subtitle=None, priority=a["priority"], is_read=a.get("is_read", False),
                created_at=a["created_at"], action=a.get("action")) for a in box.alerts])
        if table == "bridge_requests":
            return list(box.requests.values())
        return box.tables.get(table, [])

    def read(self, table: str, query: list[tuple[str, str]]) -> list[dict]:
        rows = select(self.rows(table), query)
        if table == "bridge_docs":                 # after the filter: only the documents that are sent
            rows = [dict(r, doc=self.on_phone_time(r["doc"])) if "doc" in r else r for r in rows]
        return rows

    # ---------------------------------------------------------------- what the app writes
    def write(self, method: str, table: str, query: list[tuple[str, str]], body) -> list[dict]:
        tests = [(c, t) for c, t in query if c not in _NOT_COLUMNS]
        if table == "trade_notifications" and method == "PATCH":
            hit = {r["id"] for r in select(self.rows(table), tests)}
            for a in self.inbox.alerts:
                if a["id"] in hit:
                    a["is_read"] = bool(body.get("is_read"))
            return []
        new = body if isinstance(body, list) else [body]
        if table == "bridge_requests" and method == "POST":
            return [self.inbox.press(r["kind"], str(r.get("symbol") or ""), r.get("note"), r.get("amount_usd") or 0)
                    for r in new]
        if table.startswith("bridge_") or table == "trade_notifications":
            raise BadRequest(f"the app can't change {table}")
        rows = self.inbox.tables.setdefault(table, [])
        if method == "POST":
            keys = [k for k in dict(query).get("on_conflict", "").split(",") if k]
            out = []
            for r in new:
                old = next((x for x in rows if keys and all(x.get(k) == r.get(k) for k in keys)), None)
                if old is None:
                    old = dict(id=str(uuid.uuid4()), user_id=OWNER, created_at=_iso(real_time()))
                    rows.append(old)
                old.update(r)
                out.append(dict(old))
            return out
        hit = select(rows, tests)
        if method == "DELETE":
            self.inbox.tables[table] = [r for r in rows if r not in hit]
        else:
            for r in hit:
                r.update(body)
        return hit

    def call(self, name: str, body: dict):
        if name == "decide_proposal":
            qty = body.get("p_qty")
            return self.inbox.decide(body["p_id"], body["p_decision"], int(qty) if qty is not None else None,
                                     body.get("p_limit"), body.get("p_version"))
        if name == "widget_summary":
            return self.on_phone_time(self.inbox.docs.get("widget") or {})
        if name == "simulation_status":
            return self.status
        if name == "simulation_move":
            if body["p_move"] not in [m["key"] for m in self.status["moves"]]:
                raise ValueError("the price can't be moved now")
            self.chosen = body["p_move"]
            return None
        if name == "widget_key_set":
            return True
        raise BadRequest(f"the simulation has no function {name}")


class _Local(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self) -> None:                 # the parent looks up the computer's name, which the guard blocks
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class _Handler(BaseHTTPRequestHandler):
    server_of: Server
    protocol_version = "HTTP/1.1"

    def log_message(self, *_) -> None:
        pass

    def _send(self, code: int, body) -> None:
        data = b"" if body is None else json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _answer(self) -> None:
        s = self.server_of
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.headers.get("apikey") != KEY:      # a web page in a browser can't set this header
            return self._send(401, dict(message="this server is for the app in a simulated run"))
        url = urlsplit(self.path)
        path, query = url.path.removeprefix("/rest/v1/"), parse_qsl(url.query, keep_blank_values=True)
        if path == url.path:
            return self._send(404, dict(message=f"the simulation has no {url.path}"))
        try:
            with s.lock:
                if path.startswith("rpc/"):
                    out = s.call(path.removeprefix("rpc/"), json.loads(raw or b"{}"))
                    return self._send(204 if out is None else 200, out)
                read = self.command == "GET"
                rows = s.read(path, query) if read else s.write(self.command, path, query, json.loads(raw or b"null"))
        except (BadRequest, KeyError, TypeError) as e:
            s.problems.append(f"{self.command} {self.path[:120]}: {e!r}")
            return self._send(400, dict(message=str(e), code="SIM"))
        except ValueError as e:                    # the app asked for something that is no longer possible
            return self._send(400, dict(message=str(e), code="SIM"))
        if not read and "return=representation" not in (self.headers.get("Prefer") or ""):
            return self._send(201 if self.command == "POST" else 204, None)
        if "vnd.pgrst.object" in (self.headers.get("Accept") or ""):
            if len(rows) != 1:
                return self._send(406, dict(message=f"{len(rows)} rows", code="PGRST116"))
            rows = rows[0]
        self._send(200 if read else 201, rows)

    do_GET = do_POST = do_PATCH = do_DELETE = _answer
