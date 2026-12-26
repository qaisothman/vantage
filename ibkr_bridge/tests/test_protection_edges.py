"""Edge cases of the protection code: who counts as the owner, overlapping exits, stops, and the wiring between
the helpers and their callers.
"""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest

from ibkr_bridge import crash, executor, handsoff, overlimit, owner, remote, standing, stopmove
from ibkr_bridge.broker import FakeBroker, IBKRBroker
from ibkr_bridge.config import Config, LiveConfig
from ibkr_bridge.models import AccountState, Position
from ibkr_bridge.service import Bridge
from ibkr_bridge.store import Store

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 6, 11, 0, tzinfo=ET).astimezone(timezone.utc)


def bridge(tmp_path, pos=None):
    cfg = Config(state_dir=str(tmp_path))
    cfg.live = LiveConfig(enabled=True, account="U7654321", sleeve_enabled=True)
    real = FakeBroker(AccountState("U7654321", 50_000, 20_000, 20_000,
                                   pos or [Position("LIN", "STK", 10, 95, 100)]), live=True)
    return Bridge(cfg, Store(tmp_path / "t.db"), lambda ro: real, lambda ro, acct=None: real), real


# ---------------------------------------------------------------- who counts as the owner
def test_the_owners_name_inside_claudes_reason_is_not_their_tap():
    auto = "standing approval (exits) · checked by Claude: ok — this is the exit the owner's plan calls for"
    assert not owner.is_owner(auto)                                    # `"Owner" in by` would accept this string
    for mine in ("Owner", "Owner (kill switch)", "Owner (app Sell now)", 'Owner (in chat: "send it")', "Owner (app)"):
        assert owner.is_owner(mine)
    for not_mine in ("claude (dispatcher)", "system", "swing exit (the owner's tapped plan)",
                     "the owner's tapped plan", "", None):
        assert not owner.is_owner(not_mine)
    assert owner.confirmed_by_owner("confirmed by Owner (kill switch)")
    assert not owner.confirmed_by_owner("confirmed by " + auto)
    assert "Owner" not in owner.clean("the exit the owner's plan calls for")


def test_an_over_limit_order_is_not_sent_by_an_automatic_approval_that_names_the_owner():
    it = dict(type="stock_buy", symbol="KO", meta={"over_limit": ["sleeve full"]})
    auto = "standing approval (claude) · checked by Claude: the owner wanted more KO"
    assert overlimit.blocked_for(it, auto)                             # waits for the owner's tap
    assert overlimit.blocked_for(it, "Owner (app)") is None


# ---------------------------------------------------------------- "asked" is the owner's word only when they asked
def test_hands_off_is_not_waived_by_an_order_claude_made_by_itself(tmp_path):
    handsoff.set_symbol(tmp_path, "KO", True)
    stop = {"account": "live", "type": "stock_stop", "symbol": "KO"}
    assert handsoff.violation(tmp_path, dict(stop, meta={"asked": True})) is None          # the owner's chat ask
    assert handsoff.violation(tmp_path, dict(stop, meta={"asked": True, "auto": True}))     # the dispatcher's own
    assert handsoff.violation(tmp_path, dict(stop, meta={"asked": True, "claude_decided": True}))
    assert handsoff.violation(tmp_path, dict(stop, meta={"asked": True, "auto": True, "rule": "crash"})) is None


def test_a_plan_claude_armed_for_itself_has_no_owner_priority():
    s = lambda **m: dict(type="stock_sell", symbol="LIN", qty=5, limit=99, account="live", meta=m)
    assert executor.priority(s(asked=True)) == executor.P0
    assert executor.priority(s(asked=True, auto=True)) == executor.P2   # not P0: it must not withdraw a waiting crash sell


# ---------------------------------------------------------------- stops only move up, judged against IBKR
def _stop(sym, stop, qty=10, **meta):
    return dict(type="stock_stop", symbol=sym, qty=qty, stop=stop, limit=stop - 1, account="live",
                purpose="sleeve", meta=meta)


