"""The simulated IBKR (sim/gateway.py): when orders fill, and the real broker code running on it."""
from datetime import datetime
from zoneinfo import ZoneInfo

import ib_async
import pytest
from ib_async import LimitOrder, Option, StopLimitOrder

from ibkr_bridge.broker import IBKRBroker, LiveAccountRefused
from ibkr_bridge.config import Config
from ibkr_bridge.sim import gateway

ET = ZoneInfo("America/New_York")
ACCT, PAPER = "SIM000001", "DU1234567"


class Clock:
    def __init__(self, *at):
        self.set(*at)

    def set(self, *at):
        self.t = datetime(*at, tzinfo=ET)

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock(2026, 12, 22, 10, 30)


@pytest.fixture
def ex(clock):
    x = gateway.Exchange({ACCT: 30_000, PAPER: 100_000}, {4001: ACCT, 4002: PAPER}, now=clock)
    x.tick("MSFT", 480.0)
    return x


@pytest.fixture
def ib(ex):
    return gateway.connection(ex)().connect("127.0.0.1", 4001, clientId=27)


def limit(side, qty, price, **kw):
    return LimitOrder(side, qty, price, **{**dict(account=ACCT, tif="DAY", outsideRth=True), **kw})


def bracket(ib, qty=8, price=480.5, trigger=465.0, floor=458.0):
    """A buy with its stop, sent the way broker.py sends it."""
    c = gateway.contract("MSFT")
    buy = limit("BUY", qty, price, transmit=False)
    buy.orderId = ib.client.getReqId()
    stop = StopLimitOrder("SELL", qty, floor, trigger, parentId=buy.orderId, transmit=True, account=ACCT, tif="GTC",
                          outsideRth=True)
    return ib.placeOrder(c, buy), ib.placeOrder(c, stop)


def status(t):
    return t.orderStatus.status


# ------------------------------------------------------------ limit orders
def test_a_buy_waits_for_its_price_and_fills_at_the_ask(ex, ib):
    t = ib.placeOrder(gateway.contract("MSFT"), limit("BUY", 10, 475))
    assert status(t) == "Submitted"
    ex.tick("MSFT", 474.0, bid=473.9, ask=474.1)
    assert status(t) == "Filled" and t.orderStatus.avgFillPrice == 474.1
    assert ex.held(ACCT, "MSFT") == 10
    assert ex.accounts[ACCT].cash == pytest.approx(30_000 - 4_741 - 1)


def test_a_sale_fills_at_the_bid_and_reports_the_profit_after_fees(ex, ib):
    ib.placeOrder(gateway.contract("MSFT"), limit("BUY", 10, 481))
    t = ib.placeOrder(gateway.contract("MSFT"), limit("SELL", 10, 490))
    ex.tick("MSFT", 495.0, bid=494.9, ask=495.1)
    assert status(t) == "Filled" and t.orderStatus.avgFillPrice == 494.9
    paid = ex.fills[0].execution.price
    assert float(ex.fills[1].commissionReport.realizedPNL) == pytest.approx((494.9 - paid) * 10 - 2)
    assert ex.accounts[ACCT].positions == {}


def test_what_the_account_cant_do_is_refused_with_a_reason(ex, ib):
    c = gateway.contract("MSFT")
    big = ib.placeOrder(c, limit("BUY", 100, 480))
    short = ib.placeOrder(c, limit("SELL", 1, 480))
    option = ib.placeOrder(Option("MSFT", "20270115", 480, "C", "SMART"), limit("BUY", 1, 5))
    assert [status(t) for t in (big, short, option)] == ["Inactive"] * 3
    assert "cash" in big.log[-1].message and "short" in short.log[-1].message and "shares only" in option.log[-1].message


def test_waiting_buys_hold_their_cash(ib):
    c = gateway.contract("MSFT")
    first, second = (ib.placeOrder(c, limit("BUY", 40, 470)) for _ in range(2))
    assert (status(first), status(second)) == ("Submitted", "Inactive")


# ------------------------------------------------------------ bracket and stop
def test_a_buy_waits_for_its_stop_before_it_can_fill(ib):
    buy = limit("BUY", 8, 485, transmit=False)
    t = ib.placeOrder(gateway.contract("MSFT"), buy)
    assert status(t) == "Submitted"


def test_the_stop_sleeps_until_the_buy_has_filled(ex, ib):
    buy, stop = bracket(ib, price=470)
    ex.tick("MSFT", 460.0, bid=470.5, ask=470.6)         # a trade under the trigger while the buy still waits
    assert (status(buy), status(stop)) == ("Submitted", "PreSubmitted")


def test_a_stop_sells_when_the_price_trades_through_it(ex, ib):
    buy, stop = bracket(ib)
    assert (status(buy), status(stop)) == ("Filled", "PreSubmitted")
    ex.tick("MSFT", 465.1)
    assert status(stop) == "PreSubmitted"
    ex.tick("MSFT", 464.0, bid=463.9, ask=464.1)
    assert status(stop) == "Filled" and stop.orderStatus.avgFillPrice == 463.9


def test_a_jump_past_the_limit_leaves_the_stop_unfilled_until_the_price_is_back(ex, ib):
    _, stop = bracket(ib)
    ex.tick("MSFT", 440.0)
    assert status(stop) == "Submitted" and ex.held(ACCT, "MSFT") == 8
    ex.tick("MSFT", 459.0)
    assert status(stop) == "Filled" and ex.held(ACCT, "MSFT") == 0


