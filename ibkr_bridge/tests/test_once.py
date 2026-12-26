"""A button or a chat action is carried out once, also when the server stops before it could answer."""
import json
from datetime import timedelta

import pytest

from ibkr_bridge import chatops, control, files, live
from ibkr_bridge.models import Position
from ibkr_bridge.store import Store
from ibkr_bridge.tests.test_control import BUY, NOW, bridge
from ibkr_bridge.tests.test_sending import Killed

NEE = Position("NEE", "STK", 100, 90, 100)


class App:
    """The app's buttons: a request stays until it is answered."""

    def __init__(self, *requests):
        self.waiting, self.answers, self.dead = {r["id"]: r for r in requests}, [], False

    def requests_pending(self):
        return list(self.waiting.values())

    def request_done(self, rid, status, message, proposal_id=None):
        if self.dead:
            raise Killed
        self.waiting.pop(rid)
        self.answers.append((status, message))

    def alert(self, *a, **k):
        pass


def press(b, app):
    return live.process_requests(b, app, now=NOW, only=live.URGENT_KINDS)


@pytest.fixture
def real(tmp_path, monkeypatch):
    monkeypatch.setattr("ibkr_bridge.ai.quotes", lambda syms: {s: {"bid": 100.0} for s in syms})
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(
        {"all_positions": [dict(symbol="NEE", sec_type="STK", qty=100, account="U1")]}))
    b, _, broker = bridge(tmp_path, live_positions=[NEE])
    return b, broker


def test_sell_now_sells_once_when_its_answer_was_lost(real):
    b, broker = real
    app = App(dict(id="r1", kind="sell_now", symbol="NEE", note="40"))
    app.dead = True
    with pytest.raises(Killed):
        press(b, app)
    app.dead = False
    press(b, app)
    assert [o[0]["intent"]["qty"] for o in broker.orders.values()] == [40]
    assert app.answers == [("done", "submitted: SELL 40 NEE LMT 99.80")]
    app.waiting["r2"] = dict(id="r2", kind="sell_now", symbol="NEE", note="40")            # a second tap is a second order
    press(b, app)
    assert len(broker.orders) == 2


def test_sell_now_waits_for_the_lookup(real, monkeypatch):
    b, broker = real
    app = App(dict(id="r1", kind="sell_now", symbol="NEE", note="40"))
    place = broker.place

    def die(intent, ref):
        place(intent, ref)
        raise Killed
    with monkeypatch.context() as m:
        m.setattr(broker, "place", die)
        with pytest.raises(Killed):
            press(b, app)
    press(b, app)
    assert not app.answers and len(broker.orders) == 1                        # not known yet: no answer, no second order
    b.refresh(NOW)
    press(b, app)
    assert app.answers == [("done", "submitted: SELL 40 NEE LMT 99.80")] and len(broker.orders) == 1


def test_close_everything_goes_on_where_it_stopped(tmp_path, monkeypatch):
    pos = [Position(s, "STK", 10, 90, 100) for s in ("AAPL", "MSFT", "GOOGL")]
    b, broker, _ = bridge(tmp_path, pos)
    request, place = dict(id="r1", kind="close_all", symbol="paper", amount_usd=0), broker.place

    def die(intent, ref):
        if intent["symbol"] == "MSFT":
            raise Killed
        return place(intent, ref)
    with monkeypatch.context() as m:
        m.setattr(broker, "place", die)
        with pytest.raises(Killed):
            press(b, App(request))
    broker.fill(next(iter(broker.orders)), 99.0)                             # AAPL is sold meanwhile
    broker.state.positions.pop(0)
    b.refresh(NOW + timedelta(minutes=2))
    app = App(request)
    press(b, app)
    assert sorted(o[0]["intent"]["symbol"] for o in broker.orders.values()) == ["AAPL", "GOOGL"]
    status, message = app.answers[0]    # MSFT's sending was interrupted: the owner decides
    assert status == "error" and "sent 2 close(s); 1 not sent: MSFT" in message