def test_a_new_stop_is_compared_with_what_really_rests_at_ibkr(tmp_path):
    b, _ = bridge(tmp_path)
    st = AccountState("U7654321", 50_000, 20_000, 20_000, [Position("LIN", "STK", 10, 95, 100)])
    child = dict(symbol="LIN", sec_type="STK", action="SELL", type="STP LMT", stop=90.0, qty=10, ref="buy1",
                 parent=11)                                                # attached to a FILLED buy: no store stock_stop
    br = NS(open_orders=lambda: [child])
    assert "would LOWER LIN's working stop 90.00 to 85.00" in b._stop_vs_broker(br, _stop("LIN", 85.0), st)[0]
    assert b._stop_vs_broker(br, _stop("LIN", 90.0), st) == []            # the same level (a refit) is fine
    assert b._stop_vs_broker(br, _stop("LIN", 92.0), st) == []            # higher is the point
    assert b._stop_vs_broker(br, _stop("LIN", 85.0, owner_word=True), st) == []
    # the price is the IBKR stream's, never the account state's market_price (that is the average cost when IBKR
    # sends no portfolio row: a stop above cost on a winner would be refused as "would sell at once")
    at_cost = AccountState("U7654321", 50_000, 20_000, 20_000, [Position("LIN", "STK", 10, 95, 95)])
    assert b._stop_vs_broker(br, _stop("LIN", 98.0), at_cost) == []       # trading 105, cost 95: 98 is a fine stop
    import time as _t
    from pathlib import Path
    sdir = Path(b.cfg.state_path) / "stream"
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "quotes.json").write_text(json.dumps(
        dict(ts=_t.time(), quotes={"LIN": dict(last=100.0, src="ibkr")})))
    assert "at or above LIN's price" in b._stop_vs_broker(br, _stop("LIN", 101.0), st)[0]
    (sdir / "quotes.json").write_text(json.dumps(
        dict(ts=_t.time() - 600, quotes={"LIN": dict(last=100.0, src="ibkr")})))
    assert b._stop_vs_broker(br, _stop("LIN", 101.0), st) == []            # a stale stream proves nothing
    waiting = [child, dict(order_id=11, symbol="LIN", sec_type="STK", action="BUY", type="LMT", qty=10)]
    assert b._stop_vs_broker(NS(open_orders=lambda: waiting), _stop("LIN", 85.0), st) == []   # a waiting bid's child

    def boom():
        raise TimeoutError("no answer")
    assert "never replaced blind" in b._stop_vs_broker(NS(open_orders=boom), _stop("LIN", 92.0), st)[0]


def test_a_failed_order_read_is_unknown_not_no_orders(tmp_path):
    def boom():
        raise TimeoutError("no answer")
    assert remote._safe_orders(NS(open_orders=boom)) is None
    assert remote._safe_orders(NS(open_orders=lambda: [])) == []
    from ibkr_bridge import stopaudit
    b = NS(_with_broker=lambda ro, fn, live=True, account=None: fn(NS(open_orders=boom)))
    assert stopaudit._resting(b, "U1") is None                             # the stop check proposes nothing then
    orders = [dict(order_id=5, symbol="KO", action="BUY", type="LMT", qty=5),
              dict(symbol="KO", sec_type="STK", action="SELL", type="STP LMT", stop=90.0, qty=5, parent=5),
              dict(symbol="KO", sec_type="STK", action="SELL", type="STP LMT", stop=80.0, qty=10)]
    ok = NS(_with_broker=lambda ro, fn, live=True, account=None: fn(NS(open_orders=lambda: orders)))
    assert stopaudit._resting(ok, "U1") == {"KO": 80.0}                    # not the waiting bid's 90


def test_the_fixer_does_nothing_when_ibkrs_orders_are_unknown(tmp_path, monkeypatch):
    b, _ = bridge(tmp_path)
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        at=NOW.isoformat(), orders_ok=False, open_orders=[],
        all_positions=[dict(symbol="LIN", sec_type="STK", qty=10, avg_cost=95, market_price=100, account="U7654321")])))
    called = []
    monkeypatch.setattr("ibkr_bridge.positions.build", lambda *a, **k: called.append(1) or {"stocks": []})
    assert executor.cycle(b, None, now=NOW, force=True) == [] and not called


