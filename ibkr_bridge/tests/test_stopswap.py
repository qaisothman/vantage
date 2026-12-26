"""Swapping a stop never leaves a holding without one.

A swap of a stop / option exit cancels the old order first and then sends the new one, so a refused new
order would leave the position without a stop until the next refresh. broker._guarded puts the cancelled (or
shrunk) orders back exactly as they were — only when nothing new is working, never for more than is held
now.
"""
from types import SimpleNamespace as NS

import pytest
from ib_async import LimitOrder, StopLimitOrder, StopOrder

from ibkr_bridge.broker import IBKRBroker
from ibkr_bridge.models import AccountState, Position
from ibkr_bridge.sending import Unconfirmed

DEAD = ("Cancelled", "ApiCancelled", "Inactive", "Filled")


class FakeIB:
    """Just enough of ib_async.IB: open orders, cancel, place (new or modify), a refusal rule."""

    def __init__(self, trades=(), refuse=lambda c, o: False, stuck=(), fill_on_cancel=()):
        self.trades = list(trades)
        self.refuse, self.stuck, self.fill_on_cancel = refuse, set(stuck), set(fill_on_cancel)
        self.next_id = 100
        self.client = NS(getReqId=self._id)

    def _id(self):
        self.next_id += 1
        return self.next_id

    def reqAllOpenOrders(self):
        return list(self.trades)

    def cancelOrder(self, o):
        for tr in self.trades:
            if tr.order is o or tr.order.orderId == o.orderId:
                if o.permId in self.fill_on_cancel:
                    tr.orderStatus.status, tr.orderStatus.filled = "Filled", float(o.totalQuantity)
                elif o.permId not in self.stuck:
                    tr.orderStatus.status = "Cancelled"

    def placeOrder(self, c, o):
        for tr in self.trades:                       # same object = a modification
            if tr.order is o:
                return tr
        if not o.orderId:
            o.orderId = self._id()
        o.permId = o.permId or o.orderId + 5000
        r = self.refuse(c, o)
        log = [NS(errorCode=399, message="Warning: your order will not be placed at the exchange until 09:30")] \
            if r == "warn" else []
        status = "ValidationError" if r == "warn" else "Inactive" if r else "Submitted"
        tr = NS(contract=c, order=o, log=log, advancedError="", orderStatus=NS(status=status, filled=0))
        self.trades.append(tr)
        return tr

    def sleep(self, s=0):
        return None

    def qualifyContracts(self, c):
        return [c]

    def working(self, sym=None):
        return [t for t in self.trades if t.orderStatus.status not in DEAD
                and (sym is None or t.contract.symbol == sym)]


def con_id(sym):
    """The same contract id in every run, and never 0."""
    return sum(map(ord, sym))


def stk(sym="KO"):
    return NS(symbol=sym, secType="STK", conId=con_id(sym), primaryExchange="NYSE")


def resting(sym, order, oid, status="Submitted"):
    order.orderId, order.permId, order.account = oid, oid + 5000, "DU1"
    return NS(contract=stk(sym), order=order, log=[], advancedError="", orderStatus=NS(status=status, filled=0))


def broker(ib, positions):
    b = object.__new__(IBKRBroker)
    b.ib, b.account, b.live = ib, "DU1", False
    b.cfg = NS(live=NS(sleeve_enabled=True))
    b.account_state = lambda: AccountState("DU1", 50_000, 20_000, 20_000, positions=list(positions))
    b.positions = positions
    b._qualify = lambda c: NS(symbol=c.symbol, secType="STK", conId=con_id(c.symbol),
                              primaryExchange="NYSE") if getattr(c, "secType", "STK") == "STK" else c
    return b


def held(sym, qty):
    return Position(sym, "STK", qty, 100.0, 100.0)


def stop_intent(sym="KO", qty=10, stop=95.0, limit=94.0):
    return dict(type="stock_stop", symbol=sym, qty=qty, stop=stop, limit=limit, account="paper")


# ---------------------------------------------------------------- stock stop swaps
def test_a_refused_new_stop_puts_the_old_one_back():
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", outsideRth=False, orderRef="old1"), 1)
    ib = FakeIB([old], refuse=lambda c, o: o.orderRef == "new1")
    b = broker(ib, [held("KO", 10)])
    with pytest.raises(RuntimeError) as e:
        b.place(stop_intent(), "new1")
    assert "put back on KO" in str(e.value)
    w = ib.working("KO")
    assert len(w) == 1 and w[0] is not old                                  # a fresh order, the old one is cancelled
    o = w[0].order
    assert (o.orderType, float(o.totalQuantity), float(o.auxPrice), float(o.lmtPrice), o.tif, o.outsideRth, o.orderRef) == \
        ("STP LMT", 10, 90.0, 88.0, "GTC", False, "old1")                   # exactly as it was


def test_an_accepted_new_stop_replaces_the_old_one_and_nothing_is_put_back():
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    ib = FakeIB([old])
    b = broker(ib, [held("KO", 10)])
    b.place(stop_intent(), "new1")
    w = ib.working("KO")
    assert [t.order.orderRef for t in w] == ["new1"] and not b._undo


