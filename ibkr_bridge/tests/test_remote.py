from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from ibkr_bridge import remote as rm
from ibkr_bridge.broker import FakeBroker
from ibkr_bridge.config import Config
from ibkr_bridge.models import AccountState, Position
from ibkr_bridge.orderversion import order_version
from ibkr_bridge.service import Bridge
from ibkr_bridge.store import Store

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 10, 12, 10, 0, tzinfo=ET)
BUY = dict(type="stock_buy", symbol="MSFT", qty=5, limit=480, stop=470, rationale="a close above the 20-day high")


class FakeRemote:
    """Stands in for Supabase: holds mirrored rows and decisions tapped in the 'app'."""
    def __init__(self):
        self.rows, self.pending, self.acks = {}, [], []

    def sync(self, rows):
        for r in rows:
            self.rows[r["id"]] = r
        return {"synced": len(rows)}

    def decisions(self):
        out, self.pending = self.pending, []
        return out

    def tap(self, pid, decision):
        """The order on the screen is the one in the store."""
        order = self.store.get(pid)
        self.pending.append({"id": pid, "decision": decision, "decided_at": NOW.isoformat(),
                             "decided_version": order and order_version(order["intent"])})

    def ack(self, pid, status, message):
        self.acks.append((pid, status, message))

    def publish(self, kind, doc):
        pass


@pytest.fixture
def env(tmp_path):
    fake = FakeBroker(AccountState("DU1", 30_000, 30_000, 30_000, [Position("AAPL", "STK", 10, 300, 310)]))
    remote = FakeRemote()
    remote.store = Store(tmp_path / "t.db")
    return Bridge(Config(state_dir=str(tmp_path)), remote.store, lambda ro: fake), fake, remote


def test_push_mirrors_exact_order_lines(env):
    b, _, r = env
    p = b.propose(BUY, now=NOW)
    rm.push(b, r, NOW)
    row = r.rows[p["id"]]
    assert row["status"] == "proposed" and row["symbol"] == "MSFT" and row["rationale"] == BUY["rationale"]
    assert row["order_lines"][0].startswith("BUY 5 MSFT LMT 480.00") and "STP 470.00" in row["order_lines"][1]


def test_app_approval_sends_through_normal_checks(env):
    b, fake, r = env
    p = b.propose(BUY, now=NOW)
    r.tap(p["id"], "approve")
    assert rm.process(b, r, NOW) == [(p["id"], "submitted")]
    assert p["id"] in fake.orders and r.acks[0][1] == "submitted"
    assert r.rows[p["id"]]["status"] == "submitted"            # mirrored back to the app


def test_app_rejection(env):
    b, fake, r = env
    p = b.propose(BUY, now=NOW)
    r.tap(p["id"], "reject")
    rm.process(b, r, NOW)
    assert fake.orders == {} and b.store.get(p["id"])["status"] == "rejected"


def test_app_approval_still_fails_risk_recheck(env):
    b, fake, r = env
    p = b.propose(BUY, now=NOW)
    fake.state.cash = 50.0                                     # cash moved since the idea
    r.tap(p["id"], "approve")
    rm.process(b, r, NOW)
    assert fake.orders == {} and r.acks[0][1] == "rejected" and "NOT SENT" in r.acks[0][2]


def test_late_approval_after_close_is_not_sent(env):
    b, fake, r = env
    p = b.propose(BUY, now=NOW)
    r.tap(p["id"], "approve")
    rm.process(b, r, NOW.replace(hour=16, minute=30))         # the server was down until after the close
    assert fake.orders == {} and r.acks[0][1] == "expired"


def test_unknown_decision_is_acknowledged_not_acted_on(env):
    b, fake, r = env
    r.tap("ghost123", "approve")
    rm.process(b, r, NOW)
    assert fake.orders == {} and r.acks == [("ghost123", "error", "unknown on the server")]


def test_market_hours():
    assert rm.market_hours(NOW) and not rm.market_hours(NOW.replace(hour=20))
    assert not rm.market_hours(datetime(2026, 10, 17, 11, 0, tzinfo=ET))   # Saturday


# ---- a Reject that arrives just after a standing rule placed the buy is not ignored
def _as_live(b, fake):
    b.is_live = lambda it: True
    b._with_broker = lambda ro, fn, live=False, account=None: fn(fake)


def test_reject_on_a_buy_already_working_cancels_it_at_ibkr(env):
    b, fake, r = env
    p = b.propose(BUY, now=NOW)
    b.approve(p["id"], lambda lines, st: True, now=NOW, by="standing approval (claude)")
    assert b.store.get(p["id"])["status"] == "submitted"
    _as_live(b, fake)                              # treat it as a real-money order from here on
    r.tap(p["id"], "reject")
    rm.process(b, r, NOW)
    buys = [o for o in fake.orders[p["id"]] if str(o.get("action", "BUY")).upper() == "BUY"]
    assert buys and all(o["status"] == "Cancelled" for o in buys)
    ev = b.store.events_for(p["id"], "cancel_sent")
    assert ev and ev[0]["detail"]["by"] == "Owner (app reject)"
    # the record is settled by the next refresh from IBKR's final state (a part that filled stays filled)
    assert b.store.get(p["id"])["status"] == "submitted"