# ---------------------------------------------------------------- one exit, not two
def test_two_identical_sells_cannot_both_work(tmp_path):
    b, _ = bridge(tmp_path)
    it = dict(type="stock_sell", symbol="LIN", qty=10, limit=99.0, account="live", purpose="sleeve",
              meta={"rule": "sell_now"})
    first = b.propose(dict(it), now=NOW)
    b.store.set_status(first["id"], "submitted", "order ids ['1']", now=NOW)        # working, not filled yet
    st = AccountState("U7654321", 50_000, 20_000, 20_000, [Position("LIN", "STK", 10, 95, 100)])
    assert "would sell more than held" in str(b._exit_overlap(dict(it), st, NOW))        # not skipped as "itself"


def test_a_sell_the_one_door_refused_does_not_block_the_next_exit(tmp_path):
    b, _ = bridge(tmp_path)
    crash_sell = dict(type="stock_sell", symbol="LIN", qty=5, limit=99, account="live", purpose="sleeve",
                      meta={"rule": "crash"})
    p = b.propose(dict(crash_sell), now=NOW)
    later = dict(crash_sell, meta={"rule": "earnings_exit"})
    assert executor.arbitrate(b, later, NOW)                                         # one exit per holding
    b.store.log(p["id"], "claude_no", "the trigger was not reached", NOW)
    b.store.db.commit()
    assert executor.arbitrate(b, later, NOW) == []                                   # the refused one no longer blocks


# ---------------------------------------------------------------- moving stops
def _mover(tmp_path, orders, takes=True, positions=None):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(all_positions=positions or [
        dict(symbol="XOM", sec_type="STK", qty=10, avg_cost=100, account="U1")])))
    calls = []

    class B:
        cfg = NS(state_path=str(tmp_path))
        store = NS(get=lambda ref: None)

        def _with_broker(self, ro, fn, live=True, account=None):
            def adjust(ref, price=None, qty=None):
                calls.append((account, ref, price, qty))
                if takes:
                    for o in orders:
                        if o["ref"] == ref and o.get("account", account) == account and price and price > o["stop"]:
                            o["stop"] = price
                return 1

            def cancel(ref, entry_only=False):
                calls.append((account, "CANCEL", ref))
                return 1
            mine = [o for o in orders if o.get("account", account) == account]
            return fn(NS(open_orders=lambda: mine, adjust_stop=adjust, cancel_ref=cancel))
    return B(), calls


def _o(ref, qty, stop, **kw):
    return dict(symbol="XOM", sec_type="STK", action="SELL", type="STP LMT", stop=stop, qty=qty, ref=ref, **kw)


def test_a_raise_ibkr_did_not_take_is_not_reported_as_done(tmp_path, monkeypatch):
    monkeypatch.setattr("ibkr_bridge.room.check_raise", lambda *a, **k: (a[2], ""))
    b, calls = _mover(tmp_path, [_o("order001", 10, 90.0)], takes=False)
    ok, line = stopmove.raise_stop(b, "XOM", 95.0, why="x", by="claude (dispatcher)", last=110.0)
    assert not ok and "did not take the change" in line and calls


def test_a_raise_never_shrinks_a_stop(tmp_path, monkeypatch):
    monkeypatch.setattr("ibkr_bridge.room.check_raise", lambda *a, **k: (a[2], ""))
    b, calls = _mover(tmp_path, [_o("order001", 15, 90.0)])                    # the snapshot (10) lags a fresh add
    ok, _ = stopmove.raise_stop(b, "XOM", 95.0, why="x", by="claude (dispatcher)", last=110.0)
    assert ok and calls == [("U1", "order001", 95.0, None)]                     # price only, no quantity


def test_every_account_gets_the_raise(tmp_path, monkeypatch):
    monkeypatch.setattr("ibkr_bridge.room.check_raise", lambda *a, **k: (a[2], ""))
    pos = [dict(symbol="XOM", sec_type="STK", qty=10, avg_cost=100, account="U1"),
           dict(symbol="XOM", sec_type="STK", qty=5, avg_cost=100, account="U2")]
    orders = [_o("order001", 10, 90.0, account="U1"), _o("order002", 5, 90.0, account="U2")]
    b, calls = _mover(tmp_path, orders, positions=pos)
    ok, line = stopmove.raise_stop(b, "XOM", 95.0, why="x", by="claude (dispatcher)", last=110.0)
    assert ok and {c[0] for c in calls} == {"U1", "U2"} and line.count("90.00 -> 95.00") == 2


