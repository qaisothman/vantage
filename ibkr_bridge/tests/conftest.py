"""Shared test setup: nothing reaches the network or Claude in tests."""
import os
from datetime import date, timedelta

import pytest


def pytest_configure(config):
    for k in ("VANTAGE_SERVER", "VANTAGE_STATE", "VANTAGE_IBKR_CONFIG", "VANTAGE_REMOTE", "VANTAGE_GATEWAY", "ANTHROPIC_API_KEY"):
        os.environ.pop(k, None)              # the server runs the tests of an update inside a container that has them
    config.addinivalue_line("markers", "whole_system: runs in a simulated day (sim/run.py), with no part of the code replaced")


def _whole(request) -> bool:
    return request.node.get_closest_marker("whole_system") is not None


@pytest.fixture(autouse=True)
def _no_market_data(monkeypatch, request):
    if _whole(request):                      # its market and its Claude are the simulation's
        return
    from ibkr_bridge import autojudge, corrisk, macro
    monkeypatch.setattr(autojudge, "judge", lambda *a, **k: (True, "ok (test stub)", "Claude", True))
    flat = lambda symbols: {s: {(date(2026, 1, 1) + timedelta(days=i)).isoformat(): 100.0 for i in range(90)} for s in symbols}
    monkeypatch.setattr(corrisk, "_fetch", flat)                     # a price history without any move
    from ibkr_bridge import mind
    monkeypatch.setattr(mind, "_fetch_bars", lambda symbols: {})
    from ibkr_bridge import agent
    monkeypatch.setattr(agent, "_plan_quote", lambda sym: None)      # plan prices are checked in test_alertbook.py
    from ibkr_bridge import assignrisk                    # dividends come from Yahoo — none in tests
    monkeypatch.setattr(assignrisk, "_fetch_div", lambda sym, today: None)

    def _no_net(*a, **k):
        raise RuntimeError("no network in tests")
    monkeypatch.setattr(macro, "_get", _no_net)
    # Without this stub the hedge of a crash day reads a real option chain. Tests that need a chain stub their own.
    from ibkr_bridge import chainview
    monkeypatch.setattr(chainview, "read", _no_net)


@pytest.fixture(autouse=True)
def _trace_must_be_saved(monkeypatch):
    """In production a trace that can't be saved is a reported gap; in the tests it is a failure."""
    from ibkr_bridge import trace
    monkeypatch.setattr(trace, "RAISE", True)


@pytest.fixture(autouse=True)
def _fewer_bigger_off(monkeypatch, request):
    """The smallest buy and the most holdings (LiveConfig) are off for tests whose sample orders are small;
    test_live_rules.py turns them back on."""
    if "test_live_rules" in request.node.nodeid or _whole(request):
        return
    from ibkr_bridge import risk
    monkeypatch.setattr(risk, "smallest_buy", lambda live_cfg: 0.0)
    monkeypatch.setattr(risk, "most_holdings", lambda live_cfg: 10 ** 6)


@pytest.fixture(autouse=True)
def _cost_check_off(monkeypatch, request):
    """The cost check (costgate.py) is off for tests whose sample orders are a few shares with tight stops;
    test_costgate.py keeps it on."""
    if "test_costgate" in request.node.nodeid or _whole(request):
        return
    from ibkr_bridge import costgate
    monkeypatch.setattr(costgate, "COST_R_MAX", float("inf"))


# ---------------------------------------------------------------- no network in tests
def _no_network(*a, **k):
    raise OSError("the tests have no network")


@pytest.fixture(autouse=True, scope="session")
def _offline():
    """Every outside call fails, so a test sees the same input on every machine. yfinance uses curl_cffi, which
    doesn't go through Python's sockets: it is blocked on its own."""
    import socket
    from curl_cffi import requests as curl
    mp = pytest.MonkeyPatch()
    for name in ("connect", "connect_ex"):
        mp.setattr(socket.socket, name, _no_network)
    mp.setattr(socket, "create_connection", _no_network)
    mp.setattr(socket, "getaddrinfo", _no_network)
    mp.setattr(curl.Session, "request", _no_network)
    mp.setattr(curl.AsyncSession, "request", _no_network)
    yield
    mp.undo()
