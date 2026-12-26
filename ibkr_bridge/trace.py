"""The trace: what Claude saw, what it asked for, what the code did, and which order came out of it.

One trace is one run: a job, a chat question, one check of an order. It is a tree of spans:

    invoke_agent chat                      the run
      chat claude-…                        one request to Claude: model, tokens, cost, stop reason, the new messages
      execute_tool propose_order           one tool call: arguments and result

Each span is saved when it starts and again when it ends, before the next one starts. After a crash the last span has
no end, and the ones before it are complete. The spans are in the same database as the orders (ibkr.db), and Store.add
writes an order and its link to the span that made it in one transaction. So `python -m ibkr_bridge trace <order id>`
shows an order from the first request to the IBKR order: Claude's calls, the checks, the approval and the fill.

The attribute names are the OpenTelemetry GenAI ones (their status is "Development", so they can still change); names
that start with `vantage.` are ours. Nothing is sent anywhere.

Roles of a link: made (the order came out of this span), planned (an earlier run set the alert, tripwire or plan that made
it), reviewed / checked (Claude judged the order in this span).

A trace that can't be saved never stops an order or a stop: the reason goes to .state/ai/trace_error.json, and the system
check reports it.
"""
from __future__ import annotations

import functools
import hashlib
import json
import secrets
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS spans (
    span_id TEXT PRIMARY KEY, trace_id TEXT NOT NULL, parent_span_id TEXT, name TEXT NOT NULL,
    started_at TEXT NOT NULL, ended_at TEXT, status TEXT, attributes TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS span_texts (hash TEXT PRIMARY KEY, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS order_spans (
    proposal_id TEXT NOT NULL, span_id TEXT NOT NULL, trace_id TEXT NOT NULL, role TEXT NOT NULL, order_version TEXT,
    at TEXT NOT NULL, PRIMARY KEY (proposal_id, span_id, role));
CREATE INDEX IF NOT EXISTS ix_spans_trace ON spans (trace_id);
CREATE INDEX IF NOT EXISTS ix_order_spans_trace ON order_spans (trace_id);
"""
KEEP_DAYS = 30               # like the captured calls; the traces of an order are kept with the order
VALUE_MAX = 60_000           # characters of one argument, result or message list
RAISE = False                # the tests set it: there a trace that can't be saved is a failure

_run: ContextVar[dict | None] = ContextVar("vantage_trace", default=None)      # {trace, open: [span ids], last}
_origin: ContextVar[str | None] = ContextVar("vantage_trace_origin", default=None)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _value(x) -> str:
    s = x if isinstance(x, str) else json.dumps(x, default=str, ensure_ascii=False)
    return s if len(s) <= VALUE_MAX else s[:VALUE_MAX] + f" …[cut, {len(s)} characters]"


@contextmanager
def _db(state):
    db = sqlite3.connect(str(Path(state) / "ibkr.db"), timeout=5)
    try:
        db.executescript(SCHEMA)
        with db:
            yield db
    finally:
        db.close()


def _save(state, fn) -> None:
    try:
        Path(state).mkdir(parents=True, exist_ok=True)
        with _db(state) as db:
            fn(db)
    except (sqlite3.Error, OSError) as e:
        if RAISE:
            raise
        try:
            from .files import write
            write(Path(state) / "ai" / "trace_error.json", json.dumps(dict(at=_now(), why=str(e)[:200])))
        except OSError:
            pass


# ---------------------------------------------------------------- spans
@contextmanager
def run(state, name: str, **attributes):
    """The trace of one run. Inside another run it is a span of that one. The span is saved with the first thing that
    happens in it, so a job that never asks Claude leaves nothing."""
    cur = _run.get()
    if cur is not None:
        with span(state, name, attributes) as a:
            yield a
        return
    me = dict(trace=secrets.token_hex(16), open=[], last=None, root=(name, dict(attributes)), saved=False)
    token = _run.set(me)
    status = "Ok"
    try:
        yield me["root"][1]
    except BaseException as e:
        status = "Error"
        me["root"][1]["error.type"] = type(e).__name__
        raise
    finally:
        _run.reset(token)
        if me["saved"]:
            _save(state, lambda db: _end(db, me["open"][0], status, me["root"][1]))


def traced(name: str, **attributes):
    """The decorated function is one run. Its first argument is the bridge or the settings."""
    def deco(fn):
        @functools.wraps(fn)
        def inner(first, *a, **kw):
            with run(getattr(first, "cfg", first).state_path, name, **attributes):
                return fn(first, *a, **kw)
        return inner
    return deco


def _root(state, me: dict) -> None:
    if me["saved"]:
        return
    sid, (name, attributes) = secrets.token_hex(8), me["root"]
    me["saved"], me["open"] = True, [sid]
    _save(state, lambda db: (prune(db), _start(db, sid, me["trace"], None, name, attributes)))


def _start(db, sid, trace, parent, name, attributes) -> None:
    db.execute("INSERT INTO spans VALUES (?,?,?,?,?,?,?,?)",
               (sid, trace, parent, name, _now(), None, None, json.dumps(attributes, default=str)))


def _end(db, sid, status, attributes) -> None:
    db.execute("UPDATE spans SET ended_at=?, status=?, attributes=? WHERE span_id=?",
               (_now(), status, json.dumps(attributes, default=str), sid))


@contextmanager
def span(state, name: str, attributes: dict):
    """One step. The caller adds what it learns to the dictionary it gets."""
    me = _run.get()
    if me is None:
        with run(state, name, **attributes) as a:
            _root(state, _run.get())
            yield a
        return
    _root(state, me)
    sid, parent, a, status = secrets.token_hex(8), me["open"][-1], dict(attributes), "Ok"
    _save(state, lambda db: _start(db, sid, me["trace"], parent, name, a))
    me["open"].append(sid)
    try:
        yield a
    except BaseException as e:
        status = "Error"
        a["error.type"] = type(e).__name__
        a.setdefault("vantage.error", str(e)[:300])
        raise
    finally:
        me["open"].remove(sid)
        me["last"] = sid
        if a.pop("vantage.failed", None):
            status = "Error"
        _save(state, lambda db: _end(db, sid, status, a))


def _content(messages: list) -> list:
    """Messages as they are kept: a picture is a note, a tool's answer is in the tool's own span."""
    out = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            c = [dict(type="image", note="not kept") if b.get("type") == "image"
                 else dict(type="tool_result", tool_use_id=b.get("tool_use_id")) if b.get("type") == "tool_result"
                 else {k: v for k, v in b.items() if k not in ("cache_control", "signature")}
                 for b in c if isinstance(b, dict)]
        out.append(dict(role=m.get("role"), content=c))
    return out


def chat(state, post, body: dict, key, seen: int = 0) -> dict:
    """One request to Claude, as a span. `seen`: how many of the messages an earlier span of this run already holds."""
    from .ai import usage_cost
    system = "\n".join(b.get("text", "") for b in body.get("system") or [])
    texts = {hashlib.sha256(t.encode()).hexdigest()[:16]: t
             for t in (system, json.dumps(body.get("tools") or [], default=str)) if t}
    first, *rest = list(texts) or [""]
    a = {"gen_ai.operation.name": "chat", "gen_ai.provider.name": "anthropic", "gen_ai.request.model": body["model"],
         "gen_ai.request.max_tokens": body.get("max_tokens"),
         "vantage.effort": (body.get("output_config") or {}).get("effort"), "vantage.system": first,
         "vantage.tools": (rest or [None])[0],
         "gen_ai.input.messages": _value(_content(body["messages"][seen:]))}
    with span(state, f"chat {body['model']}", a) as s:
        _save(state, lambda db: db.executemany("INSERT OR IGNORE INTO span_texts VALUES (?,?)", texts.items()))
        r = post(body, key)
        us = r.get("usage") or {}
        read, wrote = int(us.get("cache_read_input_tokens") or 0), int(us.get("cache_creation_input_tokens") or 0)
        s.update({"gen_ai.response.id": r.get("id"), "gen_ai.response.model": r.get("model"),
                  "gen_ai.response.finish_reasons": [r.get("stop_reason")],
                  "gen_ai.usage.input_tokens": int(us.get("input_tokens") or 0) + read + wrote,
                  "gen_ai.usage.output_tokens": int(us.get("output_tokens") or 0),
                  "gen_ai.usage.cache_read.input_tokens": read, "gen_ai.usage.cache_write.input_tokens": wrote,
                  "vantage.cost_usd": round(usage_cost(body["model"], us), 6),
                  "gen_ai.output.messages": _value(_content([dict(role="assistant", content=r.get("content") or [])]))})
        return r


def tool(state, block: dict, call, shown=_value):
    """One tool call, as a span. shown(answer) = the text Claude gets. An answer with an `error` marks the span as failed."""
    with span(state, f"execute_tool {block['name']}",
              {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": block["name"],
               "gen_ai.tool.call.id": block.get("id"), "gen_ai.tool.call.arguments": _value(block.get("input") or {})}) as s:
        out = call()
        s["gen_ai.tool.call.result"] = shown(out)
        if isinstance(out, dict) and out.get("error"):
            s.update({"error.type": "tool_error", "vantage.failed": True})
        return out


# ---------------------------------------------------------------- orders
def here() -> str | None:
    """Where this run is now, as text to keep with an alert or a plan: its order comes later, from another run."""
    me = _run.get()
    if me is None or not me["saved"]:
        return None
    return f"{me['trace']}/{me['open'][-1] if len(me['open']) > 1 else me['last'] or me['open'][0]}"


@contextmanager
def follow(ref: str | None):
    """Orders made inside also carry the run that planned them."""
    token = _origin.set(ref or None)
    try:
        yield
    finally:
        _origin.reset(token)


def _link(db, pid: str, ref: str | None, role: str, version: str | None) -> None:
    trace, _, sid = str(ref or "").partition("/")
    if sid:
        db.execute("INSERT OR IGNORE INTO order_spans VALUES (?,?,?,?,?,?)", (pid, sid, trace, role, version, _now()))


def made(db, pid: str, intent: dict) -> None:
    """Called by Store.add inside the transaction that writes the order."""
    from .orderversion import order_version
    v = order_version(intent)
    _link(db, pid, _origin.get(), "planned", v)
    _link(db, pid, here(), "made", v)


def judged(state, ps: list[dict], role: str) -> None:
    """Claude just judged these orders: link them to that call, with the version it saw."""
    from .orderversion import order_version
    ref = here()
    if ref:
        _save(state, lambda db: [_link(db, p["id"], ref, role, order_version(p["intent"])) for p in ps])


# ---------------------------------------------------------------- reading
def prune(db, now: datetime | None = None) -> int:
    """Drop old traces that no order came out of."""
    cut = ((now or datetime.now(timezone.utc)) - timedelta(days=KEEP_DAYS)).isoformat()
    n = db.execute("DELETE FROM spans WHERE started_at < ? AND trace_id NOT IN (SELECT trace_id FROM order_spans)",
                   (cut,)).rowcount
    if n:
        db.execute("DELETE FROM span_texts WHERE hash NOT IN (SELECT json_extract(attributes, '$.\"vantage.system\"') "
                   "FROM spans WHERE name LIKE 'chat %') AND hash NOT IN (SELECT COALESCE(json_extract(attributes, "
                   "'$.\"vantage.tools\"'), '') FROM spans WHERE name LIKE 'chat %')")
    return n


def spans(state, trace_id: str) -> list[dict]:
    with _db(state) as db:
        db.row_factory = sqlite3.Row
        return [dict(r, attributes=json.loads(r["attributes"])) for r in db.execute(
            "SELECT * FROM spans WHERE trace_id=? ORDER BY rowid", (trace_id,))]


def links(state, pid: str | None = None, trace_id: str | None = None) -> list[dict]:
    with _db(state) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute(
            "SELECT * FROM order_spans WHERE proposal_id=? OR trace_id=? ORDER BY rowid", (pid, trace_id))]


def recent(state, n: int = 20) -> list[dict]:
    with _db(state) as db:
        db.row_factory = sqlite3.Row
        return [dict(r, attributes=json.loads(r["attributes"])) for r in db.execute(
            "SELECT * FROM spans WHERE parent_span_id IS NULL ORDER BY rowid DESC LIMIT ?", (n,))]


def _line(s: dict) -> str:
    a = s["attributes"]
    out = s["started_at"][11:19] + "  " + s["name"]
    if a.get("gen_ai.operation.name") == "chat":
        out += (f"  in {a.get('gen_ai.usage.input_tokens', 0)} out {a.get('gen_ai.usage.output_tokens', 0)} tokens"
                f"  ${a.get('vantage.cost_usd', 0):.4f}"
                f"  {', '.join(map(str, a.get('gen_ai.response.finish_reasons') or []))}")
    if a.get("gen_ai.tool.name"):
        out += "  " + str(a.get("gen_ai.tool.call.arguments"))[:120]
    if s["status"] is None:
        return out + "  NOT FINISHED"
    return out + (f"  ERROR {a.get('vantage.error') or a.get('error.type')}" if s["status"] == "Error" else "")


def show_trace(state, trace_id: str) -> list[str]:
    rows, depth, out = spans(state, trace_id), {}, []
    orders: dict = {}
    for x in links(state, trace_id=trace_id):
        orders.setdefault(x["span_id"], []).append(f"{x['role']} order {x['proposal_id']} (version {x['order_version']})")
    for s in rows:
        d = depth[s["span_id"]] = depth.get(s["parent_span_id"], -1) + 1
        out.append("  " * d + _line(s))
        out += ["  " * (d + 1) + "-> " + x for x in orders.get(s["span_id"], [])]
    return out


def show_order(store, state, pid: str) -> list[str]:
    """One order from Claude's first request to the fill."""
    p = store.get(pid)
    if not p:
        return []
    out = [f"ORDER {pid}  {p['intent'].get('type')} {p['intent'].get('symbol')}  {p['status']}"]
    seen: list = []
    for x in links(state, pid=pid):
        if x["trace_id"] not in seen:
            seen.append(x["trace_id"])
            out += ["", f"{x['role'].upper()} in trace {x['trace_id']}"]
            out += ["  " + ln for ln in show_trace(state, x["trace_id"])]
    if not seen:
        out += ["", "no Claude call made or judged this order: a rule or the owner did"]
    out += ["", "THE ORDER"]
    for e in store.events_for(pid):
        d = e["detail"]
        if e["kind"] == "proposed":
            d = ""
        said = d if isinstance(d, str) else json.dumps(d, default=str)
        out.append(f"  {str(e['ts'])[11:19]}  {e['kind']}  {said}".rstrip()[:240])
    if p["order_refs"]:
        out.append(f"  IBKR order {', '.join(map(str, p['order_refs']))}, reference {pid}")
    return out