def test_a_stop_placed_by_hand_is_never_touched_by_an_empty_reference(tmp_path):
    b, calls = _mover(tmp_path, [_o("", 20, 90.0)])                       # 20-share stop, 10 held, no reference
    ok, line = stopmove.fit_to_held(b, "XOM")
    assert not ok and "placed by hand" in line and calls == []            # adjust_stop("") would match every such order
    b2, calls2 = _mover(tmp_path, [_o(None, 20, 90.0), _o("order001", 10, 85.0)])
    ok2, line2 = stopmove.fit_to_held(b2, "XOM")
    assert not ok2 and calls2 == [] and "nothing was changed" in line2    # the system's own 10-share stop stays


# ---------------------------------------------------------------- a partial sell leaves stops for what stays
class _Trade:
    def __init__(self, oid, perm, qty, aux, parent=0, action="SELL", typ="STP LMT", sym="KO", status="Submitted"):
        self.contract = NS(symbol=sym, secType="STK")
        self.order = NS(orderId=oid, permId=perm, totalQuantity=qty, auxPrice=aux, parentId=parent, action=action,
                        orderType=typ, account="U1", transmit=True)
        self.orderStatus = NS(status=status)


def _resize(trades, keep):
    cancelled, placed = [], []
    ib = NS(reqAllOpenOrders=lambda: trades, cancelOrder=lambda o: cancelled.append(o.orderId),
            placeOrder=lambda c, o: placed.append((o.orderId, o.totalQuantity)), sleep=lambda s: None)
    b = IBKRBroker.__new__(IBKRBroker)
    b.ib, b.account = ib, "U1"
    b._resize_stops("KO", keep)
    return cancelled, dict(placed)


def test_stops_left_after_a_partial_sell_add_up_to_what_stays():
    t = [_Trade(1, 101, 10, 90.0), _Trade(2, 102, 10, 88.0), _Trade(3, 103, 10, 85.0)]   # 30 held under three stops
    cancelled, placed = _resize(t, 15)                                     # sell 15, keep 15
    left = {x.order.orderId: x.order.totalQuantity for x in t if x.order.orderId not in cancelled}
    assert cancelled == [3] and placed == {2: 5} and left[1] + left[2] == 15         # not 3 x 10 = 30 on 15 held
    t2 = [_Trade(1, 101, 60, 90.0), _Trade(2, 102, 40, 88.0)]
    c2, p2 = _resize(t2, 50)
    assert p2 == {1: 50} and c2 == [2]                                     # 60 + 40 -> 50, not 50 + 40
    t3 = [_Trade(9, 109, 5, 0, action="BUY", typ="LMT"), _Trade(1, 101, 5, 80.0, parent=9), _Trade(2, 102, 10, 85.0)]
    c3, p3 = _resize(t3, 4)
    assert p3 == {2: 4} and c3 == []                                       # a waiting bid's child is left alone


# ---------------------------------------------------------------- crash protocol
def test_inverse_funds_are_not_dumped_in_a_fall(tmp_path):
    cfg = Config(state_dir=str(tmp_path)).crash
    held = [dict(symbol="SQQQ", qty=10, book="live"), dict(symbol="TQQQ", qty=10, book="live")]
    q = {"SQQQ": {"last": 22.0, "prevClose": 20.0}, "TQQQ": {"last": 90.0, "prevClose": 100.0}}
    out = crash.plan(held, q, "regular", cfg, tmp_path, set(), "shock", "QQQ -3%")
    assert [i["symbol"] for i in out] == ["TQQQ"]                          # SQQQ gains in a fall: selling it is backwards


def test_the_long_leg_of_a_call_spread_is_not_sold_alone():
    long_ = dict(symbol="MSFT", sec_type="OPT", qty=2, expiry="20270115", strike=600.0, right="C", market_price=5.0)
    short = dict(symbol="MSFT", sec_type="OPT", qty=-2, expiry="20270115", strike=610.0, right="C", market_price=2.5)
    lone = dict(symbol="CAT", sec_type="OPT", qty=1, expiry="20270115", strike=700.0, right="C", market_price=10.0)
    out = crash.call_closes([long_, lone], {}, all_pos=[long_, short, lone])     # run() passes only the long calls
    assert [i["symbol"] for i in out] == ["CAT"]
    assert [i["symbol"] for i in crash.call_closes([long_, lone], {})] == ["MSFT", "CAT"]   # no all_pos: spread unknown


