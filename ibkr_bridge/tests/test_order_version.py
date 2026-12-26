"""An approval is for one exact order: orderversion.py and remote.approve_as_seen."""
import pytest

from ibkr_bridge import remote as rm
from ibkr_bridge.orderversion import OrderChanged, order_version
from ibkr_bridge.sim.inbox import Inbox
from ibkr_bridge.tests.test_remote import BUY, NOW, env  # noqa: F401 — a fixture

LIMIT = BUY["limit"]


def waiting(b, intent=BUY):
    """-> the order, and the app that shows it"""
    p, app = b.propose(intent, now=NOW), Inbox(b.cfg.state_path)
    rm.push(b, app, NOW)
    return p["id"], app


def test_only_the_order_itself_is_in_the_version():
    v = order_version(BUY)
    assert v == order_version(dict(BUY, qty=5.0, rationale="other words", source="x", meta={"score": {"value": 80}}))
    for change in (dict(qty=6), dict(limit=BUY["limit"] + 0.01), dict(stop=BUY["stop"] - 1), dict(symbol="AAPL"),
                   dict(type="stock_sell"), dict(account="live"), dict(ibkr_account="U2"), dict(tif="GTC"),
                   dict(meta={"stop": {"atr": 9.0}}), dict(meta={"rule": "stop_gap"})):
        assert order_version({**BUY, **change}) != v, change


def test_an_order_that_changed_after_the_tap_is_not_sent(env):
    b, broker, _ = env
    pid, app = waiting(b)
    app.decide(pid, "approve", version=app.orders[pid]["version"])
    b.store.set_intent(pid, dict(b.store.get(pid)["intent"], qty=8, limit=LIMIT + 5), NOW)
    assert rm.process(b, app, NOW) == [(pid, "proposed")] and not broker.orders
    said = app.answers[-1]["message"]
    assert said.startswith("NOT SENT") and "changed after you opened it" in said
    assert f"BUY 8 MSFT LMT {LIMIT + 5:.2f}" in said
    app.decide(pid, "approve", version=app.orders[pid]["version"])         # they looked again
    rm.process(b, app, NOW)
    assert broker.orders[pid][0]["intent"]["qty"] == 8


def test_the_app_can_not_approve_a_version_it_no_longer_shows(env):
    b, _, _ = env
    pid, app = waiting(b)
    seen = app.orders[pid]["version"]
    b.store.set_intent(pid, dict(b.store.get(pid)["intent"], limit=LIMIT + 1), NOW)
    rm.push(b, app, NOW)
    with pytest.raises(ValueError, match="changed after you opened it"):
        app.decide(pid, "approve", version=seen)
    app.decide(pid, "reject", version=seen)                                # no is no, whatever the order became


def test_the_size_and_price_from_the_app_are_what_is_sent(env):
    b, broker, _ = env
    pid, app = waiting(b)
    app.decide(pid, "approve", qty=4, limit=LIMIT - 1, version=app.orders[pid]["version"])
    assert rm.process(b, app, NOW) == [(pid, "submitted")]
    sent = broker.orders[pid][0]["intent"]
    assert (sent["qty"], sent["limit"]) == (4, LIMIT - 1) and "5 -> 4" in sent["rationale"]
    assert f"{LIMIT:.2f} -> {LIMIT - 1:.2f}" in sent["rationale"]


@pytest.mark.parametrize("choice, why", [(dict(qty=16), "1 to 15"), (dict(qty=0), "1 to 15"),
                                         (dict(limit=BUY["stop"]), "under the stop"),
                                         (dict(limit=LIMIT * 1.2), "15% away"),
                                         (dict(qty=4, limit=LIMIT * 1.2), "15% away")])
def test_a_size_or_price_that_is_not_possible_sends_nothing(env, choice, why):
    b, broker, _ = env
    pid, app = waiting(b)
    app.decide(pid, "approve", version=app.orders[pid]["version"], **choice)
    assert rm.process(b, app, NOW) == [(pid, "proposed")] and not broker.orders
    assert why in app.answers[-1]["message"]
    it = b.store.get(pid)["intent"]
    assert (it["qty"], it["limit"]) == (5, LIMIT)                            # nothing half-changed


def test_an_approval_without_a_version_is_not_sent(env):
    b, broker, r = env
    p = b.propose(BUY, now=NOW)
    r.pending.append(dict(id=p["id"], decision="approve", decided_at=NOW.isoformat()))
    assert rm.process(b, r, NOW) == [(p["id"], "proposed")] and not broker.orders
    assert "which order was on the screen" in r.acks[-1][2]


def test_the_version_is_checked_again_at_the_moment_of_sending(env):
    b, broker, _ = env
    pid, _ = waiting(b)
    with pytest.raises(OrderChanged):
        b.approve(pid, lambda *_: True, now=NOW, by="Owner", version="another")
    assert b.store.get(pid)["status"] == "proposed" and not broker.orders