def test_never_put_back_for_more_than_is_held_now():
    a = resting("KO", StopLimitOrder("SELL", 6, 88.0, 90.0, tif="GTC", orderRef="a"), 1)
    c = resting("KO", StopLimitOrder("SELL", 4, 83.0, 85.0, tif="GTC", orderRef="c"), 2)
    pos = [held("KO", 10)]

    def refuse(c_, o):                               # 3 shares sold elsewhere while the swap ran
        pos[0] = held("KO", 7)
        return o.orderRef == "new1"
    ib = FakeIB([a, c], refuse=refuse)
    b = broker(ib, pos)
    with pytest.raises(RuntimeError):
        b.place(stop_intent(qty=10), "new1")
    w = {t.order.orderRef: t.order.totalQuantity for t in ib.working("KO")}
    assert w == {"a": 6, "c": 1}                                           # highest stop first, 7 in total


def test_a_short_or_flat_position_gets_nothing_back():
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    pos = [held("KO", 10)]

    def refuse(c, o):
        pos.clear()
        return o.orderRef == "new1"
    ib = FakeIB([old], refuse=refuse)
    b = broker(ib, pos)
    with pytest.raises(RuntimeError) as e:
        b.place(stop_intent(), "new1")
    assert ib.working("KO") == [] and "nothing is held any more" in str(e.value)


def test_a_stop_that_filled_while_being_cancelled_is_not_put_back():
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    ib = FakeIB([old], refuse=lambda c, o: o.orderRef == "new1", fill_on_cancel={old.order.permId})
    b = broker(ib, [held("KO", 10)])
    with pytest.raises(RuntimeError):
        b.place(stop_intent(), "new1")
    assert ib.working("KO") == []                                          # it sold; a copy would short


def test_a_hand_stop_that_wont_cancel_gets_our_cancelled_one_back():
    ours = resting("KO", StopLimitOrder("SELL", 5, 88.0, 90.0, tif="GTC", orderRef="ours"), 1)
    hand = resting("KO", StopOrder("SELL", 5, 85.0, tif="GTC", orderRef=""), 2)
    ib = FakeIB([ours, hand], stuck={hand.order.permId})
    b = broker(ib, [held("KO", 10)])
    with pytest.raises(RuntimeError) as e:
        b.place(stop_intent(), "new1")
    assert "could not cancel" in str(e.value) and "put back" in str(e.value)
    refs = sorted(t.order.orderRef for t in ib.working("KO"))
    assert refs == ["", "ours"]                                            # the hand stop never left; ours came back


def test_the_restore_refused_too_says_no_stop_loudly():
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    ib = FakeIB([old], refuse=lambda c, o: True)                           # IBKR refuses everything now
    b = broker(ib, [held("KO", 10)])
    with pytest.raises(RuntimeError) as e:
        b.place(stop_intent(), "new1")
    assert "NO STOP at IBKR now on KO" in str(e.value)


def test_the_stop_of_a_waiting_buy_is_neither_cancelled_nor_copied():
    buy = resting("KO", LimitOrder("BUY", 5, 98.0, orderRef="bid"), 1)
    child = resting("KO", StopLimitOrder("SELL", 5, 88.0, 90.0, tif="GTC", orderRef="bid"), 2)
    child.order.parentId = 1
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 3)
    ib = FakeIB([buy, child, old], refuse=lambda c, o: o.orderRef == "new1")
    b = broker(ib, [held("KO", 10)])
    with pytest.raises(RuntimeError):
        b.place(stop_intent(), "new1")
    refs = sorted((t.order.orderRef, t.order.totalQuantity) for t in ib.working("KO") if t.order.action == "SELL")
    assert refs == [("bid", 5), ("old1", 10)]       # child untouched (covers future shares only), old1 back in full


# ---------------------------------------------------------------- sells that take the stop down
def sell(sym="KO", qty=10, **kw):
    return dict(type="stock_sell", symbol=sym, qty=qty, limit=100.0, account="paper", **kw)


def test_a_refused_sell_gets_its_stops_back():
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    ib = FakeIB([old], refuse=lambda c, o: o.orderType == "LMT")
    b = broker(ib, [held("KO", 10)])
    with pytest.raises(RuntimeError) as e:
        b.place(sell(cancel_stops=True), "s1")
    assert "IBKR rejected" in str(e.value) and "put back" in str(e.value)
    assert [t.order.orderRef for t in ib.working("KO")] == ["old1"]


def test_an_accepted_sell_never_gets_its_stops_back():
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    ib = FakeIB([old])
    b = broker(ib, [held("KO", 10)])
    b.place(sell(cancel_stops=True), "s1")
    assert [t.order.orderRef for t in ib.working("KO")] == ["s1"]          # the sell alone; stop + sell = short