# ---------------------------------------------------------------- a size change after the order went out
def test_a_resize_after_the_order_was_sent_does_not_rewrite_the_record(tmp_path):
    b, _ = bridge(tmp_path)
    p = b.propose(dict(type="stock_sell", symbol="LIN", qty=10, limit=99.0, account="live", purpose="sleeve",
                       meta={"rule": "sell_now"}), now=NOW)
    b.store.set_status(p["id"], "submitted", "order ids ['1']", now=NOW)
    with pytest.raises(ValueError):
        remote.approve_as_seen(b, b.store.get(p["id"]), {"decided_qty": 5}, NOW)
    assert b.store.get(p["id"])["intent"]["qty"] == 10                     # IBKR works 10: the record keeps 10


# ---------------------------------------------------------------- wiring (the calls, not only the helpers)
def test_approve_refuses_an_over_limit_order_whose_automatic_by_names_the_owner(tmp_path):
    b, _ = bridge(tmp_path)
    p = b.propose(dict(type="stock_sell", symbol="LIN", qty=5, limit=99.0, account="live", purpose="sleeve",
                       meta={"rule": "swing_exit", "over_limit": ["sleeve full"]}), now=NOW)
    auto = "standing approval (exits) · checked by Claude: the exit the owner's plan calls for"
    with pytest.raises(ValueError):
        b.approve(p["id"], lambda *_: True, now=NOW, by=auto)
    assert b.store.get(p["id"])["status"] == "proposed"                    # it waits for THE OWNER'S tap


def test_approve_refuses_a_stop_under_the_one_resting_at_the_broker(tmp_path):
    b, real = bridge(tmp_path)
    buy = b.propose(dict(type="stock_stop", symbol="LIN", qty=10, stop=90.0, limit=89.0, account="live",
                         purpose="sleeve", meta={"strategy": "protect"}), now=NOW)
    b.approve(buy["id"], lambda *_: True, now=NOW, by="Owner (app)")
    assert any(o["stop"] == 90.0 for o in real.open_orders())              # the fake broker shows standalone stops
    b.store.set_status(buy["id"], "cancelled", "the store lost track of it", now=NOW)   # the store forgets; IBKR doesn't
    low = b.propose(dict(type="stock_stop", symbol="LIN", qty=10, stop=85.0, limit=84.0, account="live",
                         purpose="sleeve", meta={"strategy": "protect", "rule": "executor_restore"}), now=NOW)
    with pytest.raises(ValueError, match="would LOWER"):
        b.approve(low["id"], lambda *_: True, now=NOW, by="Owner (app)")    # a tap alone does not lower it
    assert b.store.get(low["id"])["status"] == "rejected"


def test_a_lower_stop_the_owner_asked_for_goes_out_with_their_tap_only(tmp_path):
    b, real = bridge(tmp_path)
    b.cfg.standing.exits = True
    stop = dict(type="stock_stop", symbol="LIN", qty=10, stop=90.0, limit=89.0, account="live", purpose="sleeve")
    first = b.propose(dict(stop, meta={"strategy": "protect"}), now=NOW)
    b.approve(first["id"], lambda *_: True, now=NOW, by="Owner (app)")
    asked = {"strategy": "ask", "asked": True, "owner_word": True, "needs_tap": True}      # agent.t_set_stop in the chat
    low = b.propose(dict(stop, stop=85.0, limit=84.0, meta=asked), now=NOW)
    assert low["status"] == "proposed" and standing.rule_for(b.cfg, b.store, low) is None
    b.approve(low["id"], lambda *_: True, now=NOW, by="Owner (app)")
    assert any(o["stop"] == 85.0 for o in real.open_orders())