def test_close_everything_has_no_limit_on_the_number_of_orders(tmp_path):
    b, broker, _ = bridge(tmp_path)
    for i in range(130):
        p = b.store.add(dict(BUY, symbol=f"S{i}"), [], NOW + timedelta(seconds=i))
        if i % 2:
            broker.place(p["intent"], p["id"])
            b.store.set_status(p["id"], "submitted", now=NOW)
    control.close_all(b, "paper", "r1", NOW, log=lambda *_: None)
    assert not b.store.list(("proposed",))
    assert all(o[0]["status"] == "Cancelled" for o in broker.orders.values())


def test_one_order_that_can_not_be_cancelled_does_not_keep_the_others(tmp_path, monkeypatch):
    b, broker, _ = bridge(tmp_path)
    ids = [b.approve(b.propose(dict(BUY, symbol=s), now=NOW)["id"], lambda *_: True, now=NOW, by="Owner")["id"]
           for s in ("MSFT", "GOOGL")]
    cancel = broker.cancel_ref
    monkeypatch.setattr(broker, "cancel_ref", lambda ref: cancel(ref) if ref != ids[1] else 1 / 0)
    done = control.close_all(b, "paper", "r1", NOW, log=lambda *_: None)
    assert broker.orders[ids[0]][0]["status"] == "Cancelled" and f"cancelling {ids[1]} failed" in done["notes"][0]


# ---------------------------------------------------------------- what the owner asks in the chat
def order(b):
    p = b.propose(dict(BUY, account="live", purpose="sleeve"), now=NOW)
    assert p["status"] == "proposed", p["message"]
    return b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")["id"]


def test_a_chat_action_survives_a_crash(real, monkeypatch, tmp_path):
    b, broker = real
    pid = order(b)
    chatops.queue(tmp_path, "cancel", pid)
    with monkeypatch.context() as m:
        m.setattr(broker, "cancel_ref", lambda *_: (_ for _ in ()).throw(Killed()))
        with pytest.raises(Killed):
            chatops.process(b, log=lambda *_: None)
    assert broker.orders[pid][0]["status"] == "Submitted"
    assert chatops.process(b, log=lambda *_: None)[0].startswith("Cancelled")
    assert broker.orders[pid][0]["status"] == "Cancelled" and chatops.process(b, log=lambda *_: None) == []


def test_a_cancel_that_was_done_before_the_crash_is_reported_as_done(real, monkeypatch, tmp_path):
    b, _ = real
    chatops.queue(tmp_path, "cancel", order(b))
    with monkeypatch.context() as m:
        m.setattr(chatops, "_remember", lambda *_: (_ for _ in ()).throw(Killed()))
        with pytest.raises(Killed):
            chatops.process(b, log=lambda *_: None)
    assert chatops.process(b, log=lambda *_: None)[0].startswith("Cancelled")


def test_an_action_that_stops_the_server_twice_is_given_back(real, monkeypatch, tmp_path):
    b, broker = real
    chatops.queue(tmp_path, "cancel", order(b))
    monkeypatch.setattr(broker, "cancel_ref", lambda *_: (_ for _ in ()).throw(Killed()))
    for _ in range(chatops.MAX_TRIES):
        with pytest.raises(Killed):
            chatops.process(b, log=lambda *_: None)
    assert "Check it in the IBKR app" in chatops.process(b, log=lambda *_: None)[0]
    assert chatops.process(b, log=lambda *_: None) == []


def test_a_file_is_replaced_whole(tmp_path, monkeypatch):
    path = tmp_path / "control.json"
    files.write(path, "old")
    monkeypatch.setattr(files.os, "fsync", lambda *_: (_ for _ in ()).throw(Killed()))
    with pytest.raises(Killed):
        files.write(path, "new")
    assert path.read_text() == "old" and list(tmp_path.iterdir()) == [path]


def test_a_list_by_status_is_complete(tmp_path):
    store = Store(tmp_path / "t.db")
    for i in range(130):
        store.add(dict(BUY), [], NOW)
    assert len(store.list(("proposed",))) == 130 and len(store.list()) == 100