def test_a_sell_that_may_still_be_working_keeps_the_stops_down(monkeypatch):
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    ib = FakeIB([old])
    b = broker(ib, [held("KO", 10)])
    real = ib.sleep
    calls = {"n": 0}

    def flaky(s=0):                                  # the line drops right after the sell went in
        calls["n"] += 1
        if calls["n"] >= 2:
            raise ConnectionError("socket closed")
        return real(s)
    ib.sleep = flaky
    with pytest.raises(Unconfirmed) as e:
        b.place(sell(cancel_stops=True), "s1")
    assert "NOT put back" in str(e.value) and [t.order.orderRef for t in ib.working("KO")] == ["s1"]


def test_a_refused_partial_trim_restores_the_shrunk_and_cancelled_stops():
    a = resting("KO", StopLimitOrder("SELL", 6, 88.0, 90.0, tif="GTC", orderRef="a"), 1)
    c = resting("KO", StopLimitOrder("SELL", 4, 83.0, 85.0, tif="GTC", orderRef="c"), 2)
    ib = FakeIB([a, c], refuse=lambda c_, o: o.orderType == "LMT")
    b = broker(ib, [held("KO", 10)])
    with pytest.raises(RuntimeError):
        b.place(sell(qty=5, keep_qty=5), "t1")
    w = {t.order.orderRef: t.order.totalQuantity for t in ib.working("KO")}
    assert w == {"a": 6, "c": 4}                                           # 6 -> 5 and 4 -> 0 undone


def test_only_the_bracket_stop_named_is_cancelled_and_put_back():
    mine = resting("JNJ", StopLimitOrder("SELL", 5, 94.0, 95.0, tif="GTC", orderRef="sale1"), 1)
    other = resting("JNJ", StopLimitOrder("SELL", 10, 84.0, 85.0, tif="GTC", orderRef="stop2"), 2)
    ib = FakeIB([mine, other], refuse=lambda c, o: o.orderType == "LMT")
    b = broker(ib, [held("JNJ", 15)])
    with pytest.raises(RuntimeError):
        b.place(dict(type="stock_sell", symbol="JNJ", qty=5, limit=100.0, account="paper", cancel_stops_of="sale1"),
                "x1")
    assert sorted(t.order.orderRef for t in ib.working("JNJ")) == ["sale1", "stop2"]


# ---------------------------------------------------------------- options
def opt(sym="SPY"):
    return NS(symbol=sym, secType="OPT", conId=777, lastTradeDateOrContractMonth="20261218", strike=600.0,
              right="P", localSymbol=f"{sym} 261218P00600000")


def opt_broker(ib, qty):
    b = broker(ib, [Position("SPY", "OPT", qty, 5.0, 5.0, "20261218", 600.0, "P")])
    b._opt = lambda *a, **k: opt()
    return b


def test_a_refused_option_close_gets_its_exit_group_back():
    take = NS(**resting("SPY", LimitOrder("SELL", 2, 10.0, tif="GTC", orderRef="e", ocaGroup="e-L1", ocaType=1),
                        1).__dict__)
    stop = NS(**resting("SPY", StopOrder("SELL", 2, 2.5, tif="GTC", orderRef="e", ocaGroup="e-L1", ocaType=1),
                        2).__dict__)
    take.contract = stop.contract = opt()
    ib = FakeIB([take, stop], refuse=lambda c, o: o.orderRef == "close1")
    b = opt_broker(ib, 2)
    with pytest.raises(RuntimeError) as e:
        b.place(dict(type="option_close", symbol="SPY", qty=2, limit=4.0, expiry="20261218", strike=600.0,
                     right="P", account="paper"), "close1")
    assert "put back on SPY" in str(e.value)
    w = sorted((t.order.orderType, t.order.totalQuantity, t.order.ocaGroup) for t in ib.working())
    assert [x[:2] for x in w] == [("LMT", 2), ("STP", 2)]                  # the OCA pair, once
    assert w[0][2] == w[1][2] and w[0][2].startswith("e-L1-r")             # still one group, under a fresh name


def test_option_exit_groups_shrink_whole_to_what_is_held():
    l1 = resting("SPY", StopOrder("SELL", 2, 2.5, tif="GTC", orderRef="e", ocaGroup="g1", ocaType=1), 1)
    t1 = resting("SPY", LimitOrder("SELL", 2, 10.0, tif="GTC", orderRef="e", ocaGroup="g1", ocaType=1), 3)
    l2 = resting("SPY", StopOrder("SELL", 2, 2.0, tif="GTC", orderRef="e", ocaGroup="g2", ocaType=1), 2)
    l1.contract = t1.contract = l2.contract = opt()
    b = None

    def refuse(c, o):
        b.positions[0] = Position("SPY", "OPT", 3, 5.0, 5.0, "20261218", 600.0, "P")
        return o.orderRef == "ostop-1"
    ib = FakeIB([l1, t1, l2], refuse=refuse)
    b = opt_broker(ib, 4)
    with pytest.raises(RuntimeError):
        b.option_stop("SPY", "20261218", 600.0, "P", 4, 3.0, 2.8, "ostop-1")
    w = sorted((t.order.ocaGroup[:2], t.order.orderType, t.order.totalQuantity) for t in ib.working())
    assert w == [("g1", "LMT", 2), ("g1", "STP", 2), ("g2", "STP", 1)]   # 3 held: g1 whole, g2 shrunk, no leg lost