def test_place_orders_tags_orders_claude_made_on_its_own(tmp_path):
    from ibkr_bridge.handsoff import _owner_entry
    from ibkr_bridge.mind import _owner_word, _owner
    by_owner = {"asked": True, "strategy": "ask"}
    own = {"asked": True, "strategy": "ask", "auto": True}
    assert _owner_entry({"meta": by_owner}) and not _owner_entry({"meta": own})
    assert _owner_word(by_owner) and not _owner_word(own)
    assert _owner({"meta": by_owner}) == "yours" and _owner({"meta": own}) != "yours"
    src = open(__import__("ibkr_bridge.ai", fromlist=["x"]).__file__).read()
    assert 'if o.get("auto") or meta.get("claude_decided"):' in src       # the writer (place_orders) sets it


def test_only_the_account_whose_orders_are_unknown_is_skipped(tmp_path):
    from ibkr_bridge import positions
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        at=NOW.isoformat(), orders_ok=False, orders_failed=["U2"], open_orders=[],
        all_positions=[dict(symbol="KO", sec_type="STK", qty=10, avg_cost=90, market_price=100, account="U1"),
                       dict(symbol="PG", sec_type="STK", qty=10, avg_cost=90, market_price=100, account="U2")])))
    rows = {r["symbol"]: r for r in positions.build(tmp_path, None, NOW)["stocks"]}
    assert any(x["severity"] == "danger" and "NO stop" in x["what"] for x in rows["KO"]["problems"])   # really no stop
    assert all(x["severity"] != "danger" for x in rows["PG"]["problems"])                            # unknown, not "none"


# ---------------------------------------------------------------- a stop change counts as done only when IBKR shows it
def test_a_fit_that_did_not_happen_is_not_reported_as_fixed(tmp_path):
    b, calls = _mover(tmp_path, [_o("order001", 20, 90.0)])       # the fake never changes a size: the resize doesn't stick
    b.store = NS(get=lambda ref: None, list=lambda statuses=(), limit=0: [])   # and no way to propose a replacement
    ok, line = stopmove.fit_to_held(b, "XOM")
    assert not ok and "cancel that stop by hand" in line      # not "fixed" while 20 sh still rest


def test_a_stop_that_could_not_be_cancelled_is_not_reported_as_cancelled(tmp_path):
    b, _ = _mover(tmp_path, [_o("keep", 10, 90.0), _o("extra", 10, 85.0)])
    real = b._with_broker

    def no_cancel(ro, fn, live=True, account=None):
        return real(ro, lambda br: fn(NS(open_orders=br.open_orders, adjust_stop=br.adjust_stop,
                                         cancel_ref=lambda ref, entry_only=False: 0)), live, account)
    b._with_broker = no_cancel
    ok, line = stopmove.fit_to_held(b, "XOM")
    assert not ok and "could not be cancelled" in line


def test_an_alert_claude_edits_on_its_own_is_no_longer_the_owners(tmp_path):
    from ibkr_bridge import agent
    def ctx(job):
        c = agent.Ctx(NS(state_path=str(tmp_path)))
        c.job = job
        return c
    def put():
        (tmp_path / "alerts.json").write_text(json.dumps([dict(
            id="a1", symbol="JNJ", below=101.0, status="active", by_owner=True,
            then=dict(action="buy", limits=[100, 98], stop=90.0))]))
    put()
    agent.t_edit_alert(ctx("agentic"), dict(id="a1", below=120.0))          # the LEVEL alone: the plan would fire at once
    assert json.loads((tmp_path / "alerts.json").read_text())[0]["by_owner"] is False
    put()
    agent.t_edit_alert(ctx("ask"), dict(id="a1", below=99.0))              # in the owner's chat it stays theirs
    assert json.loads((tmp_path / "alerts.json").read_text())[0]["by_owner"] is True


def test_a_name_the_protocol_sold_stays_sold_across_midnight_and_the_close():
    now = datetime(2026, 11, 6, 4, 10, tzinfo=timezone.utc)                 # 23:10 New York
    st = crash._roll({}, "2026-11-06", now)
    crash._sold_add(st, "CAT", now)
    st["decided"] = {"crash:night": True}
    later = now + timedelta(hours=1)                                         # past midnight New York: a new key
    nxt = crash._roll(dict(st), "2026-11-07", later)
    assert "CAT" in nxt["sold"] and not nxt.get("decided") and nxt["armed"] is False
    gone = crash._roll(dict(st), "2026-11-07", now + timedelta(hours=crash.SOLD_HOURS + 1))
    assert gone["sold"] == []
    same = crash._roll(dict(st, armed=True), "2026-11-06", now)              # the same key keeps its decisions
    assert same["sold"] == ["CAT"] and same["armed"] is True and same["decided"]