def test_cancelling_a_buy_cancels_its_stop(ib):
    buy, stop = bracket(ib, price=470)
    ib.cancelOrder(buy.order)
    assert (status(buy), status(stop)) == ("Cancelled", "Cancelled")


def test_a_second_sale_of_the_same_shares_is_reported(ex, ib):
    bracket(ib)
    ib.placeOrder(gateway.contract("MSFT"), limit("SELL", 8, 470))
    ex.tick("MSFT", 464.0)
    assert ex.held(ACCT, "MSFT") == 0 and "a short at IBKR" in ex.problems[0]


# ------------------------------------------------------------ hours
def test_an_order_for_regular_hours_waits_for_the_open(ex, ib, clock):
    clock.set(2026, 12, 22, 8, 0)
    c = gateway.contract("MSFT")
    early, regular = ib.placeOrder(c, limit("BUY", 1, 485)), ib.placeOrder(c, limit("BUY", 1, 485, outsideRth=False))
    assert (status(early), status(regular)) == ("Filled", "Submitted")
    clock.set(2026, 12, 22, 9, 30)
    ex.tick("MSFT", 480.0)
    assert status(regular) == "Filled"


def test_a_day_order_ends_with_its_session_and_a_gtc_order_stays(ib, clock):
    c = gateway.contract("MSFT")
    day, gtc = ib.placeOrder(c, limit("BUY", 1, 400)), ib.placeOrder(c, limit("BUY", 1, 400, tif="GTC"))
    clock.set(2026, 12, 22, 19, 59)
    assert len(ib.reqAllOpenOrders()) == 2
    clock.set(2026, 12, 22, 20, 0)
    assert [t.order.orderId for t in ib.reqAllOpenOrders()] == [gtc.order.orderId]
    assert status(day) == "Cancelled"


def test_an_order_sent_on_a_holiday_belongs_to_the_next_session(ib, clock):
    clock.set(2026, 12, 25, 12, 0)                       # Christmas, a Friday
    ib.placeOrder(gateway.contract("MSFT"), limit("BUY", 1, 485))
    clock.set(2026, 12, 28, 3, 0)
    assert len(ib.reqAllOpenOrders()) == 1


# ------------------------------------------------------------ connection
def test_what_is_missing_is_an_error_and_is_noted(ex, ib):
    with pytest.raises(AttributeError, match="reqMktDepth"):
        ib.reqMktDepth()
    assert "reqMktDepth" in ex.problems[0]


def test_a_read_only_connection_cant_order(ex):
    ro = gateway.connection(ex)().connect(port=4001, clientId=27, readonly=True)
    with pytest.raises(PermissionError):
        ro.placeOrder(gateway.contract("MSFT"), limit("BUY", 1, 480))


# ------------------------------------------------------------ the real broker code on top
@pytest.fixture
def cfg(tmp_path, monkeypatch, ex):
    monkeypatch.setattr(ib_async, "IB", gateway.connection(ex))
    c = Config(state_dir=str(tmp_path))
    c.live.enabled = c.live.sleeve_enabled = True
    c.live.account = ACCT
    return c


BUY = dict(type="stock_buy", symbol="MSFT", qty=8, limit=481.0, stop=465.0, account="live", purpose="sleeve",
           ibkr_account=ACCT)


def test_the_real_broker_code_buys_with_a_stop_and_sees_the_stop_sell(ex, cfg):
    b = IBKRBroker(cfg, readonly=False, live=True)
    b.place(BUY, "ref1")
    assert b.account_state().stock_qty("MSFT") == 8
    assert [(o["type"], o["stop"]) for o in b.open_orders()] == [("STP LMT", 465)]
    ex.tick("MSFT", 464.0)
    assert [(o["type"], o["status"]) for o in b.statuses("ref1")] == [("LMT", "Filled"), ("STP LMT", "Filled")]
    assert [(e["side"], e["ref"]) for e in b.executions()] == [("BOT", "ref1"), ("SLD", "ref1")]


def test_the_real_broker_code_moves_a_stop_up_and_never_down(ex, cfg):
    b = IBKRBroker(cfg, readonly=False, live=True)
    b.place(BUY, "m1")
    ex.tick("MSFT", 480.0)
    (old,) = [o for o in b.open_orders() if o["action"] == "SELL"]
    assert b.adjust_stop("m1", price=old["stop"] + 5) == 1
    (new,) = [o for o in b.open_orders() if o["action"] == "SELL"]
    assert (new["stop"], new["limit"]) == (old["stop"] + 5, pytest.approx(old["limit"] + 5))
    b.adjust_stop("m1", price=old["stop"])
    assert [o["stop"] for o in b.open_orders() if o["action"] == "SELL"] == [new["stop"]]


def test_the_real_broker_code_reports_a_refused_order(cfg):
    with pytest.raises(RuntimeError, match="free cash"):
        IBKRBroker(cfg, readonly=False, live=True).place({**BUY, "qty": 100}, "ref1")


def test_the_paper_port_still_refuses_an_account_that_is_not_paper(ex, cfg):
    ex.ports[4002] = ACCT
    with pytest.raises(LiveAccountRefused):
        IBKRBroker(cfg)