def test_the_wrapper_leaves_the_real_place_order_in_place():
    ib = FakeIB([])
    b = broker(ib, [held("KO", 10)])
    real = ib.placeOrder
    b.place(dict(type="stock_buy", symbol="KO", qty=1, limit=100.0, stop=90.0, account="paper"), "b1")
    assert ib.placeOrder == real and not b._undo


def test_an_option_stop_comes_back_when_the_new_one_is_refused():
    old = resting("SPY", StopLimitOrder("SELL", 2, 1.0, 1.5, tif="GTC", orderRef="old-a"), 1)
    old.contract = opt()
    ib = FakeIB([old], refuse=lambda c, o: o.orderRef == "new-b")
    b = opt_broker(ib, 2)
    with pytest.raises(RuntimeError) as e:
        b.option_stop("SPY", "20261218", 600.0, "P", 2, 2.0, 1.8, "new-b")
    assert "put back" in str(e.value) and [t.order.orderRef for t in ib.working()] == ["old-a"]


def test_no_stop_left_rings_at_once():
    from ibkr_bridge.service import Bridge
    rang = []
    br = object.__new__(Bridge)
    br.notify = lambda title, body, sym: rang.append(title)

    class Dead:
        def close(self):
            pass
    br.live_factory = lambda ro, acct=None: Dead()
    br.cfg = NS(live=NS(account="U1"))

    def boom(b):
        raise RuntimeError("IBKR rejected: x — COULD NOT put the old stop back: KO: y. NO STOP at IBKR now on KO")
    with pytest.raises(RuntimeError):
        br._with_broker(False, boom, live=True)
    assert rang == ["A holding has NO STOP at IBKR"]
    with pytest.raises(RuntimeError):
        br._with_broker(False, lambda b: (_ for _ in ()).throw(RuntimeError("IBKR rejected: plain")), live=True)
    assert len(rang) == 1                                                  # an ordinary refusal doesn't ring


# ---------------------------------------------------------------- what may come back after a failed swap
def test_a_stop_the_swap_never_touched_counts_against_what_comes_back():
    mine = resting("JNJ", StopLimitOrder("SELL", 5, 94.0, 95.0, tif="GTC", orderRef="sale1"), 1)
    other = resting("JNJ", StopLimitOrder("SELL", 10, 84.0, 85.0, tif="GTC", orderRef="stop2"), 2)
    pos = [held("JNJ", 15)]

    def refuse(c, o):                                # the sell filled 5, then was cancelled
        pos[0] = held("JNJ", 10)
        return o.orderType == "LMT"
    ib = FakeIB([mine, other], refuse=refuse)
    b = broker(ib, pos)
    with pytest.raises(RuntimeError) as e:
        b.place(dict(type="stock_sell", symbol="JNJ", qty=5, limit=100.0, account="paper", cancel_stops_of="sale1"), "x1")
    assert [t.order.orderRef for t in ib.working("JNJ")] == ["stop2"]      # 10 held, 10 covered: sale1 stays down
    assert "other stops already cover" in str(e.value)


def test_a_refused_trim_restores_only_up_to_what_is_held_beside_the_untouched_stop():
    a = resting("KO", StopLimitOrder("SELL", 5, 94.0, 95.0, tif="GTC", orderRef="a"), 1)
    bb = resting("KO", StopLimitOrder("SELL", 5, 89.0, 90.0, tif="GTC", orderRef="b"), 2)
    c = resting("KO", StopLimitOrder("SELL", 10, 84.0, 85.0, tif="GTC", orderRef="c"), 3)
    pos = [held("KO", 20)]

    def refuse(c_, o):
        if o.orderType == "LMT":
            pos[0] = held("KO", 15)
            return True
        return False
    ib = FakeIB([a, bb, c], refuse=refuse)
    b = broker(ib, pos)
    with pytest.raises(RuntimeError):
        b.place(sell(qty=12, keep_qty=8), "t1")
    w = {t.order.orderRef: t.order.totalQuantity for t in ib.working("KO")}
    assert sum(w.values()) == 15 and w["a"] == 5                           # never 20 on 15 held


def test_a_new_exit_that_only_drew_a_warning_is_working_so_nothing_is_put_back():
    old = resting("SPY", StopLimitOrder("SELL", 2, 1.0, 1.5, tif="GTC", orderRef="old-a"), 1)
    old.contract = opt()
    n = {"i": 0}

    def refuse(c, o):                                # the first exit: 399 before the open (live); the next: margin refusal
        n["i"] += 1
        return "warn" if n["i"] == 1 else o.orderRef == "new-b"
    ib = FakeIB([old], refuse=refuse)
    b = opt_broker(ib, 2)
    with pytest.raises(RuntimeError) as e:
        b.protect_option(dict(symbol="SPY", expiry="20261218", strike=600.0, right="P", protect={}), "new-b", 2, 5.0)
    assert [t.order.orderRef for t in ib.working()] == ["new-b"]            # the live exit alone, old one stays down
    assert "NO STOP at IBKR may be the case" in str(e.value)


