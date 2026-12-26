"""The walls of the simulation (sim/guard.py) and the app in memory (sim/inbox.py)."""
import os
import socket
import subprocess
import sys
from pathlib import Path

import ib_async
import pytest

from ibkr_bridge import ai, remote
from ibkr_bridge.broker import describe
from ibkr_bridge.config import Config
from ibkr_bridge.service import Bridge
from ibkr_bridge.sim import gateway, guard
from ibkr_bridge.sim.inbox import Inbox
from ibkr_bridge.store import Store

ROOT = Path(__file__).resolve().parents[2]
CLAUDE_AT = ("192.0.2.10", 443)                          # an address reserved for documentation


@pytest.fixture
def real_sockets(monkeypatch):
    """conftest.py blocks the socket functions for every test. Here they are back, so the guard has to do it. A gap in
    the guard could only reach a closed port on this machine or a reserved address."""
    import _socket
    monkeypatch.setattr(socket.socket, "connect", _socket.socket.connect)
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *a, **k: _socket.getaddrinfo(host, port, 0, 1))


@pytest.fixture
def walls(tmp_path, real_sockets):
    with guard.Guard(tmp_path) as g:
        yield g


# ------------------------------------------------------------ network and programs
def test_no_connection_leaves_the_process(walls):
    with pytest.raises(guard.Blocked):
        socket.socket().connect(("127.0.0.1", 9))
    with pytest.raises(guard.Blocked):
        socket.getaddrinfo("localhost", 443)
    assert walls.blocked == ["socket.connect ('127.0.0.1', 9)", "socket.getaddrinfo localhost"]


def test_a_web_request_is_blocked_in_a_fresh_process(tmp_path):
    code = f"""
import urllib.request
from ibkr_bridge.sim import guard
with guard.Guard({str(tmp_path)!r}) as g:
    try:
        urllib.request.urlopen("http://127.0.0.1:9/", timeout=1)
    except OSError as e:
        print(type(e.reason).__name__, g.blocked)
"""
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT)
    assert out.stdout.startswith("Blocked ['socket.getaddrinfo 127.0.0.1']"), out.stderr


def test_the_yahoo_library_is_blocked_too(walls):
    from curl_cffi import requests as curl
    with pytest.raises(guard.Blocked, match="GET http://127.0.0.1:9/"):
        curl.Session().request("GET", "http://127.0.0.1:9/")


def test_no_other_program_starts(walls):
    with pytest.raises(guard.Blocked):
        subprocess.Popen([sys.executable, "-c", "0"])
    with pytest.raises(guard.Blocked):
        os.system("true")


def test_everything_works_again_afterwards(tmp_path, real_sockets):
    home = os.environ.get("HOME")
    with guard.Guard(tmp_path):
        pass
    assert subprocess.run([sys.executable, "-c", "0"]).returncode == 0
    with pytest.raises(OSError) as e:                    # refused by the machine, not by the guard
        socket.socket().connect(("127.0.0.1", 9))
    assert not isinstance(e.value, guard.Blocked)
    assert os.environ.get("HOME") == home


def test_with_real_claude_only_its_address_is_open(tmp_path, monkeypatch, real_sockets):
    asked = []

    def dns(host, port, *a, **k):
        asked.append(host)
        sys.audit("socket.getaddrinfo", host, port, 0, 0, 0)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", CLAUDE_AT)]
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    with guard.Guard(tmp_path, claude=True) as g:
        assert socket.getaddrinfo(guard.CLAUDE, 443)[0][4] == CLAUDE_AT and asked == [guard.CLAUDE]
        guard._hook("socket.connect", (None, CLAUDE_AT))                   # allowed: no error
        for wrong in ((CLAUDE_AT[0], 80), ("127.0.0.1", 443)):
            with pytest.raises(guard.Blocked):
                guard._hook("socket.connect", (None, wrong))
        with pytest.raises(guard.Blocked):
            socket.getaddrinfo("localhost", 443)
        assert ai.saved_key() == "test-key" and len(g.blocked) == 3


