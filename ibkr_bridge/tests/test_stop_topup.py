"""Partly stopped holdings get a stop for every share.

When a holding of 2 shares has a working stop for 1, the positions board flags it (warn) and the positions
fixer proposes a TOP-UP stop (rule stop_topup, add_only) for the uncovered shares at the highest stop
already resting. The broker never cancels or moves the working stop, and adds only what IBKR itself shows
uncovered.
"""
import json
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest
from ib_async import LimitOrder, StopLimitOrder

from ibkr_bridge import executor
from ibkr_bridge.broker import describe
from ibkr_bridge.tests.test_executor import bridge as make_bridge
from ibkr_bridge.tests.test_stopswap import FakeIB, broker, held, resting
from ibkr_bridge.models import Position


def topup(sym="KO", qty=1, stop=90.0):
    return dict(type="stock_stop", symbol=sym, qty=qty, stop=stop, limit=stop, add_only=True, account="paper",
                meta={"strategy": "protect", "rule": "stop_topup"})


# ---------------------------------------------------------------- broker: add, never replace
def test_add_only_keeps_the_working_stop_and_adds_one_for_the_rest():
    old = resting("KO", StopLimitOrder("SELL", 1, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    ib = FakeIB([old])
    b = broker(ib, [held("KO", 2)])
    b.place(topup(qty=1), "new1")
    w = ib.working("KO")
    assert old in w and old.orderStatus.status == "Submitted"               # untouched, same order
    new = [t for t in w if t.order.orderRef == "new1"]
    assert len(new) == 1 and new[0].order.totalQuantity == 1 and new[0].order.auxPrice == 90.0


def test_add_only_never_adds_more_than_no_order_covers():
    old = resting("KO", StopLimitOrder("SELL", 1, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    ib = FakeIB([old])
    b = broker(ib, [held("KO", 2)])
    b.place(topup(qty=2), "new1")                                            # asked for 2, only 1 is uncovered
    assert [t.order.totalQuantity for t in ib.working("KO") if t.order.orderRef == "new1"] == [1]


def test_add_only_counts_working_sales_too():
    stop = resting("KO", StopLimitOrder("SELL", 1, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    sale = resting("KO", LimitOrder("SELL", 1, 120.0, tif="GTC", orderRef="by_owner"), 2)
    ib = FakeIB([stop, sale])
    b = broker(ib, [held("KO", 3)])
    b.place(topup(qty=2), "new1")
    assert [t.order.totalQuantity for t in ib.working("KO") if t.order.orderRef == "new1"] == [1]


def test_add_only_with_every_share_covered_adds_nothing_and_touches_nothing():
    old = resting("KO", StopLimitOrder("SELL", 2, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    ib = FakeIB([old])
    b = broker(ib, [held("KO", 2)])
    with pytest.raises(RuntimeError) as e:
        b.place(topup(qty=1), "new1")
    assert "no stop added" in str(e.value)
    assert ib.working("KO") == [old] and old.orderStatus.status == "Submitted"


def test_add_only_counts_a_stop_being_cancelled_as_cover():
    going = resting("KO", StopLimitOrder("SELL", 1, 88.0, 90.0, tif="GTC", orderRef="a"), 1, status="PendingCancel")
    old = resting("KO", StopLimitOrder("SELL", 1, 88.0, 90.0, tif="GTC", orderRef="b"), 2)
    ib = FakeIB([going, old])
    b = broker(ib, [held("KO", 2)])
    with pytest.raises(RuntimeError):                                       # it may still fill: never add on top
        b.place(topup(qty=1), "new1")


def test_add_only_leaves_out_the_stop_of_a_buy_still_waiting():
    old = resting("KO", StopLimitOrder("SELL", 1, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    bid = resting("KO", LimitOrder("BUY", 3, 85.0, tif="GTC", orderRef="bid"), 7)
    child = resting("KO", StopLimitOrder("SELL", 3, 78.0, 80.0, tif="GTC", orderRef="bid"), 8)
    child.order.parentId = bid.order.orderId
    ib = FakeIB([old, bid, child])
    b = broker(ib, [held("KO", 2)])
    b.place(topup(qty=1), "new1")
    assert [t.order.totalQuantity for t in ib.working("KO") if t.order.orderRef == "new1"] == [1]
    assert child.orderStatus.status == "Submitted"


def test_a_stop_without_add_only_still_replaces_the_working_one():
    old = resting("KO", StopLimitOrder("SELL", 1, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    ib = FakeIB([old])
    b = broker(ib, [held("KO", 2)])
    it = topup(qty=2)
    it.pop("add_only")
    b.place(it, "new1")
    assert [t.order.orderRef for t in ib.working("KO")] == ["new1"]


def test_the_order_line_says_the_working_stop_stays():
    assert "ADDED" in " ".join(describe(topup())) and "stays" in " ".join(describe(topup()))
    it = topup()
    it.pop("add_only")
    assert "replaces" in " ".join(describe(it))


# ---------------------------------------------------------------- the positions fixer
def _snap(tmp_path, qty=2, orders=None, last=100.0):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        at=datetime.now(timezone.utc).isoformat(),
        all_positions=[dict(symbol="LIN", sec_type="STK", qty=qty, avg_cost=80.0, market_price=last,
                            account="U7654321")],
        open_orders=orders if orders is not None else [
            dict(order_id=101, perm_id=1001, symbol="LIN", action="SELL", type="STP LMT", stop=90.0, qty=1,
                 sec_type="STK", account="U7654321", ref="s1")])))


def _two_looks(b, tmp_path):
    now = datetime.now(timezone.utc)
    first = executor.cycle(b, None, now, log=lambda *a: None, force=True)
    p = tmp_path / "executor.json"
    st = json.loads(p.read_text())
    st["seen"] = {k: v - 200 for k, v in st["seen"].items()}
    p.write_text(json.dumps(st))
    return first, executor.cycle(b, None, now, log=lambda *a: None, force=True)


def _stops(b):
    return [p for p in b.store.list(statuses=("proposed", "approved")) if p["intent"]["type"] == "stock_stop"]


def test_fixer_adds_a_stop_for_the_uncovered_share_at_the_working_level(tmp_path):
    b, _ = make_bridge(tmp_path, [Position("LIN", "STK", 2, 80.0, 100.0)])
    _snap(tmp_path)
    first, lines = _two_looks(b, tmp_path)
    assert first == []                                                      # seen once: only noted
    assert lines and "LIN" in lines[0] and "90.0" in lines[0]
    s = _stops(b)
    assert len(s) == 1
    it = s[0]["intent"]
    assert (it["qty"], it["stop"], it["add_only"], it["meta"]["rule"]) == (1, 90.0, True, "stop_topup")
    assert s[0]["status"] == "proposed"


def test_fixer_does_nothing_when_a_sale_covers_the_rest(tmp_path):
    b, _ = make_bridge(tmp_path, [Position("LIN", "STK", 2, 80.0, 100.0)])
    _snap(tmp_path, orders=[
        dict(order_id=101, symbol="LIN", action="SELL", type="STP LMT", stop=90.0, qty=1, sec_type="STK", ref="s1"),
        dict(order_id=102, symbol="LIN", action="SELL", type="LMT", qty=1, sec_type="STK")])
    _two_looks(b, tmp_path)
    assert _stops(b) == []


def test_fixer_never_proposes_twice_while_one_waits(tmp_path):
    b, _ = make_bridge(tmp_path, [Position("LIN", "STK", 2, 80.0, 100.0)])
    _snap(tmp_path)
    _two_looks(b, tmp_path)
    st = json.loads((tmp_path / "executor.json").read_text())
    st["acted"] = {}
    (tmp_path / "executor.json").write_text(json.dumps(st))
    executor.cycle(b, None, datetime.now(timezone.utc), log=lambda *a: None, force=True)
    assert len(_stops(b)) == 1


def test_fixer_leaves_it_when_the_price_is_at_the_stop(tmp_path):
    b, _ = make_bridge(tmp_path, [Position("LIN", "STK", 2, 80.0, 90.5)])
    _snap(tmp_path, last=90.5)
    _two_looks(b, tmp_path)
    assert _stops(b) == []


def test_fixer_leaves_a_holding_the_owner_marked_hands_off(tmp_path):
    from ibkr_bridge import handsoff
    b, _ = make_bridge(tmp_path, [Position("LIN", "STK", 2, 80.0, 100.0)])
    handsoff.set_symbol(tmp_path, "LIN", True, by="Owner (test)")
    _snap(tmp_path)
    _two_looks(b, tmp_path)
    assert [p for p in b.store.list(limit=50) if p["intent"]["type"] == "stock_stop"] == []   # not even proposed


def test_the_owners_own_holding_gets_it_too_and_hands_off_mine_does_not_refuse_it(tmp_path):
    from ibkr_bridge import handsoff
    b, _ = make_bridge(tmp_path, [Position("LIN", "STK", 2, 80.0, 100.0)])
    (tmp_path / "journal").mkdir()
    (tmp_path / "journal" / "fills.json").write_text(json.dumps({"f": dict(
        sym="LIN", t=datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc).isoformat(), side="BOT", qty=1, px=90.0,
        book="real", sec="STK", ref="")}))
    handsoff._FILLS.clear()
    handsoff.set_mine(tmp_path, True, by="Owner (test)")
    assert handsoff.is_owner(tmp_path, "LIN", b.store)
    _snap(tmp_path)
    _two_looks(b, tmp_path)
    s = _stops(b)
    assert len(s) == 1 and s[0]["status"] == "proposed"                    # not refused as "hands off"
    assert handsoff.violation(tmp_path, s[0]["intent"], b.store) is None


def test_a_fractional_remainder_is_left_alone(tmp_path):
    b, _ = make_bridge(tmp_path, [Position("LIN", "STK", 1.5, 80.0, 100.0)])
    _snap(tmp_path, qty=1.5)
    _two_looks(b, tmp_path)
    assert _stops(b) == []


def test_at_most_three_tries_a_day(tmp_path):
    b, _ = make_bridge(tmp_path, [Position("LIN", "STK", 2, 80.0, 100.0)])
    st, row = {}, dict(symbol="LIN", qty=2, stopQty=1, workingSells=0, waitingSells=0, stopAtIBKR=90.0,
                       last=100.0, account="U7654321")
    now = datetime.now(timezone.utc)
    et = now.astimezone(executor.ET)
    for _ in range(executor.TOPUP_MAX_DAY):
        line, ask = executor._top_up(b, tmp_path, st, row, now, et)
        assert line
        for p in _stops(b):
            b.store.set_status(p["id"], "error", "test")
    line, ask = executor._top_up(b, tmp_path, st, row, now, et)
    assert line is None and ask and "tries today" in ask


def test_the_one_door_and_standing_rules_treat_it_as_protection(tmp_path):
    from ibkr_bridge import autojudge, handsoff, standing
    from ibkr_bridge.config import StandingConfig
    it = dict(topup(), account="live", purpose="sleeve")
    assert "stop_topup" in autojudge.EMERGENCY_RULES                         # acts even when Claude is down
    c = NS(standing=StandingConfig(exits=True), state_path=tmp_path)
    assert standing.rule_for(c, None, {"id": "t", "status": "proposed", "intent": it}) == "exits"
    assert "stop_topup" in autojudge.SYSTEM


def test_approval_check_does_not_call_it_a_lower_stop(tmp_path):
    b, _ = make_bridge(tmp_path, [Position("LIN", "STK", 2, 80.0, 100.0)])
    fake = NS(open_orders=lambda: [dict(order_id=101, symbol="LIN", action="SELL", type="STP LMT", stop=90.0,
                                        qty=1, sec_type="STK")])
    it = dict(topup("LIN", 1, 90.0), account="live", purpose="sleeve")
    assert b._stop_vs_broker(fake, it, None) == []


def test_a_waiting_sale_decides_first(tmp_path):
    b, _ = make_bridge(tmp_path, [Position("LIN", "STK", 2, 80.0, 100.0)])
    row = dict(symbol="LIN", qty=2, stopQty=1, workingSells=0, waitingSells=1, stopAtIBKR=90.0, last=100.0,
               account="U7654321")
    now = datetime.now(timezone.utc)
    assert executor._top_up(b, tmp_path, {}, row, now, now.astimezone(executor.ET)) == (None, None)
    assert _stops(b) == []


# ---------------------------------------------------------------- partly filled buys
def test_add_only_counts_the_stop_of_a_partly_filled_buy_in_full():
    old = resting("KO", StopLimitOrder("SELL", 1, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    bid = resting("KO", LimitOrder("BUY", 3, 85.0, tif="GTC", orderRef="bid"), 7)
    bid.orderStatus.filled = 1                                              # 1 of 3 filled: its stop for 3 is live
    child = resting("KO", StopLimitOrder("SELL", 3, 78.0, 80.0, tif="GTC", orderRef="bid"), 8)
    child.order.parentId = bid.order.orderId
    ib = FakeIB([old, bid, child])
    b = broker(ib, [held("KO", 2)])
    with pytest.raises(RuntimeError):                                       # 1 + 3 already >= 2 held: nothing added
        b.place(topup(qty=1), "new1")
    assert not [t for t in ib.working("KO") if t.order.orderRef == "new1"]


def test_add_only_counts_a_stop_in_an_error_state_as_cover():
    odd = resting("KO", StopLimitOrder("SELL", 1, 88.0, 90.0, tif="GTC", orderRef="a"), 1, status="ValidationError")
    old = resting("KO", StopLimitOrder("SELL", 1, 88.0, 90.0, tif="GTC", orderRef="b"), 2)
    ib = FakeIB([odd, old])
    b = broker(ib, [held("KO", 2)])
    with pytest.raises(RuntimeError):                                       # it may still be live: never add on top
        b.place(topup(qty=1), "new1")


def test_board_counts_a_partly_filled_buys_stop_and_the_fixer_adds_nothing(tmp_path):
    b, _ = make_bridge(tmp_path, [Position("LIN", "STK", 2, 80.0, 100.0)])
    _snap(tmp_path, orders=[
        dict(order_id=101, symbol="LIN", action="SELL", type="STP LMT", stop=90.0, qty=1, sec_type="STK", ref="s1"),
        dict(order_id=103, symbol="LIN", action="BUY", type="LMT", qty=3, sec_type="STK", ref="bid1", filled=1),
        dict(order_id=104, symbol="LIN", action="SELL", type="STP LMT", stop=80.0, qty=3, sec_type="STK", ref="bid1",
             parent=103)])
    from ibkr_bridge.positions import build
    row = build(tmp_path, b.store, datetime.now(timezone.utc))["stocks"][0]
    assert row["buyStopsLive"] == 3
    _two_looks(b, tmp_path)
    assert _stops(b) == []


def test_a_stop_placed_by_hand_is_the_owners_to_widen(tmp_path):
    b, _ = make_bridge(tmp_path, [Position("LIN", "STK", 2, 80.0, 100.0)])
    _snap(tmp_path, orders=[dict(order_id=101, symbol="LIN", action="SELL", type="STP LMT", stop=90.0, qty=1,
                                 sec_type="STK", ref="")])
    _two_looks(b, tmp_path)
    assert _stops(b) == []
    st = json.loads((tmp_path / "executor.json").read_text())
    assert any(k.endswith("|hand") for k in st.get("handed", {}))


def test_a_trailing_stop_is_never_copied(tmp_path):
    b, _ = make_bridge(tmp_path, [Position("LIN", "STK", 2, 80.0, 100.0)])
    _snap(tmp_path, orders=[dict(order_id=101, symbol="LIN", action="SELL", type="TRAIL", stop=10.0, qty=1,
                                 sec_type="STK", ref="t1")])
    _two_looks(b, tmp_path)
    assert _stops(b) == []


def test_never_inside_a_days_move_of_the_price(tmp_path):
    b, _ = make_bridge(tmp_path, [Position("LIN", "STK", 2, 80.0, 100.0)])
    row = dict(symbol="LIN", kind="stock", qty=2, stopQty=1, workingSells=0, waitingSells=0, stopAtIBKR=98.5,
               last=100.0, account="U7654321")                            # 1.5% under the price
    now = datetime.now(timezone.utc)
    line, q = executor._top_up(b, tmp_path, {}, row, now, now.astimezone(executor.ET))
    assert line is None and q and "day's move" in q and _stops(b) == []


def test_hands_off_on_the_name_refuses_it_at_the_one_door_too(tmp_path):
    from ibkr_bridge import handsoff
    it = dict(topup("LIN", 1, 90.0), account="live", purpose="sleeve")
    assert handsoff.violation(tmp_path, it) is None
    handsoff.set_symbol(tmp_path, "LIN", True, by="Owner (test)")         # switched on after it was proposed
    assert handsoff.violation(tmp_path, it, None)


def test_the_order_snapshot_carries_fills():
    import inspect
    from ibkr_bridge.broker import IBKRBroker
    assert "filled=float(" in inspect.getsource(IBKRBroker.open_orders)


def test_no_second_stop_on_shares_a_filling_buys_stop_covers(tmp_path):
    b, _ = make_bridge(tmp_path, [Position("LIN", "STK", 1, 95.0, 100.0)])
    _snap(tmp_path, qty=1, orders=[
        dict(order_id=103, symbol="LIN", action="BUY", type="LMT", qty=3, sec_type="STK", ref="bid1", filled=1),
        dict(order_id=104, symbol="LIN", action="SELL", type="STP LMT", stop=80.0, qty=3, sec_type="STK", ref="bid1",
             parent=103)])
    from ibkr_bridge.positions import build
    row = build(tmp_path, b.store, datetime.now(timezone.utc))["stocks"][0]
    assert not [p for p in row["problems"] if p["severity"] == "danger"]
    _two_looks(b, tmp_path)
    assert _stops(b) == []


def test_restore_covers_only_what_a_filling_buys_stop_does_not(tmp_path, monkeypatch):
    b, _ = make_bridge(tmp_path, [Position("LIN", "STK", 5, 95.0, 100.0)])
    _snap(tmp_path, qty=5, orders=[
        dict(order_id=103, symbol="LIN", action="BUY", type="LMT", qty=3, sec_type="STK", ref="bid1", filled=1),
        dict(order_id=104, symbol="LIN", action="SELL", type="STP LMT", stop=80.0, qty=3, sec_type="STK", ref="bid1",
             parent=103)])
    monkeypatch.setattr("ibkr_bridge.room.entry_intent", lambda store, sym: {"stop": 90.0, "meta": {}})
    _two_looks(b, tmp_path)
    s = _stops(b)
    assert len(s) == 1 and s[0]["intent"]["qty"] == 2                      # 5 held - 3 the filling buy's stop sells


def test_a_normal_stop_never_stacks_on_a_filling_buys_stop():
    """Whatever the snapshot says, IBKR's live orders cap an ordinary stop at the broker."""
    old = resting("KO", StopLimitOrder("SELL", 4, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    bid = resting("KO", LimitOrder("BUY", 3, 85.0, tif="GTC", orderRef="bid"), 7)
    bid.orderStatus.filled = 1
    child = resting("KO", StopLimitOrder("SELL", 3, 78.0, 80.0, tif="GTC", orderRef="bid"), 8)
    child.order.parentId = bid.order.orderId
    ib = FakeIB([old, bid, child])
    b = broker(ib, [held("KO", 5)])
    it = topup(qty=5)
    it.pop("add_only")
    b.place(it, "new1")
    new = [t for t in ib.working("KO") if t.order.orderRef == "new1"]
    assert [t.order.totalQuantity for t in new] == [2]                     # 5 held - the filling buy's 3
    assert child.orderStatus.status == "Submitted" and old.orderStatus.status == "Cancelled"


def test_a_normal_stop_on_shares_only_a_filling_buys_stop_covers_is_refused_and_nothing_lost():
    old = resting("KO", StopLimitOrder("SELL", 1, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    bid = resting("KO", LimitOrder("BUY", 3, 85.0, tif="GTC", orderRef="bid"), 7)
    bid.orderStatus.filled = 1
    child = resting("KO", StopLimitOrder("SELL", 3, 78.0, 80.0, tif="GTC", orderRef="bid"), 8)
    child.order.parentId = bid.order.orderId
    ib = FakeIB([old, bid, child])
    b = broker(ib, [held("KO", 1)])
    it = topup(qty=1)
    it.pop("add_only")
    with pytest.raises(RuntimeError) as e:
        b.place(it, "new1")
    assert "still filling" in str(e.value)
    assert not [t for t in ib.working("KO") if t.order.orderRef == "new1"]


def test_an_unfilled_buys_stop_does_not_cap_a_normal_stop():
    bid = resting("KO", LimitOrder("BUY", 3, 85.0, tif="GTC", orderRef="bid"), 7)
    child = resting("KO", StopLimitOrder("SELL", 3, 78.0, 80.0, tif="GTC", orderRef="bid"), 8)
    child.order.parentId = bid.order.orderId
    ib = FakeIB([bid, child])
    b = broker(ib, [held("KO", 2)])
    it = topup(qty=2)
    it.pop("add_only")
    b.place(it, "new1")
    assert [t.order.totalQuantity for t in ib.working("KO") if t.order.orderRef == "new1"] == [2]


def test_a_fraction_beside_a_filling_buys_stop_is_no_alarm(tmp_path):
    b, _ = make_bridge(tmp_path, [Position("LIN", "STK", 3.5, 95.0, 100.0)])
    _snap(tmp_path, qty=3.5, orders=[
        dict(order_id=103, symbol="LIN", action="BUY", type="LMT", qty=5, sec_type="STK", ref="bid1", filled=3),
        dict(order_id=104, symbol="LIN", action="SELL", type="STP LMT", stop=80.0, qty=3, sec_type="STK", ref="bid1",
             parent=103)])
    from ibkr_bridge.positions import build
    row = build(tmp_path, b.store, datetime.now(timezone.utc))["stocks"][0]
    assert not [p for p in row["problems"] if p["severity"] == "danger"]


def test_exactly_covered_by_a_filling_buys_stop_places_no_zero_share_stop():
    bid = resting("KO", LimitOrder("BUY", 5, 85.0, tif="GTC", orderRef="bid"), 7)
    bid.orderStatus.filled = 3
    child = resting("KO", StopLimitOrder("SELL", 3, 78.0, 80.0, tif="GTC", orderRef="bid"), 8)
    child.order.parentId = bid.order.orderId
    ib = FakeIB([bid, child])
    b = broker(ib, [held("KO", 3)])
    it = topup(qty=3)
    it.pop("add_only")
    with pytest.raises(RuntimeError):
        b.place(it, "new1")
    assert not [t for t in ib.working("KO") if t.order.orderRef == "new1"]


def test_a_refusal_for_a_filling_buys_stop_never_touches_the_working_stop():
    old = resting("KO", StopLimitOrder("SELL", 1, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    bid = resting("KO", LimitOrder("BUY", 3, 85.0, tif="GTC", orderRef="bid"), 7)
    bid.orderStatus.filled = 1
    child = resting("KO", StopLimitOrder("SELL", 3, 78.0, 80.0, tif="GTC", orderRef="bid"), 8)
    child.order.parentId = bid.order.orderId
    ib = FakeIB([old, bid, child])
    b = broker(ib, [held("KO", 1)])
    it = topup(qty=1)
    it.pop("add_only")
    with pytest.raises(RuntimeError):
        b.place(it, "new1")
    assert old.orderStatus.status == "Submitted" and old in ib.working("KO")     # the same order, never cancelled
    assert len([t for t in ib.working("KO") if t.order.orderRef == "old1"]) == 1


def test_no_new_stop_when_the_old_one_filled_while_being_cancelled():
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    ib = FakeIB([old], fill_on_cancel={old.order.permId})
    b = broker(ib, [held("KO", 10)])
    it = topup(qty=10)
    it.pop("add_only")
    with pytest.raises(RuntimeError):
        b.place(it, "new1")
    assert not [t for t in ib.working("KO") if t.order.orderRef == "new1"]       # nothing resting on sold shares


def _flaky_after_cancel(mode):
    """A broker whose position read breaks (raises / comes back empty) once the old stop was cancelled."""
    old = resting("KO", StopLimitOrder("SELL", 10, 88.0, 90.0, tif="GTC", orderRef="old1"), 1)
    ib = FakeIB([old])
    b = broker(ib, [held("KO", 10)])
    real_cancel, real_state = ib.cancelOrder, b.account_state
    flag = {"broken": False}

    def cancel(o):
        real_cancel(o)
        flag["broken"] = True

    def state():
        if not flag["broken"]:
            return real_state()
        if mode == "raise":
            raise ConnectionError("lost")
        from ibkr_bridge.models import AccountState
        return AccountState("DU1", 50_000, 20_000, 20_000, positions=[])
    ib.cancelOrder, b.account_state = cancel, state
    b._positions_qty = lambda c: 0
    return ib, b


@pytest.mark.parametrize("mode", ["raise", "empty"])
def test_a_broken_read_after_the_cancel_never_costs_the_holding_its_stop(mode):
    ib, b = _flaky_after_cancel(mode)
    it = topup(qty=10)
    it.pop("add_only")
    b.place(it, "new1")
    assert [t.order.totalQuantity for t in ib.working("KO") if t.order.orderRef == "new1"] == [10]