def test_a_put_back_stop_that_drew_a_warning_is_put_back_not_no_stop():
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    ib = FakeIB([old], refuse=lambda c, o: True if o.orderRef == "new1" else "warn")
    b = broker(ib, [held("KO", 10)])
    with pytest.raises(RuntimeError) as e:
        b.place(stop_intent(), "new1")
    assert "put back on KO" in str(e.value) and "NO STOP" not in str(e.value)


def test_an_exit_that_filled_during_the_cancel_is_not_put_back_on_a_stale_position():
    take = resting("SPY", LimitOrder("SELL", 1, 10.0, tif="GTC", orderRef="e", ocaGroup="e-L1", ocaType=1), 1)
    stop = resting("SPY", StopOrder("SELL", 1, 2.5, tif="GTC", orderRef="e", ocaGroup="e-L1", ocaType=1), 2)
    take.contract = stop.contract = opt()
    ib = FakeIB([take, stop], fill_on_cancel={take.order.permId})
    b = opt_broker(ib, 1)                            # the portfolio push still says 1 held
    with pytest.raises(RuntimeError):
        b.place(dict(type="option_close", symbol="SPY", qty=1, limit=4.0, expiry="20261218", strike=600.0,
                     right="P", account="paper"), "close1")
    assert ib.working() == []                                              # a stop on 0 held would short


def test_an_inactive_new_order_is_cancelled_before_the_old_stop_returns():
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    ib = FakeIB([old], refuse=lambda c, o: o.orderRef == "new1")
    b = broker(ib, [held("KO", 10)])
    with pytest.raises(RuntimeError):
        b.place(stop_intent(), "new1")
    new = [t for t in ib.trades if t.order.orderRef == "new1"]
    assert new and all(t.orderStatus.status == "Cancelled" for t in new)   # parked orders can't wake up later


def test_a_stop_that_filled_is_never_copied_even_if_the_first_read_failed():
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    ib = FakeIB([old], refuse=lambda c, o: o.orderRef == "new1", fill_on_cancel={old.order.permId})
    b = broker(ib, [held("KO", 10)])                 # the position push still says 10
    good = b.account_state
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 2:                          # the read just before the stop is taken down
            raise TimeoutError("no answer")
        return good()
    b.account_state = flaky
    with pytest.raises(RuntimeError):
        b.place(stop_intent(), "new1")
    assert ib.working("KO") == []


def test_a_take_profit_is_not_protection_so_the_stop_still_comes_back():
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    tp = resting("KO", LimitOrder("SELL", 10, 120.0, tif="GTC", orderRef=""), 2)  # the owner's take-profit
    ib = FakeIB([old, tp], refuse=lambda c, o: o.orderRef == "new1")
    b = broker(ib, [held("KO", 10)])
    with pytest.raises(RuntimeError) as e:
        b.place(stop_intent(), "new1")
    assert sorted(t.order.orderRef for t in ib.working("KO")) == ["", "old1"] and "put back on KO" in str(e.value)


def test_a_new_order_ibkr_rejected_with_an_error_is_not_cover():
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)

    class IB(FakeIB):
        def placeOrder(self, c, o):
            tr = super().placeOrder(c, o)
            if o.orderRef == "new1":                 # 321 "Error validating request": status ValidationError
                tr.orderStatus.status = "ValidationError"
                tr.log = [NS(errorCode=321, message="Error validating request")]
            return tr
    ib = IB([old])
    b = broker(ib, [held("KO", 10)])
    with pytest.raises(RuntimeError) as e:
        b.place(stop_intent(), "new1")
    assert "put back on KO" in str(e.value)
    assert [t.order.orderRef for t in ib.working("KO") if t.orderStatus.status != "ValidationError"] == ["old1"]


def test_an_order_that_cancels_nothing_reads_no_extra_position():
    ib = FakeIB([])
    b = broker(ib, [held("KO", 10)])
    n = {"i": 0}
    real = b.account_state

    def count():
        n["i"] += 1
        return real()
    b.account_state = count
    b.place(dict(type="stock_buy", symbol="KO", qty=1, limit=100.0, stop=90.0, account="paper"), "b1")
    assert n["i"] == 1                                                     # only place()'s own read


def test_a_sell_that_part_filled_then_died_counts_even_when_the_position_read_lags():
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)

    class IB(FakeIB):
        def placeOrder(self, c, o):
            tr = super().placeOrder(c, o)
            if o.orderType == "LMT":                 # 5 sold, then IBKR cancelled the rest
                tr.orderStatus.status, tr.orderStatus.filled = "Cancelled", 5.0
            return tr
    ib = IB([old])
    b = broker(ib, [held("KO", 10)])                 # the portfolio push still says 10
    with pytest.raises(RuntimeError):
        b.place(sell(cancel_stops=True), "s1")
    assert [(t.order.orderRef, t.order.totalQuantity) for t in ib.working("KO")] == [("old1", 5)]


