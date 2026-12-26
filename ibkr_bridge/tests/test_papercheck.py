"""The paper check (papercheck.py) on the simulated IBKR, with each answer the real one may give."""
import json
from datetime import datetime, timedelta, timezone

import ib_async
import pytest

from ibkr_bridge import papercheck
from ibkr_bridge.config import Config
from ibkr_bridge.sim import gateway

pytestmark = pytest.mark.usefixtures("_quiet")
START = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def _quiet(monkeypatch):
    monkeypatch.setenv("VANTAGE_GATEWAY", "gateway:1")


class IBKR(gateway.Exchange):
    """The simulated IBKR, which also refuses a price that is not a whole cent (error 110)."""
    with_buy = forget = deaf = took_any = False

    def _refusal(self, t):
        aux = float(t.order.auxPrice or 0)
        if t.order.orderType == "STP LMT" and abs(aux * 100 - round(aux * 100)) > 1e-6 and not self.took_any:
            if self.with_buy:
                self.cancel(type("O", (), dict(orderId=t.order.parentId)))
            return "The price does not conform to the minimum price variation for this contract."
        return super()._refusal(t)

    def cancel(self, order, why=""):
        if not self.deaf:
            super().cancel(order, why)
        if self.forget:
            for t in self.trades:
                if t.orderStatus.status == "Cancelled":
                    t.order.orderRef = ""


@pytest.fixture
def world(tmp_path, monkeypatch):
    clock = [START]
    ex = IBKR({"DU1234567": 100_000, "U1234567": 100_000}, {4002: "DU1234567", 4001: "U1234567"}, now=lambda: clock[0],
              on_sleep=lambda s: clock.__setitem__(0, clock[0] + timedelta(seconds=s)))
    ex.tick("KO", 70.0)
    monkeypatch.setattr(ib_async, "IB", gateway.connection(ex))
    ex.cfg, ex.said = Config(state_dir=str(tmp_path)), []
    ex.check = lambda: papercheck.run(ex.cfg, quote=lambda s: dict(last=70.0), log=ex.said.append)
    ex.saved = lambda: json.loads((tmp_path / "papercheck.json").read_text())
    return ex


@pytest.mark.parametrize("with_buy, fact", [(False, "the buy stays, the server cancels it"),
                                            (True, "IBKR ends the buy too")])
def test_it_passes_and_records_what_ibkr_does_with_a_refused_stop(world, with_buy, fact):
    world.with_buy = with_buy
    assert world.check(), world.said
    d = world.saved()
    assert d["facts"]["refused_stop"] == fact and d["facts"]["listed_after_s"] < 60 and len(d["rows"]) == 8
    assert world.trades and all(t.orderStatus.status in gateway.DEAD for t in world.trades) and not world.fills
    assert {t.order.account for t in world.trades} == {"DU1234567"} and not world.problems
    assert papercheck.last(world.cfg.state_path)[0]


def test_it_counts_for_one_gateway_and_one_order_code(world, monkeypatch):
    assert papercheck.last(world.cfg.state_path) == (False, "not run yet")
    world.check()
    monkeypatch.setenv("VANTAGE_GATEWAY", "gateway:2")
    ok, why = papercheck.last(world.cfg.state_path)
    assert not ok and "has changed" in why
    world.check()
    assert papercheck.last(world.cfg.state_path)[0]


@pytest.mark.parametrize("trouble, step", [("forget", "Finished orders keep their reference"), ("deaf", "Cancel"),
                                           ("took_any", "A refused stop leaves no buy alone")])
def test_another_answer_than_expected_fails_it(world, trouble, step):
    setattr(world, trouble, True)
    assert not world.check()
    failed = [r["name"] for r in world.saved()["rows"] if not r["ok"]]
    assert failed[0] == step and not papercheck.last(world.cfg.state_path)[0]
    working = [t for t in world.trades if t.orderStatus.status not in gateway.DEAD]
    assert bool(working) == (trouble == "deaf")                  # it cleans up; when it can't, it says what to cancel
    assert (failed[-1] == "Nothing stays behind") == (trouble == "deaf")
    assert ("order of 1 KO and cancel it" in world.saved()["rows"][-1]["text"]) == (trouble == "deaf")


def test_it_never_sends_an_order_to_a_real_account(world):
    world.ports[4002] = "U1234567"
    assert not world.check() and world.trades == []
    assert "LIVE account" in world.saved()["rows"][0]["text"]


def test_without_a_price_nothing_is_sent(world):
    assert not papercheck.run(world.cfg, quote=lambda s: None, log=world.said.append) and world.trades == []