def _crash_sell(sym, status, at):
    return dict(id=sym + status, status=status, created_at=at,
                intent=dict(type="stock_sell", account="live", symbol=sym, qty=1, meta={"rule": "crash"}))


def test_a_night_sell_that_never_filled_does_not_count_as_sold():
    now = datetime(2026, 11, 6, 14, 35, tzinfo=timezone.utc)
    at = (now - timedelta(hours=9)).isoformat(timespec="seconds")
    st = crash._roll({}, "2026-11-06", now)
    for s in ("CAT", "KO", "DUK"):
        crash._sold_add(st, s, now - timedelta(hours=9))
    rows = [_crash_sell("CAT", "expired", at),                                # expired overnight: the day pass may redo it
            _crash_sell("KO", "filled", at),                                 # really sold
            _crash_sell("DUK", "expired", at), _crash_sell("DUK", "submitted", at)]   # a second one is still working
    crash._unsold(NS(list=lambda statuses=(), limit=0: rows), st, now)
    assert st["sold"] == ["DUK", "KO"]


def test_orders_unreadable_for_long_is_a_problem_someone_sees(tmp_path):
    from ibkr_bridge import jobhealth
    snap = tmp_path / "ibkr_live_snapshot.json"
    def put(**kw):
        snap.write_text(json.dumps(dict(at=NOW.isoformat(), **kw)))
    put(orders_ok=True, orders_at=NOW.isoformat())
    assert jobhealth.orders_blind(tmp_path, NOW) is None
    put(orders_ok=False, orders_failed=["U2"], orders_at=(NOW - timedelta(minutes=6)).isoformat())
    assert jobhealth.orders_blind(tmp_path, NOW) is None                    # a blip: the fixer waits, nobody is rung
    put(orders_ok=False, orders_failed=["U2"], orders_at=(NOW - timedelta(minutes=50)).isoformat())
    msg = jobhealth.orders_blind(tmp_path, NOW)
    assert msg and "U2" in msg and "for 50 min" in msg and "not being checked" in msg
    put(orders_ok=False, orders_failed=["U2"], orders_at=None)              # never read at all
    assert jobhealth.orders_blind(tmp_path, NOW + timedelta(hours=1))


# ---------------------------------------------------------------- replacing a stop IBKR won't resize
class _RefitBridge:
    """A bridge whose replacement stop is really placed (status submitted) or left waiting."""
    def __init__(self, tmp_path, orders, held, placed=True):
        (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(all_positions=[
            dict(symbol="XOM", sec_type="STK", qty=held, avg_cost=100, account="U1")])))
        self.cfg = NS(state_path=str(tmp_path))
        self.orders, self.proposed, self.placed = orders, [], placed
        self.store = NS(get=lambda ref: ({"status": "submitted" if placed else "proposed"} if ref == "new" else None),
                        list=lambda statuses=(), limit=0: [], log=lambda *a, **k: None, db=NS(commit=lambda: None))

    def _with_broker(self, ro, fn, live=True, account=None):          # IBKR keeps every size, whatever is sent
        return fn(NS(open_orders=lambda: self.orders, adjust_stop=lambda ref, price=None, qty=None: 1,
                     cancel_ref=lambda ref, entry_only=False: 1))

    def propose(self, it, now=None):
        self.proposed.append(it)
        return {"id": "new", "status": "proposed", "intent": it}

    def autopilot(self):
        return None


def test_a_replacement_stop_covers_the_whole_holding_not_one_buy(tmp_path):
    # two buys: A filled 10 (stop 10 @ 90), B filled 5 of 10 and expired (its stop stays at 10): 15 held, 20 covered
    orders = [_o("A", 10, 90.0, order_id=1), _o("B", 10, 90.0, order_id=2)]
    b = _RefitBridge(tmp_path, orders, held=15)
    ok, line = stopmove.fit_to_held(b, "XOM")
    it, = b.proposed
    assert it["qty"] == 15 and it["stop"] == 90.0          # placing a stop cancels every stop of the symbol: a
    assert ok and "standalone stop for 15" in line          # replacement for B's 5 shares alone would leave 10 with no stop