def test_a_fill_during_the_position_read_is_counted_once():
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    ib = FakeIB([old], refuse=lambda c, o: o.orderRef == "new1")
    pos = [held("KO", 10)]
    b = broker(ib, pos)
    real = b.account_state
    n = {"i": 0}

    def reading():
        n["i"] += 1
        if n["i"] == 2:                              # the snapshot read: 3 shares of the stop fill meanwhile
            old.orderStatus.filled = 3.0
            pos[0] = held("KO", 7)
        return real()
    b.account_state = reading
    with pytest.raises(RuntimeError):
        b.place(stop_intent(), "new1")
    assert [(t.order.orderRef, t.order.totalQuantity) for t in ib.working("KO")] == [("old1", 7)]


def test_every_refused_new_order_is_cancelled_before_the_old_stop_returns():
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    seen = []

    class IB(FakeIB):
        def placeOrder(self, c, o):
            tr = super().placeOrder(c, o)
            if o.orderRef == "new1":
                tr.orderStatus.status = "ValidationError"
                tr.log = [NS(errorCode=321, message="Error validating request")]
            return tr

        def cancelOrder(self, o):
            seen.append(o.orderRef)
            super().cancelOrder(o)
    ib = IB([old])
    b = broker(ib, [held("KO", 10)])
    with pytest.raises(RuntimeError):
        b.place(stop_intent(), "new1")
    assert "new1" in seen                            # it may be live at IBKR: cancelled before old1 comes back


def test_an_unconfirmed_cancel_of_a_refused_order_keeps_the_old_stop_down_and_rings():
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)

    class IB(FakeIB):
        def placeOrder(self, c, o):
            tr = super().placeOrder(c, o)
            if o.orderRef == "new1":
                tr.orderStatus.status = "ValidationError"
                tr.log = [NS(errorCode=321, message="Error validating request")]
            return tr

        def cancelOrder(self, o):
            if o.orderRef == "new1":                 # PendingCancel: not landed yet
                for t in self.trades:
                    if t.order is o:
                        t.orderStatus.status = "PendingCancel"
                return
            super().cancelOrder(o)
    ib = IB([old])
    b = broker(ib, [held("KO", 10)])
    with pytest.raises(RuntimeError) as e:
        b.place(stop_intent(), "new1")
    assert "NO STOP at IBKR may be the case" in str(e.value)
    assert [t.order.orderRef for t in ib.working("KO")] == ["new1"]        # old1 not stacked on top of it


# ---------------------------------------------------------------- selling PART of an option
def test_a_partial_option_close_resizes_the_stop_instead_of_cancelling_it():
    stop = resting("SPY", StopOrder("SELL", 3, 2.5, tif="GTC", orderRef="old-1"), 1)
    stop.contract = opt()
    ib = FakeIB([stop])
    b = opt_broker(ib, 3)
    b.place(dict(type="option_close", symbol="SPY", qty=1, limit=4.0, expiry="20261218", strike=600.0, right="P",
                 account="paper"), "scale1")
    w = ib.working()
    stops = [t for t in w if t.order.orderType == "STP"]
    sells = [t for t in w if t.order.orderRef == "scale1"]
    assert [t.order.totalQuantity for t in stops] == [2] and stops[0] is stop      # same order, resized 3 -> 2
    assert [t.order.totalQuantity for t in sells] == [1]


def test_a_refused_partial_close_puts_the_stop_back_to_its_full_size():
    stop = resting("SPY", StopOrder("SELL", 3, 2.5, tif="GTC", orderRef="old-1"), 1)
    stop.contract = opt()
    ib = FakeIB([stop], refuse=lambda c, o: o.orderRef == "scale1")
    b = opt_broker(ib, 3)
    with pytest.raises(RuntimeError):
        b.place(dict(type="option_close", symbol="SPY", qty=1, limit=4.0, expiry="20261218", strike=600.0,
                     right="P", account="paper"), "scale1")
    assert [t.order.totalQuantity for t in ib.working() if t.order.orderType == "STP"] == [3]


def test_a_partial_close_shrinks_an_oca_group_whole_and_a_full_close_still_cancels_all():
    take = NS(**resting("SPY", LimitOrder("SELL", 2, 10.0, tif="GTC", orderRef="e", ocaGroup="g1", ocaType=1),
                        1).__dict__)
    stp = NS(**resting("SPY", StopOrder("SELL", 2, 2.5, tif="GTC", orderRef="e", ocaGroup="g1", ocaType=1),
                       2).__dict__)
    take.contract = stp.contract = opt()
    ib = FakeIB([take, stp])
    b = opt_broker(ib, 2)
    b.place(dict(type="option_close", symbol="SPY", qty=1, limit=4.0, expiry="20261218", strike=600.0, right="P",
                 account="paper"), "scale1")
    left = sorted((t.order.orderType, t.order.totalQuantity) for t in ib.working() if t.order.orderRef == "e")
    assert left == [("LMT", 1), ("STP", 1)]                         # the pair covers 1, not 2 (and not 0)
    b.positions[0] = Position("SPY", "OPT", 1, 5.0, 5.0, "20261218", 600.0, "P")
    b.place(dict(type="option_close", symbol="SPY", qty=1, limit=4.0, expiry="20261218", strike=600.0, right="P",
                 account="paper"), "scale2")
    # all of what's left sold: every other SELL on the contract goes first (incl. the earlier sale) — never more
    # resting to sell than is held
    assert [t.order.orderRef for t in ib.working()] == ["scale2"]


