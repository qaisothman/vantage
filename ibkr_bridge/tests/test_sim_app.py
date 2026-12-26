"""The server the iPhone app talks to in a simulated run: its answers, and a whole day driven the way the app does it."""
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ibkr_bridge.sim import app
from ibkr_bridge.sim.inbox import NOT_HERE, Inbox
from ibkr_bridge.sim.run import EXPECTED

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def server(monkeypatch):
    """Without the network part: the answers only. The simulated day is 1 December."""
    monkeypatch.setattr(app, "_Local", lambda *a: type("Http", (), dict(server_address=("", 0), serve_forever=None))())
    return app.Server(Inbox(), lambda: datetime(2026, 12, 1, tzinfo=timezone.utc), 0)


ROWS = [dict(id="a", n=2, at="2026-12-01T10:00:00+00:00", read=False), dict(id="b", n=10, at=None, read=True),
        dict(id="c", n=1, at="2026-12-02T10:00:00+00:00", read=False)]


@pytest.mark.parametrize("query, ids", [
    ([("id", "eq.a")], "a"), ([("id", "neq.a")], "bc"), ([("id", 'in.("a",c)')], "ac"), ([("read", "eq.false")], "ac"),
    ([("n", "gt.2")], "b"), ([("at", "gte.2026-12-01T12:00:00Z")], "c"), ([("at", "is.null")], "b"),
    ([("order", "at.desc"), ("limit", "2")], "ca"), ([("id", "neq.b"), ("order", "at.asc")], "ac")])
def test_a_table_is_filtered_and_sorted(query, ids):
    assert "".join(r["id"] for r in app.select(ROWS, query)) == ids


def test_only_the_named_columns_are_sent():
    assert app.select(ROWS, [("select", "id,n"), ("limit", "1")]) == [dict(id="a", n=2)]


def test_an_unknown_filter_is_an_error():
    with pytest.raises(app.BadRequest):
        app.select(ROWS, [("id", "like.a%")])


def test_times_are_sent_on_the_clock_of_the_phone(server):
    server.inbox.publish("pulse", dict(asOf="2026-12-01T00:00:00+00:00", day="2026-12-01"))
    doc = server.read("bridge_docs", [("kind", "eq.pulse")])[0]["doc"]
    assert abs(datetime.fromisoformat(doc["asOf"]).timestamp() - time.time()) < 60 and doc["day"] == "2026-12-01"


def test_a_document_gets_a_new_time_only_when_it_changed(server, monkeypatch):
    times = iter([100.0, 200.0])
    monkeypatch.setattr("ibkr_bridge.sim.inbox.real_time", lambda: next(times))
    server.inbox.publish("pulse", {"a": 1})
    first = server.read("bridge_docs", [("select", "updated_at")])
    server.inbox.publish("pulse", {"a": 1})
    assert server.read("bridge_docs", [("select", "updated_at")]) == first
    server.inbox.publish("pulse", {"a": 2})
    assert server.read("bridge_docs", [("select", "updated_at")]) != first


def test_the_app_can_read_a_message_but_not_change_an_order(server):
    server.inbox.alert("Order", "body", "MSFT", push=True)
    (row,) = server.read("trade_notifications", [])
    server.write("PATCH", "trade_notifications", [("id", f"eq.{row['id']}")], dict(is_read=True))
    assert server.read("trade_notifications", [("is_read", "eq.true")])
    with pytest.raises(app.BadRequest):
        server.write("PATCH", "bridge_proposals", [], dict(status="approved"))


def test_a_button_that_needs_claude_says_so(server):
    (ask,) = server.write("POST", "bridge_requests", [], dict(kind="ask", symbol="MSFT"))
    (stop,) = server.write("POST", "bridge_requests", [], dict(kind="pause", symbol="ALL"))
    assert (ask["status"], ask["message"]) == ("error", NOT_HERE)
    (chain,) = server.write("POST", "bridge_requests", [], dict(kind="chain", symbol="MSFT", note=""))
    assert [r["id"] for r in server.inbox.requests_pending()] == [stop["id"]]
    assert [r["id"] for r in server.inbox.reads()] == [chain["id"]]


def test_what_the_owner_writes_is_kept(server):
    for text in ("one", "two"):
        server.write("POST", "journal_notes", [("on_conflict", "trade_key")], dict(trade_key="k", note=text))
    assert [r["note"] for r in server.read("journal_notes", [])] == ["two"]
    server.write("DELETE", "journal_notes", [("trade_key", "eq.k")], None)
    assert server.read("journal_notes", []) == []


def test_the_server_code_reads_the_split_the_owner_saved(server):
    assert server.inbox.sleeve_targets() is None
    split = dict(long=0.5, swing=0.3, cash=0.2)
    server.write("POST", "money_settings", [("on_conflict", "user_id")], dict(user_id="u", sleeve_targets=split))
    assert server.inbox.sleeve_targets() == split
    server.inbox.sleeve_targets_set(dict(split, swing=0.2, cash=0.3))
    (row,) = server.read("money_settings", [])
    assert row["sleeve_targets"]["cash"] == 0.3


def test_the_price_moves_only_when_a_move_is_offered(server):
    with pytest.raises(ValueError):
        server.call("simulation_move", dict(p_move="stop"))
    server.offer({"stop": "The price falls"})
    server.call("simulation_move", dict(p_move="stop"))
    assert server.chosen == "stop"


# ------------------------------------------------------------ a whole day, driven over HTTP
def test_a_day_with_the_app():
    """In processes of their own, because the tests have no network, not even to this computer."""
    days = {move: subprocess.Popen([sys.executable, "-m", "ibkr_bridge.tests.sim_phone", move], cwd=ROOT, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT) for move in ("stop", "gap")}
    for move, p in days.items():
        out = p.communicate(timeout=180)[0]
        assert p.returncode == 0 and "Problem" not in out and f"Result: {EXPECTED[move]}." in out, out


@pytest.mark.skipif(not (ROOT / "Vantage").exists(), reason="needs the repo")
def test_the_app_and_the_widgets_have_the_same_address_and_key():
    for f in ("Vantage/Services/VantageShared.swift", "VantageWidgets/VantageShared.swift"):
        text = (ROOT / f).read_text()
        assert f'"http://localhost:{app.PORT}"' in text and f'? "{app.KEY}"' in text