def test_real_claude_needs_a_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        guard.Guard(tmp_path, claude=True).__enter__()
    assert guard._active is None


# ------------------------------------------------------------ settings and account
def test_your_settings_and_keys_are_hidden(tmp_path, monkeypatch):
    monkeypatch.setenv("VANTAGE_REMOTE", "/somewhere/remote.json")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a-real-key")
    with guard.Guard(tmp_path):
        assert Path.home() == tmp_path and os.path.expanduser("~/.vantage") == str(tmp_path / ".vantage")
        assert "VANTAGE_REMOTE" not in os.environ and ai.saved_key() == "scripted"
    assert ai.saved_key() == "a-real-key"


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    ex = gateway.Exchange({"SIM000001": 30_000, "DU1234567": 100_000}, {4001: "SIM000001", 4002: "DU1234567"})
    ex.tick("MSFT", 480.0)
    monkeypatch.setattr(ib_async, "IB", gateway.connection(ex))
    c = Config(state_dir=str(tmp_path / "state"))
    c.live.enabled = c.live.sleeve_enabled = True
    c.live.account = "SIM000001"
    return c


def test_only_a_simulated_account_starts(walls, cfg):
    guard.lock_account(cfg)
    cfg.live.roles = {"income": "U1234567"}
    with pytest.raises(guard.RealAccount):
        guard.lock_account(cfg)
    cfg.live.roles, cfg.live.account = {}, None
    with pytest.raises(guard.RealAccount):
        guard.lock_account(cfg)


def test_the_real_ibkr_connection_is_refused(walls, cfg, monkeypatch):
    from ib_async.ib import IB
    monkeypatch.setattr(ib_async, "IB", IB)
    with pytest.raises(guard.RealAccount, match="IBKR connection"):
        guard.lock_account(cfg)


def test_the_order_text_says_simulated_only_for_a_simulated_account():
    it = dict(type="stock_buy", symbol="MSFT", qty=7, limit=481.0, stop=465.0, account="live", purpose="sleeve")
    assert describe({**it, "ibkr_account": "SIM000001"})[0] == "LIVE ACCOUNT — SIMULATED"
    for other in ({}, {"ibkr_account": "U1234567"}, {"ibkr_account": None}):
        assert describe({**it, **other})[0] == "LIVE ACCOUNT — REAL MONEY"


# ------------------------------------------------------------ the app in memory
@pytest.fixture
def bridge(cfg):
    from ibkr_bridge.broker import IBKRBroker
    return Bridge(cfg, Store(cfg.state_path / "sim.db"), lambda ro: IBKRBroker(cfg, readonly=ro),
                  lambda ro, account=None: IBKRBroker(cfg, readonly=ro, live=True, account=account))


def propose(bridge):
    p = bridge.propose(dict(type="stock_buy", symbol="MSFT", qty=5, limit=470.0, stop=455.0, rationale="test"))
    assert p["status"] == "proposed", p["message"]
    return p["id"]


def test_a_decision_goes_through_the_real_code_and_is_answered_once(bridge):
    box = Inbox(bridge.cfg.state_path)
    pid = propose(bridge)
    remote.push(bridge, box)
    assert [o["id"] for o in box.waiting()] == [pid] and "BUY 5 MSFT" in " ".join(box.waiting()[0]["order_lines"])
    box.decide(pid, "reject")
    assert remote.process(bridge, box) == [(pid, "rejected")] and remote.process(bridge, box) == []
    assert box.orders[pid]["status"] == "rejected" and len(box.answers) == 1 and not box.waiting()
    with pytest.raises(ValueError):
        box.decide(pid, "approve")


def test_a_function_without_a_stand_in_is_noted(tmp_path):
    box = Inbox(tmp_path)
    assert box._rpc("no_such_function", {}) is None and box.unanswered == {"no_such_function"}