def test_no_replacement_when_the_holdings_stops_sit_at_different_prices(tmp_path):
    orders = [_o("A", 10, 92.0, order_id=1), _o("B", 10, 90.0, order_id=2)]
    b = _RefitBridge(tmp_path, orders, held=15)
    ok, line = stopmove.fit_to_held(b, "XOM")
    assert not ok and b.proposed == [] and "Nothing was changed" in line     # one price would lower A or raise B


def test_a_replacement_that_only_waits_is_not_fixed(tmp_path):
    b = _RefitBridge(tmp_path, [_o("B", 10, 90.0, order_id=2)], held=5, placed=False)
    ok, line = stopmove.fit_to_held(b, "XOM")
    assert not ok and b.proposed[0]["qty"] == 5 and "NOT placed yet" in line


def test_a_partly_filled_crash_sell_is_sold_and_a_dead_one_is_decided_again():
    now = datetime(2026, 11, 6, 14, 35, tzinfo=timezone.utc)
    at = (now - timedelta(hours=9)).isoformat(timespec="seconds")
    st = crash._roll({}, "2026-11-06", now)
    for s in ("CAT", "KO", "PG"):
        crash._sold_add(st, s, now - timedelta(hours=9))
    for s in ("DUK", "NEM", "HON"):
        crash._sold_add(st, s, now - timedelta(hours=9))
    rows = [_crash_sell("CAT", "cancelled", at),        # 10 of 20 filled on the overnight venue, then it died
            _crash_sell("KO", "expired", at),          # nothing filled
            _crash_sell("PG", "rejected", at),         # the one door said no: not sold, but not "died at the broker"
            _crash_sell("DUK", "error", at),            # IBKR refused the order: the level is decided once more
            _crash_sell("NEM", "cancelled", at),        # cancelled with no fill (session end, or by the owner in IBKR)
            dict(_crash_sell("HON", "cancelled", at), message="cancelled by Owner in chat: keep it")]
    store = NS(list=lambda statuses=(), limit=0: rows,
               events_for=lambda pid, kind: [dict(qty=10)] if (pid, kind) == ("CATcancelled", "partial_fill") else [])
    back = crash._unsold(store, st, now)
    assert st["sold"] == ["CAT", "HON"]                # partly sold / cancelled by the owner: both stay handled
    assert back == {"DUK"}                              # a plain cancel never reopens the level (it may be the owner's)


def test_sold_names_expire_inside_one_key_too():
    now = datetime(2026, 11, 6, 20, 0, tzinfo=timezone.utc)
    st = crash._roll({}, "2026-11-06", now - timedelta(hours=crash.SOLD_HOURS + 2))
    crash._sold_add(st, "CAT", now - timedelta(hours=crash.SOLD_HOURS + 2))
    assert crash._roll(st, "2026-11-06", now)["sold"] == []         # not re-added from the plain list with a new time


def test_claudes_own_order_does_not_get_what_owner_asks_get(tmp_path):
    from ibkr_bridge import regime, risk, sysctl
    by_owner = {"strategy": "ask", "asked": True}
    own = {"strategy": "ask", "asked": True, "auto": True}
    assert owner.owner_ask(by_owner) and not owner.owner_ask(own)
    buy = lambda m, sym="CAT": dict(type="stock_buy", account="live", purpose="sleeve", symbol=sym, qty=1, limit=100.0,
                                    stop=90.0, meta=m)
    # the owner's switch binds Claude's own order, not the owner's ask
    sysctl.set_switch(tmp_path, "ask", False, by="Owner (app)", why="test")
    assert sysctl.violation(tmp_path, buy(by_owner)) is None and sysctl.violation(tmp_path, buy(own))
    # a crash day holds Claude's own armed plan, not the owner's call
    (tmp_path / "pulse").mkdir()
    (tmp_path / "pulse" / "regime.json").write_text(json.dumps(dict(state="CRASH", at=NOW.isoformat())))
    assert regime.load(tmp_path).get("state") == "CRASH"
    assert regime.violation(tmp_path, buy(by_owner)) is None and regime.violation(tmp_path, buy(own))