def test_a_slow_cancel_is_waited_for_not_refused():
    stop = resting("SPY", StopOrder("SELL", 1, 2.5, tif="GTC", orderRef="old-1"), 1)
    stop.contract = opt()
    ib = FakeIB([stop], stuck={stop.order.permId})
    ticks = {"n": 0}

    def sleep(s=0):                                  # IBKR confirms the cancel after ~3 s
        ticks["n"] += 1
        if ticks["n"] >= 3:
            stop.orderStatus.status = "Cancelled"
    ib.sleep = sleep
    b = opt_broker(ib, 1)
    b.place(dict(type="option_close", symbol="SPY", qty=1, limit=4.0, expiry="20261218", strike=600.0, right="P",
                 account="paper"), "close1")
    assert [t.order.orderRef for t in ib.working()] == ["close1"]


def test_an_unconfirmed_resize_then_cancel_is_put_back_once_at_its_first_size():
    stop = resting("SPY", StopOrder("SELL", 3, 2.5, tif="GTC", orderRef="old-1"), 1)
    stop.contract = opt()
    ib = FakeIB([stop], refuse=lambda c, o: o.orderRef == "scale1")
    real = ib.placeOrder

    def place(c, o):                                 # IBKR never applies the resize (read back still 3)
        if o is stop.order:
            o.totalQuantity = 3
            return stop
        return real(c, o)
    ib.placeOrder = place
    b = opt_broker(ib, 3)
    with pytest.raises(RuntimeError):
        b.place(dict(type="option_close", symbol="SPY", qty=1, limit=4.0, expiry="20261218", strike=600.0,
                     right="P", account="paper"), "scale1")
    stops = [t for t in ib.working() if t.order.orderType == "STP"]
    assert [t.order.totalQuantity for t in stops] == [3]            # one stop for the 3 held, not two


def test_an_exit_that_fills_during_the_resize_shrinks_the_rest_again():
    a = resting("SPY", StopOrder("SELL", 2, 2.5, tif="GTC", orderRef="old-1"), 1)
    bb = resting("SPY", StopOrder("SELL", 1, 2.0, tif="GTC", orderRef="old-1"), 2)
    a.contract = bb.contract = opt()
    ib = FakeIB([a, bb], fill_on_cancel={a.order.permId})    # the 2-lot stop fills while it's being cancelled
    b = opt_broker(ib, 3)                                     # the portfolio push still says 3
    b.place(dict(type="option_close", symbol="SPY", qty=2, limit=4.0, expiry="20261218", strike=600.0, right="P",
                 account="paper"), "scale1")
    rest = sum(t.order.totalQuantity for t in ib.working() if t.order.orderType == "STP")
    sale = sum(t.order.totalQuantity for t in ib.working() if t.order.orderRef == "scale1")
    assert sale == 1 and rest + sale <= 1                     # 1 held now: never more resting to sell than that


def test_a_cancel_ibkr_never_confirms_is_not_put_back_as_a_second_copy():
    a = resting("SPY", StopOrder("SELL", 2, 2.5, tif="GTC", orderRef="old-1"), 1)
    bb = resting("SPY", StopOrder("SELL", 1, 2.0, tif="GTC", orderRef="old-1"), 2)
    a.contract = bb.contract = opt()
    ib = FakeIB([a, bb], stuck={a.order.permId})             # IBKR never confirms the 2-lot's cancel
    b = opt_broker(ib, 3)
    with pytest.raises(RuntimeError):
        b.place(dict(type="option_close", symbol="SPY", qty=2, limit=4.0, expiry="20261218", strike=600.0,
                     right="P", account="paper"), "scale1")
    rest = sum(t.order.totalQuantity for t in ib.working() if t.order.orderType == "STP")
    assert rest <= 3 and not [t for t in ib.working() if t.order.orderRef == "scale1"]


def test_replacing_option_exits_sizes_from_what_is_held_after_an_old_exit_filled():
    a = resting("SPY", StopOrder("SELL", 2, 2.5, tif="GTC", orderRef="old-1"), 1)
    bb = resting("SPY", StopOrder("SELL", 1, 2.0, tif="GTC", orderRef="old-1"), 2)
    a.contract = bb.contract = opt()
    ib = FakeIB([a, bb], fill_on_cancel={bb.order.permId})    # the 1-lot fills while it is cancelled
    b = opt_broker(ib, 3)                                      # the position read still says 3
    b.option_stop("SPY", "20261218", 600.0, "P", 3, 3.0, 2.8, "ostop-1")
    new = [t for t in ib.working() if t.order.orderType == "STP LMT"]
    assert sum(t.order.totalQuantity for t in new) == 2        # 2 held now, not 3


