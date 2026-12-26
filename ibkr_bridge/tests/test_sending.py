"""The process stops, or the connection drops, while an order is being sent: sending.py, on the simulated IBKR."""
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import ib_async
import pytest

from ibkr_bridge import locks, sending
from ibkr_bridge import remote as rm
from ibkr_bridge.broker import IBKRBroker
from ibkr_bridge.config import Config
from ibkr_bridge.service import Bridge
from ibkr_bridge.sim import gateway
from ibkr_bridge.sim.inbox import Inbox
from ibkr_bridge.store import Store

ACCT, PAPER = "SIM000001", "DU1234567"
START = datetime(2026, 12, 22, 10, 30, tzinfo=ZoneInfo("America/New_York"))
BUY = dict(type="stock_buy", symbol="MSFT", qty=5, limit=481.0, stop=470.0, rationale="20-day high", account="live",
           purpose="sleeve", ibkr_account=ACCT)


class Killed(BaseException):
    """The process is gone: no except clause of the server runs."""


class World:
    """One IBKR, one store on disk, one app. `server()` is a new server process on them."""

    def __init__(self, folder, monkeypatch):
        self.now, self.patch, self.told = START, monkeypatch, []
        self.ibkr = gateway.Exchange({ACCT: 30_000, PAPER: 100_000}, {4001: ACCT, 4002: PAPER}, now=lambda: self.now)
        self.ibkr.tick("MSFT", 490.0)                                        # the buy at 481 rests
        self.IB = gateway.connection(self.ibkr)
        monkeypatch.setattr(ib_async, "IB", self.IB)
        self.cfg = Config(state_dir=str(folder))
        self.cfg.live.enabled = self.cfg.live.sleeve_enabled = True
        self.cfg.live.account = ACCT
        self.app = Inbox(folder)
        self.server()

    def server(self):
        for key in list(locks._HELD):                                         # a dead process holds no locks
            locks.release_all(key)
        self.b = Bridge(self.cfg, Store(self.cfg.state_path / "ibkr.db"), lambda ro: IBKRBroker(self.cfg, readonly=ro),
                        lambda ro, account=None: IBKRBroker(self.cfg, readonly=ro, live=True, account=account))
        self.b.notify = lambda title, body, sym: self.told.append(title)
        return self.b

    def order(self, intent=BUY) -> str:
        p = self.b.propose(intent, now=self.now)
        assert p["status"] == "proposed", p["message"]
        rm.push(self.b, self.app, self.now)
        return p["id"]

    def tap(self, pid, decision="approve"):
        self.app.decide(pid, decision, version=self.app.orders[pid]["version"])

    def turn(self, seconds=0):
        self.now += timedelta(seconds=seconds)
        self.b.__dict__.pop("_lookup_at", None)
        rm.process(self.b, self.app, self.now)
        rm.push(self.b, self.app, self.now)

    def dies(self, when):
        """The next order kills the process 'before' or 'after' IBKR got it."""
        real = IBKRBroker._place_body

        def body(broker, intent, ref):
            if when == "after":
                real(broker, intent, ref)
            raise Killed
        self.patch.setattr(IBKRBroker, "_place_body", body)
        with pytest.raises(Killed):
            self.turn()
        self.patch.setattr(IBKRBroker, "_place_body", real)
        return self.server()

    def status(self, pid):
        return self.b.store.get(pid)["status"]

    def buys(self):
        return [t for t in self.ibkr.trades if t.order.action == "BUY"]