def test_a_failed_cancel_on_reject_tells_the_owner(env):
    b, fake, r = env
    p = b.propose(BUY, now=NOW)
    b.approve(p["id"], lambda lines, st: True, now=NOW, by="standing approval (claude)")
    b.is_live = lambda it: True

    def boom(*a, **k):
        raise RuntimeError("gateway down")
    b._with_broker = boom
    sent = []
    r.alert = lambda title, body, *a, **k: sent.append((title, body))
    r.tap(p["id"], "reject")
    rm.process(b, r, NOW)
    assert sent and "NOT cancelled" in sent[0][0] and "IBKR app" in sent[0][1]


def test_reject_never_cancels_a_working_stop_or_paper_order(env):
    b, fake, r = env
    p = b.propose(BUY, now=NOW)
    b.approve(p["id"], lambda lines, st: True, now=NOW, by="standing approval (claude)")
    r.tap(p["id"], "reject")                       # paper: is_live False -> left alone, as before
    rm.process(b, r, NOW)
    assert b.store.get(p["id"])["status"] == "submitted"
    _as_live(b, fake)
    stop = {"intent": {"type": "stock_stop", "account": "live"}, "status": "submitted"}
    assert not rm._cancellable_on_reject(b, stop)


def _rejected_and_gone(b, fake, r, tmp_path, journal):
    import json as _j
    from datetime import timedelta
    p = b.propose(BUY, now=NOW)
    b.approve(p["id"], lambda lines, st: True, now=NOW, by="standing approval (claude)")
    _as_live(b, fake)
    r.tap(p["id"], "reject")
    rm.process(b, r, NOW)
    fake.orders.pop(p["id"], None)                 # next session: IBKR no longer lists the cancelled order
    (tmp_path / "journal").mkdir(exist_ok=True)
    (tmp_path / "journal" / "fills.json").write_text(_j.dumps(
        {f"e{i}": dict(f, ref=p["id"]) for i, f in enumerate(journal)}))
    b.is_live = lambda it: False                   # the fake account is refreshed on the paper side
    b.refresh(NOW + timedelta(minutes=20))
    return b.store.get(p["id"])


def test_a_rejected_buy_that_partly_filled_is_settled_as_filled(env, tmp_path):
    b, fake, r = env
    got = _rejected_and_gone(b, fake, r, tmp_path, [dict(side="BOT", qty=2, px=479.5, sym="MSFT")])
    assert got["status"] == "filled" and "partly filled (2)" in got["message"]


def test_a_rejected_buy_that_never_filled_is_settled_as_cancelled(env, tmp_path):
    b, fake, r = env
    got = _rejected_and_gone(b, fake, r, tmp_path, [])
    assert got["status"] == "cancelled" and "reject" in got["message"]


def test_a_reject_during_placement_waits_for_the_next_pass(env):
    b, fake, r = env
    p = b.propose(BUY, now=NOW)
    b.store.set_status(p["id"], "approved", "placing", now=NOW)
    _as_live(b, fake)
    r.tap(p["id"], "reject")
    assert rm.process(b, r, NOW) == [] and r.acks == []
    r.tap(p["id"], "reject")                        # still pending next pass: logged once, still waiting
    rm.process(b, r, NOW)
    assert len(b.store.events_for(p["id"], "app_reject")) == 1 and r.acks == []
    r.tap(p["id"], "reject")                        # the sending process is gone and IBKR has no such order
    from datetime import timedelta
    rm.process(b, r, NOW + timedelta(minutes=10))
    assert r.acks[-1][1:] == ("rejected", "rejected in the app")


def test_a_rejected_buy_is_not_called_cancelled_while_shares_are_held_and_unexplained(env, tmp_path):
    b, fake, r = env
    fake.state.positions.append(__import__("ibkr_bridge.models", fromlist=["Position"]).Position(
        "MSFT", "STK", 2, 479.5, 479.5))               # IBKR holds MSFT but neither journal nor executions show it yet
    got = _rejected_and_gone(b, fake, r, tmp_path, [])
    assert got["status"] == "submitted"
    from datetime import timedelta
    b.refresh(NOW + timedelta(hours=25))           # a day later, still no BOT for this ref anywhere: settled
    assert b.store.get(got["id"])["status"] == "cancelled"


def test_held_shares_with_an_execution_for_the_ref_are_a_fill(env, tmp_path):
    from datetime import timedelta
    b, fake, r = env
    fake.state.positions.append(__import__("ibkr_bridge.models", fromlist=["Position"]).Position(
        "MSFT", "STK", 2, 479.5, 479.5))
    got = _rejected_and_gone(b, fake, r, tmp_path, [])
    fake.execs = [dict(symbol="MSFT", side="BOT", shares=2, price=479.5, ref=got["id"]),
                  dict(symbol="MSFT", sec_type="BAG", side="BOT", shares=2, price=479.5, ref=got["id"])]
    from datetime import timedelta
    b.refresh(NOW + timedelta(minutes=25))
    g = b.store.get(got["id"])
    assert g["status"] == "filled" and "partly filled (2)" in g["message"]      # the combo row isn't counted twice
