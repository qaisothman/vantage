"""mcp_server.py: Vantage's tools over MCP stdio — read + prepare only."""
import io
import json

from ibkr_bridge import mcp_server
from ibkr_bridge.config import Config


def _run(tmp_path, msgs):
    out = io.StringIO()
    mcp_server.serve(Config(state_dir=str(tmp_path)), None, None,
                     inp=io.StringIO("\n".join(json.dumps(m) for m in msgs) + "\n"), out=out)
    return [json.loads(l) for l in out.getvalue().splitlines()]


def test_handshake_list_and_call(tmp_path):
    from ibkr_bridge import decisions
    decisions.record(tmp_path, "desk", "AAPL", "take", "fits")
    r = _run(tmp_path, [
        dict(jsonrpc="2.0", id=1, method="initialize", params=dict(protocolVersion="2025-06-18", capabilities={},
                                                                   clientInfo=dict(name="t", version="1"))),
        dict(jsonrpc="2.0", method="notifications/initialized"),
        dict(jsonrpc="2.0", id=2, method="tools/list"),
        dict(jsonrpc="2.0", id=3, method="tools/call", params=dict(name="get_decisions", arguments={})),
        dict(jsonrpc="2.0", id=4, method="tools/call", params=dict(name="modify_order", arguments={"id": "x"})),
        dict(jsonrpc="2.0", id=5, method="tools/call", params=dict(name="cancel_order", arguments={})),
        dict(jsonrpc="2.0", id=6, method="nope"),
    ])
    assert [m["id"] for m in r] == [1, 2, 3, 4, 5, 6]                  # no answer to the notification
    assert r[0]["result"]["serverInfo"]["name"] == "vantage"
    names = {t["name"] for t in r[1]["result"]["tools"]}
    assert {"get_positions", "get_decisions", "propose_order", "get_market"} <= names
    assert not names & {"modify_order", "cancel_order", "manage_stop", "set_switch", "restart_service",
                        "set_limit", "cancel_working_order", "protect_option", "forget_rule"}
    got = json.loads(r[2]["result"]["content"][0]["text"])
    assert got["latest"][0]["symbol"] == "AAPL"
    assert r[3]["result"]["isError"] and "the owner decides" in r[3]["result"]["content"][0]["text"]
    assert r[5]["error"]["code"] == -32601