def test_an_option_stop_from_chat_sizes_from_what_is_held_after_an_old_exit_filled():
    a = resting("SPY", StopOrder("SELL", 2, 2.5, tif="GTC", orderRef="old-1"), 1)
    a.contract = opt()
    ib = FakeIB([a], fill_on_cancel={a.order.permId})          # the old stop fills while it is cancelled
    b = opt_broker(ib, 3)
    b.option_stop("SPY", "20261218", 600.0, "P", 3, 3.0, 2.8, "ostop-1")
    new = [t for t in ib.working() if t.order.orderRef == "ostop-1"]
    assert [t.order.totalQuantity for t in new] == [1]         # 3 - 2 filled


def test_an_empty_position_read_after_the_cancel_is_read_again_not_trusted_at_once():
    a = resting("SPY", StopOrder("SELL", 3, 2.5, tif="GTC", orderRef="old-1"), 1)
    a.contract = opt()
    ib = FakeIB([a])
    b = opt_broker(ib, 3)
    reads = iter([3, 3, 0, 3, 3, 3, 3])                         # one empty portfolio push right after the cancel
    b.account_state = lambda: AccountState("DU1", 50_000, 20_000, 20_000, positions=[
        Position("SPY", "OPT", next(reads, 3), 5.0, 5.0, "20261218", 600.0, "P")])
    b.option_stop("SPY", "20261218", 600.0, "P", 3, 3.0, 2.8, "ostop-1")
    new = [t for t in ib.working() if t.order.orderType == "STP LMT"]
    assert sum(t.order.totalQuantity for t in new) == 3          # protected again, not left with no stop


def test_two_empty_reads_are_checked_against_ibkrs_position_list():
    a = resting("SPY", StopOrder("SELL", 3, 2.5, tif="GTC", orderRef="old-1"), 1)
    a.contract = opt()
    ib = FakeIB([a])
    ib.reqPositions = lambda: [NS(account="DU1", contract=opt(), position=3.0)]
    b = opt_broker(ib, 3)
    reads = iter([3, 3, 0, 0, 0, 0])                           # the portfolio push comes back empty twice
    b.account_state = lambda: AccountState("DU1", 50_000, 20_000, 20_000, positions=[
        Position("SPY", "OPT", next(reads, 0), 5.0, 5.0, "20261218", 600.0, "P")])
    b.option_stop("SPY", "20261218", 600.0, "P", 3, 3.0, 2.8, "ostop-1")
    assert sum(t.order.totalQuantity for t in ib.working() if t.order.orderType == "STP LMT") == 3
    # truly gone (the position list agrees): nothing is placed on contracts that aren't held
    a2 = resting("SPY", StopOrder("SELL", 3, 2.5, tif="GTC", orderRef="old-1"), 1)
    a2.contract = opt()
    ib2 = FakeIB([a2])
    other = NS(symbol="SPY", secType="OPT", conId=999, lastTradeDateOrContractMonth="20261218", strike=590.0, right="P")
    ib2.reqPositions = lambda: [NS(account="DU1", contract=other, position=5.0)]   # another contract: doesn't count
    b2 = opt_broker(ib2, 3)
    reads2 = iter([3, 3, 0, 0, 0, 0])
    b2.account_state = lambda: AccountState("DU1", 50_000, 20_000, 20_000, positions=[
        Position("SPY", "OPT", next(reads2, 0), 5.0, 5.0, "20261218", 600.0, "P")])
    with pytest.raises(RuntimeError):
        b2.option_stop("SPY", "20261218", 600.0, "P", 3, 3.0, 2.8, "ostop-1")
    assert not [t for t in ib2.working() if t.order.orderType == "STP LMT"]


def test_the_position_list_counts_only_this_account_and_long_contracts():
    ib = FakeIB([])
    b = opt_broker(ib, 0)
    ib.reqPositions = lambda: [NS(account="DU2", contract=opt(), position=3.0),
                               NS(account="DU1", contract=opt(), position=-2.0)]
    assert b._positions_qty(opt()) == 0
    ib.reqPositions = lambda: [NS(account="DU1", contract=opt(), position=2.0)]
    assert b._positions_qty(opt()) == 2


def test_a_refused_replace_after_a_glitchy_empty_read_puts_the_old_stop_back():
    old = resting("SPY", StopOrder("SELL", 3, 2.5, tif="GTC", orderRef="old-1"), 1)
    old.contract = opt()
    ib = FakeIB([old], refuse=lambda c, o: o.orderType == "STP LMT")
    ib.reqPositions = lambda: [NS(account="DU1", contract=opt(), position=3.0)]
    b = opt_broker(ib, 3)
    reads = iter([3, 3])                                           # then every portfolio read comes back empty
    b.account_state = lambda: AccountState("DU1", 50_000, 20_000, 20_000, positions=[
        Position("SPY", "OPT", next(reads, 0), 5.0, 5.0, "20261218", 600.0, "P")])
    with pytest.raises(RuntimeError):
        b.option_stop("SPY", "20261218", 600.0, "P", 3, 3.0, 2.8, "ostop-1")
    back = [t for t in ib.working() if t.order.orderType == "STP"]
    assert [t.order.totalQuantity for t in back] == [3]               # the old stop, for what is really held