@pytest.fixture
def w(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_ibkr_has_the_order_after_a_crash(w):
    pid = w.order()
    w.tap(pid)
    w.dies("after")
    assert w.status(pid) == "approved" and not w.app.answers                  # saved before IBKR was called
    w.turn(1)
    assert w.status(pid) == "submitted" and len(w.buys()) == 1
    assert w.app.answers[-1]["status"] == "submitted" and "NOT SENT" not in w.app.answers[-1]["message"]
    assert w.b.store.get(pid)["order_refs"] == [str(t.order.orderId) for t in w.ibkr.trades]
    w.ibkr.tick("MSFT", 480.0)
    w.b.refresh(w.now)
    assert w.status(pid) == "filled"


def test_the_order_was_filled_before_the_restart(w):
    pid = w.order()
    w.tap(pid)
    w.dies("after")
    w.ibkr.tick("MSFT", 480.0)
    w.b.refresh(w.now + timedelta(seconds=5))
    assert w.status(pid) == "filled" and w.b.store.events_for(pid, "fill")[-1]["detail"]["qty"] == 5


def test_an_order_that_never_left_goes_back_to_the_owner(w):
    pid = w.order()
    w.tap(pid)
    w.dies("before")
    w.turn(5)
    assert w.status(pid) == "approved" and not w.app.answers                  # too early to be sure
    w.turn(60)
    assert w.status(pid) == "proposed" and not w.ibkr.trades
    assert w.app.answers[-1]["message"].startswith("NOT SENT") and "Approve it again" in w.app.answers[-1]["message"]
    for _ in range(3):
        w.turn(30)
        w.b.autopilot(w.now)
    assert not w.ibkr.trades                                                  # nothing sends it by itself
    w.tap(pid)
    w.turn(5)
    assert w.status(pid) == "submitted" and len(w.buys()) == 1


def test_a_new_tap_looks_it_up_once_more(w, monkeypatch):
    pid = w.order()
    w.tap(pid)
    w.dies("after")
    with monkeypatch.context() as m:
        m.setattr(IBKRBroker, "find_order", lambda *_: ([], []))              # IBKR doesn't list it yet
        w.turn(61)
        assert w.status(pid) == "proposed"
    w.tap(pid)
    w.turn(5)
    assert w.status(pid) == "submitted" and len(w.buys()) == 1


def test_no_answer_from_ibkr_is_not_a_no(w, monkeypatch):
    pid = w.order()
    w.tap(pid)
    w.dies("after")
    with monkeypatch.context() as m:
        m.setattr(w.IB, "reqCompletedOrders", lambda *a, **k: (_ for _ in ()).throw(TimeoutError()))
        for _ in range(3):
            w.turn(600)
        assert w.status(pid) == "approved" and not w.app.answers and len(w.told) == 1
        w.tap(pid, "reject")
        w.turn(5)
        assert w.status(pid) == "approved" and not w.app.answers              # the Reject waits for the answer too
    w.turn(5)
    assert w.buys()[0].orderStatus.status == "Cancelled"


def test_the_connection_drops_after_the_order_left(w, monkeypatch):
    pid = w.order()
    w.tap(pid)
    with monkeypatch.context() as m:
        place = w.IB.placeOrder

        def drop(ib, contract, order):
            place(ib, contract, order)
            if order.parentId:
                raise ConnectionError("Not connected")
        m.setattr(w.IB, "placeOrder", drop)
        w.turn()
    assert w.status(pid) == "approved" and not w.app.answers
    w.turn(5)
    assert w.status(pid) == "submitted" and len(w.buys()) == 1 and w.app.answers[-1]["status"] == "submitted"


def test_an_order_that_ibkr_refuses_is_an_error_at_once(w, monkeypatch):
    pid = w.order()
    w.tap(pid)
    monkeypatch.setattr(w.ibkr, "_refusal", lambda t: "no")
    w.turn()
    assert w.status(pid) == "error" and "IBKR rejected" in w.app.answers[-1]["message"]


def test_an_order_from_an_earlier_session(w):
    pid, other = w.order(), w.order(dict(BUY, limit=480.0))
    for x in (pid, other):
        w.b.store.set_status(x, "approved", "confirmed by Owner", now=w.now)
    (w.cfg.state_path / "journal").mkdir()
    (w.cfg.state_path / "journal" / "fills.json").write_text(json.dumps({"1": dict(
        ref=pid, side="BOT", sec="STK", sym="MSFT", qty=5, px=480.5, t=w.now.isoformat())}))
    w.turn(3 * 86_400)
    assert w.status(pid) == "filled" and w.b.store.events_for(pid, "fill")[-1]["detail"]["price"] == 480.5
    assert w.status(other) == "expired" and any("check one order in IBKR" in t for t in w.told)


def test_a_stop_the_system_sent_is_decided_anew(w):
    w.ibkr.accounts[ACCT].positions["MSFT"] = [5.0, 480.0]
    pid = w.order(dict(BUY, type="stock_stop", limit=465.0, stop=470.0))
    w.b.store.set_status(pid, "approved", "confirmed by standing approval (protect)", now=w.now)
    w.turn(61)
    assert w.status(pid) == "error"                                           # closed, so its job places a new one


def test_an_order_that_is_being_sent_right_now_is_left_alone(w):
    pid = w.order()
    w.b.store.set_status(pid, "approved", "confirmed by Owner", now=w.now)
    token = locks.acquire(locks.approve_lock(w.cfg.state_path, pid))
    try:
        assert sending.settle(w.b, w.now + timedelta(hours=1)) == [] and w.status(pid) == "approved"
    finally:
        locks.release(token)


# ---------------------------------------------------------------- a buy never stays without its stop
def refuse_stops(w, m):
    real = w.ibkr._refusal
    m.setattr(w.ibkr, "_refusal", lambda t: "too far through the stop" if t.order.action == "SELL" else real(t))


def test_a_refused_stop_takes_the_buy_with_it(w, monkeypatch):
    pid = w.order()
    w.tap(pid)
    refuse_stops(w, monkeypatch)
    w.turn()
    assert w.status(pid) == "error" and w.buys()[0].orderStatus.status == "Cancelled"
    assert "too far through" in w.app.answers[-1]["message"]
    assert "The rest of the order is cancelled" in w.app.answers[-1]["message"]


def test_a_buy_that_filled_before_its_cancel_is_a_holding_without_a_stop(w, monkeypatch):
    pid = w.order()
    w.tap(pid)
    refuse_stops(w, monkeypatch)
    monkeypatch.setattr(w.IB, "cancelOrder", lambda *_: w.ibkr.tick("MSFT", 480.0))         # it fills just before
    w.turn()
    assert w.told == ["A holding has NO STOP at IBKR"] and not w.app.answers
    w.turn(5)
    w.b.refresh(w.now)
    assert w.status(pid) == "filled"                                          # so the protection jobs give it a stop


def test_a_cancel_that_ibkr_does_not_confirm_is_followed_up(w, monkeypatch):
    pid = w.order()
    w.tap(pid)
    with monkeypatch.context() as m:
        refuse_stops(w, m)
        m.setattr(w.IB, "cancelOrder", lambda *_: None)
        w.turn()
        w.turn(5)
        assert w.status(pid) == "approved" and "one order is not confirmed" in w.told[-1]
    w.turn(5)
    assert w.status(pid) == "cancelled" and w.buys()[0].orderStatus.status == "Cancelled"


def test_a_crash_between_the_buy_and_its_stop(w, monkeypatch):
    pid = w.order()
    w.tap(pid)
    place = w.IB.placeOrder

    def die(ib, contract, order):
        if order.parentId:
            raise Killed
        return place(ib, contract, order)
    with monkeypatch.context() as m:
        m.setattr(w.IB, "placeOrder", die)
        with pytest.raises(Killed):
            w.turn()
    w.server()
    w.turn(5)
    assert w.status(pid) == "cancelled" and w.buys()[0].orderStatus.status == "Cancelled"
    assert w.app.answers[-1]["message"].endswith("without its stop, so it was cancelled there")


def test_a_real_buy_that_still_works_after_its_order_is_over_is_cancelled(w):
    pid, keep = w.order(), w.order(dict(BUY, limit=480.0))
    for x in (pid, keep):
        w.tap(x)
    w.turn()
    w.b.store.set_status(pid, "error", "x", now=w.now)
    w.b.refresh(w.now)
    assert [t.orderStatus.status for t in w.buys()] == ["Cancelled", "Submitted"]
