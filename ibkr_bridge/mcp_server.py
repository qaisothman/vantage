"""Vantage as a private MCP tool server.

Any Claude that speaks MCP (Claude Code, Claude Desktop) can use the same tools the Vantage brain uses: market,
portfolio, orders at IBKR, total risk, the positions board, charts, business, option chains, events, headlines, the
swing desk's plans, Claude's own graded decisions, and the macro board. Private by construction: there is no public
endpoint. The server speaks MCP over stdio inside the `daily` container and is reached through the SSH key that only
the owner's Mac has (deploy/vantage-mcp.sh):

    claude mcp add vantage -- /path/to/vantage/deploy/vantage-mcp.sh

What an outside Claude may do here is narrower than the in-app brain: read everything, and PREPARE (a proposal
that waits for the owner's tap in Orders, an alert, a tripwire). Nothing that moves money or resting orders at
IBKR on its own (execute / modify / cancel / stops / switches / limits / restarts / rules): those stay in the
app, under the owner's tap.

Protocol: JSON-RPC 2.0, one message per line (MCP stdio transport): initialize, notifications/initialized, ping,
tools/list, tools/call. Everything the tools print goes to stderr so stdout carries only protocol messages.
"""
from __future__ import annotations

import contextlib
import json
import sys

PROTOCOL = "2025-06-18"
READ_PREFIX = ("get_",)
ALLOWED_EXTRA = {"list_alerts", "list_tripwires", "list_rules", "propose_order", "set_alert", "set_tripwire",
                 "team_review"}
INSTRUCTIONS = ("Vantage — the owner's trading system (real accounts at IBKR). Read anything; orders you propose "
                "are REAL-money proposals that wait for the owner's tap in the Vantage app — say so. Prices: get_quote "
                "(IBKR live). Before saying protection is fine, check get_positions.")


def allowed(name: str) -> bool:
    return name.startswith(READ_PREFIX) or name in ALLOWED_EXTRA


def tools() -> list[dict]:
    from .agent import TOOLS
    out = []
    for t in TOOLS:
        if t.get("name") and allowed(t["name"]):
            out.append(dict(name=t["name"], description=t.get("description", "")[:1800],
                            inputSchema=t.get("input_schema") or {"type": "object", "properties": {}}))
    return out


def handle(msg: dict, ctx) -> dict | None:
    """One JSON-RPC message -> the response (None for notifications)."""
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:                                   # a notification: nothing to answer
        return None
    try:
        if method == "initialize":
            v = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL
            res = dict(protocolVersion=v, capabilities={"tools": {"listChanged": False}},
                       serverInfo={"name": "vantage", "version": "2.0"}, instructions=INSTRUCTIONS)
        elif method == "ping":
            res = {}
        elif method == "tools/list":
            res = {"tools": tools()}
        elif method == "tools/call":
            p = msg.get("params") or {}
            name, args = p.get("name", ""), p.get("arguments") or {}
            if not allowed(name):
                res = dict(content=[{"type": "text", "text": f"{name} isn't available here — reading and preparing "
                                                             "only; the owner decides in the Vantage app."}], isError=True)
            else:
                from .agent import execute
                with contextlib.redirect_stdout(sys.stderr):
                    r = execute(ctx, name, args)
                err = isinstance(r, dict) and "error" in r and len(r) == 1
                res = dict(content=[{"type": "text", "text": json.dumps(r, default=str)[:120_000]}], isError=err)
        else:
            return dict(jsonrpc="2.0", id=mid, error=dict(code=-32601, message=f"unknown method {method}"))
        return dict(jsonrpc="2.0", id=mid, result=res)
    except Exception as e:  # noqa: BLE001
        return dict(jsonrpc="2.0", id=mid, error=dict(code=-32603, message=str(e)[:300]))


def serve(cfg, bridge=None, remote=None, inp=None, out=None):
    from .agent import Ctx
    inp = inp or sys.stdin
    out = out or sys.stdout
    ctx = Ctx(cfg, bridge, remote, "MCP")
    ctx.job = "mcp"                                   # not 'ask': chat-only tools refuse
    for line in inp:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            out.write(json.dumps(dict(jsonrpc="2.0", id=None, error=dict(code=-32700, message="parse error"))) + "\n")
            out.flush()
            continue
        for m in (msg if isinstance(msg, list) else [msg]):
            r = handle(m, ctx)
            if r is not None:
                out.write(json.dumps(r, default=str) + "\n")
                out.flush()
