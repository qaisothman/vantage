"""Leftover stops on a stock no longer held, and covers Claude can't withdraw. When sells take a holding to 0,
a bracket stop left from an earlier buy can fire and open a short. The order that covers that short must not
be withdrawn as 'stale'.
"""
import json
from datetime import datetime, timedelta, timezone

from ibkr_bridge import executor, remote
from ibkr_bridge.agent import Ctx, t_withdraw_order
from types import SimpleNamespace as NS

from ibkr_bridge.broker import FakeBroker, IBKRBroker
from ibkr_bridge.config import Config, LiveConfig
from ibkr_bridge.models import AccountState, Position
from ibkr_bridge.service import Bridge
from ibkr_bridge.stopmove import orphan_stops
from ibkr_bridge.store import Store

ACCT = "U7654321"


def bridge(tmp_path, pos=None):
    cfg = Config(state_dir=str(tmp_path))
    cfg.live = LiveConfig(enabled=True, account=ACCT, sleeve_enabled=True)
    real = FakeBroker(AccountState(ACCT, 50_000, 20_000, 20_000, list(pos or [])), live=True)
    return Bridge(cfg, Store(tmp_path / "t.db"), lambda ro: real, lambda ro, acct=None: real), real


def _leftover_snap(held=0.0, parent_working=False, ref="order001"):
    pos = [dict(symbol="CAT", sec_type="STK", qty=held, account=ACCT)] if held else []
    orders = [dict(order_id=102, perm_id=202, symbol="CAT", sec_type="STK", action="SELL", type="STP LMT",
                   qty=10, stop=90.0, ref=ref, parent=101, account=ACCT)]
    if parent_working:
        orders.append(dict(order_id=101, symbol="CAT", sec_type="STK", action="BUY", type="LMT", qty=10,
                           limit=100.0, ref=ref, account=ACCT))
    return dict(all_positions=pos, open_orders=orders)


def test_orphan_found_only_when_nothing_is_held_and_its_buy_filled():
    rows = orphan_stops(_leftover_snap())
    assert [(r["symbol"], r["qty"], r["perm_id"], r["byHand"]) for r in rows] == [("CAT", 10.0, 202, False)]
    assert orphan_stops(_leftover_snap(held=10)) == []                       # held: fit_to_held's job, not this one
    assert orphan_stops(_leftover_snap(parent_working=True)) == []          # protects shares not bought yet
    assert orphan_stops(_leftover_snap(ref=""))[0]["byHand"] is True
    short = _leftover_snap()
    short["all_positions"] = [dict(symbol="CAT", sec_type="STK", qty=-10, account=ACCT)]
    assert len(orphan_stops(short)) == 1                                 # a SELL stop on a short only grows it


def test_order_audit_flags_a_stop_on_zero_shares():
    o = _leftover_snap()["open_orders"]
    probs = remote.order_problems([], o)
    assert [p["key"] for p in probs] == ["nostock::CAT"] and "none are held" in probs[0]["what"]
    assert "fixer" in probs[0]["what"]
    hand = _leftover_snap(ref="")["open_orders"]
    assert "by hand" in remote.order_problems([], hand)[0]["what"]
    assert not [p for p in remote.order_problems([], _leftover_snap(parent_working=True)["open_orders"])
                if p["key"].startswith("nostock:")]


def _write_snap(tmp_path, snap, at):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({**snap, "at": at.isoformat()}))


def _age_seen(tmp_path, by=200):
    st = json.loads((tmp_path / "executor.json").read_text())
    st["seen"] = {k: v - by for k, v in st["seen"].items()}
    (tmp_path / "executor.json").write_text(json.dumps(st))


def test_executor_cancels_the_leftover_stop_after_two_snapshots(tmp_path):
    b, real = bridge(tmp_path)                                           # 0 CAT held at IBKR
    buy = dict(type="stock_buy", symbol="CAT", qty=10, limit=100.0, stop=90.0, account="live", purpose="sleeve")
    real.place(buy, "order001")
    real.fill("order001", 100.0)                                        # its stop child stays working
    stop_id = real.orders["order001"][1]["order_id"]
    snap = _leftover_snap()
    snap["open_orders"][0]["order_id"] = stop_id
    snap["open_orders"][0]["perm_id"] = None
    now = datetime.now(timezone.utc)
    _write_snap(tmp_path, snap, now)
    quiet = lambda *a: None
    assert executor.cycle(b, None, now, log=quiet, force=True) == []      # first look: only noted
    _age_seen(tmp_path)
    assert executor.cycle(b, None, now, log=quiet, force=True) == []      # same snapshot again: still waits
    assert real.orders["order001"][1]["status"] == "Submitted"
    _write_snap(tmp_path, snap, now + timedelta(minutes=5))              # a second, newer snapshot agrees
    lines = executor.cycle(b, None, now + timedelta(minutes=5), log=quiet, force=True)
    assert lines and "leftover stop" in lines[0]
    assert real.orders["order001"][1]["status"] == "Cancelled"


def test_executor_leaves_a_stop_alone_when_ibkr_shows_shares_again(tmp_path):
    b, real = bridge(tmp_path, [Position("CAT", "STK", 10, 100.0, 95.0)])   # fresh IBKR read: 10 held
    real.place(dict(type="stock_buy", symbol="CAT", qty=10, limit=100.0, stop=90.0, account="live",
                    purpose="sleeve"), "order001")
    real.fill("order001", 100.0)
    snap = _leftover_snap()                                                   # the snapshot (stale) says 0 held
    snap["open_orders"][0]["order_id"] = real.orders["order001"][1]["order_id"]
    snap["open_orders"][0]["perm_id"] = None
    now = datetime.now(timezone.utc)
    _write_snap(tmp_path, snap, now)
    executor.cycle(b, None, now, log=lambda *a: None, force=True)
    _age_seen(tmp_path)
    _write_snap(tmp_path, snap, now + timedelta(minutes=5))
    executor.cycle(b, None, now + timedelta(minutes=5), log=lambda *a: None, force=True)
    assert real.orders["order001"][1]["status"] == "Submitted"


def _cover(b, limit):
    return b.store.add(dict(type="stock_cover", symbol="CAT", qty=10, limit=limit, account="live",
                            purpose="sleeve", ibkr_account=ACCT, meta={"strategy": "protect", "cover": True}), [])


def test_claude_cannot_withdraw_a_cover(tmp_path):
    b, _ = bridge(tmp_path)
    p = _cover(b, 91.0)
    out = t_withdraw_order(Ctx(b.cfg, bridge=b), {"id": p["id"], "why": "stale"})
    assert "error" in out and b.store.get(p["id"])["status"] == "proposed"


def _age(b, pid, minutes=30):
    t = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    b.store.db.execute("UPDATE proposals SET created_at=? WHERE id=?", (t, pid))
    b.store.db.commit()


def test_stale_waiting_cover_is_repriced_not_left(tmp_path, monkeypatch):
    b, _ = bridge(tmp_path, [Position("CAT", "STK", -10, 90.0, 95.0)])
    monkeypatch.setattr("ibkr_bridge.ai.quotes", lambda syms: {"CAT": {"ask": 95.0, "last": 94.5}})
    old = _cover(b, 91.0)
    assert remote.prepare_cover(b, ACCT, "CAT", -10, log=lambda *a: None, only_refresh=True)
    assert b.store.get(old["id"])["status"] == "proposed"                # young: not chased yet
    _age(b, old["id"])
    assert remote.prepare_cover(b, ACCT, "CAT", -10, log=lambda *a: None, only_refresh=True)   # the real propose
    assert b.store.get(old["id"])["status"] == "rejected" and "re-priced" in b.store.get(old["id"])["message"]
    new = [p for p in b.store.list(statuses=("proposed",)) if p["intent"]["type"] == "stock_cover"]
    assert len(new) == 1 and new[0]["intent"]["limit"] >= 95.0


def test_old_cover_stays_when_the_new_one_fails(tmp_path, monkeypatch):
    b, _ = bridge(tmp_path, [Position("CAT", "STK", -10, 90.0, 95.0)])
    monkeypatch.setattr("ibkr_bridge.ai.quotes", lambda syms: {"CAT": {"ask": 95.0}})
    old = _cover(b, 91.0)
    _age(b, old["id"])

    def boom(it, **k):
        raise RuntimeError("gateway not answering")
    monkeypatch.setattr(b, "propose", boom)
    assert remote.prepare_cover(b, ACCT, "CAT", -10, log=lambda *a: None, only_refresh=True)
    assert b.store.get(old["id"])["status"] == "proposed"
    monkeypatch.setattr(b, "propose", lambda it, **k: {"id": "x", "status": "rejected"})
    remote.prepare_cover(b, ACCT, "CAT", -10, log=lambda *a: None, only_refresh=True)
    assert b.store.get(old["id"])["status"] == "proposed"


def test_no_second_cover_while_one_is_going_out(tmp_path, monkeypatch):
    b, _ = bridge(tmp_path, [Position("CAT", "STK", -10, 90.0, 95.0)])
    monkeypatch.setattr("ibkr_bridge.ai.quotes", lambda syms: {"CAT": {"ask": 95.0}})
    made = []
    monkeypatch.setattr(b, "propose", lambda it, **k: made.append(it) or {"id": "n", "status": "proposed"})
    sent = _cover(b, 90.0)
    b.store.set_status(sent["id"], "submitted", "at IBKR")
    stale = _cover(b, 91.0)
    _age(b, stale["id"])
    _age(b, sent["id"], 40)
    assert remote.prepare_cover(b, ACCT, "CAT", -10, log=lambda *a: None, only_refresh=True)
    assert made == [] and b.store.get(stale["id"])["status"] == "proposed"


def test_fresh_cover_is_left_and_a_skipped_one_is_not_remade(tmp_path, monkeypatch):
    b, _ = bridge(tmp_path, [Position("CAT", "STK", -10, 90.0, 95.0)])
    monkeypatch.setattr("ibkr_bridge.ai.quotes", lambda syms: {"CAT": {"ask": 95.0}})
    made = []
    monkeypatch.setattr(b, "propose", lambda it, **k: made.append(it) or {"id": "new", "status": "proposed"})
    fresh = _cover(b, 96.0)
    assert remote.prepare_cover(b, ACCT, "CAT", -10, log=lambda *a: None, only_refresh=True)
    assert b.store.get(fresh["id"])["status"] == "proposed" and made == []
    b.store.set_status(fresh["id"], "rejected", "rejected by Owner")         # the owner's skip
    assert remote.prepare_cover(b, ACCT, "CAT", -10, log=lambda *a: None, only_refresh=True) is False
    assert made == []


def test_shares_in_one_account_do_not_hide_an_orphan_in_another():
    snap = _leftover_snap()
    snap["all_positions"] = [dict(symbol="CAT", sec_type="STK", qty=10, account="U2")]
    assert [r["account"] for r in orphan_stops(snap)] == [ACCT]


# ------------------------------------------------- the real broker call, with a stand-in ib
class _Tr:
    def __init__(self, oid, perm, qty, sym="CAT", action="SELL", typ="STP LMT", ref="order001", parent=0,
                 account=ACCT, client=1, status="Submitted"):
        self.contract = NS(symbol=sym, secType="STK")
        self.order = NS(orderId=oid, permId=perm, totalQuantity=qty, action=action, orderType=typ, orderRef=ref,
                        parentId=parent, account=account, clientId=client)
        self.orderStatus = NS(status=status)


def _ib(trades, positions=(), client=1, survive=False, positions_fail=False):
    cancelled = []

    def req_pos():
        if positions_fail:
            raise TimeoutError("no answer")
        return [NS(account=a, contract=NS(symbol=s, secType="STK"), position=q) for a, s, q in positions]

    def open_orders():
        return [t for t in trades if survive or t.order.orderId not in cancelled]
    ib = NS(reqPositions=req_pos, reqAllOpenOrders=open_orders, cancelOrder=lambda o: cancelled.append(o.orderId),
            sleep=lambda s: None, client=NS(clientId=client))
    return NS(ib=ib, account=ACCT), cancelled


def test_ibkr_cancel_orphan_stop_cancels_only_a_sure_leftover():
    br, c = _ib([_Tr(102, 202, 10)])
    assert IBKRBroker.cancel_orphan_stop(br, "CAT", perm_id=202) == (1, "done") and c == [102]
    for kw, trades in [
        (dict(positions=[(ACCT, "CAT", 10)]), [_Tr(102, 202, 10)]),             # IBKR shows shares: leave it
        (dict(positions_fail=True), [_Tr(102, 202, 10)]),                         # can't read: unknown is not 0
        ({}, [_Tr(102, 202, 10, ref="")]),                                        # placed by hand
        ({}, [_Tr(102, 202, 10, account="U2")]),                                # another account's stop
        ({}, [_Tr(102, 202, 10, client=2)]),                                    # another client placed it
        ({}, [_Tr(101, 201, 10, action="BUY", typ="LMT"), _Tr(102, 202, 10, parent=101)]),   # its buy still works
        ({}, [_Tr(102, 202, 10, typ="LMT")]),                                     # a limit sell, not a stop
    ]:
        br, c = _ib(trades, **kw)
        assert IBKRBroker.cancel_orphan_stop(br, "CAT", perm_id=202)[0] == 0 and c == [], kw
    br, c = _ib([_Tr(102, 202, 10)], positions=[("U2", "CAT", 5)])            # held elsewhere: still a leftover here
    assert IBKRBroker.cancel_orphan_stop(br, "CAT", perm_id=202) == (1, "done")
    br, c = _ib([_Tr(102, 202, 10)], survive=True)                                # cancel didn't take: not "done"
    assert IBKRBroker.cancel_orphan_stop(br, "CAT", perm_id=202) == (0, "still_alive")
    br, c = _ib([_Tr(102, 202, 10), _Tr(102, 202, 10)])                           # IBKR lists it twice
    assert IBKRBroker.cancel_orphan_stop(br, "CAT", perm_id=202) == (1, "done")
    br, c = _ib([_Tr(102, 202, 10, client=2)])
    assert IBKRBroker.cancel_orphan_stop(br, "CAT", perm_id=202) == (0, "other_client")
    pend = _Tr(102, 202, 10)
    br, c = _ib([pend], survive=True)
    br.ib.cancelOrder = lambda o: setattr(pend.orderStatus, "status", "PendingCancel")
    assert IBKRBroker.cancel_orphan_stop(br, "CAT", perm_id=202) == (1, "done")     # IBKR is cancelling it


def test_executor_waits_the_confirm_time_and_hands_off_stops_placed_by_hand(tmp_path):
    b, real = bridge(tmp_path)
    real.place(dict(type="stock_buy", symbol="CAT", qty=10, limit=100.0, stop=90.0, account="live",
                    purpose="sleeve"), "order001")
    real.fill("order001", 100.0)
    snap = _leftover_snap()
    snap["open_orders"][0].update(order_id=real.orders["order001"][1]["order_id"], perm_id=None)
    now = datetime.now(timezone.utc)
    _write_snap(tmp_path, snap, now)
    quiet = lambda *a: None
    executor.cycle(b, None, now, log=quiet, force=True)
    _write_snap(tmp_path, snap, now + timedelta(minutes=5))                # a new snapshot, but only 10 s later
    _age_seen(tmp_path, by=10)
    executor.cycle(b, None, now, log=quiet, force=True)
    assert real.orders["order001"][1]["status"] == "Submitted"
    # placed by hand: never cancelled, handed to Claude / a push instead
    (tmp_path / "h").mkdir(exist_ok=True)
    b2, real2 = bridge(tmp_path / "h")
    real2.manual_orders = [dict(order_id=103, symbol="CAT", sec_type="STK", action="SELL", type="STP", qty=10,
                                stop=90.0, ref="", status="Submitted")]
    hand = _leftover_snap(ref="")
    hand["open_orders"][0].update(order_id=103, perm_id=None)
    _write_snap(tmp_path / "h", hand, now)
    alerts = []
    rem = NS(alert=lambda *a, **k: alerts.append(a[0]))
    executor.cycle(b2, rem, now, log=quiet, force=True)
    _age_seen(tmp_path / "h")
    _write_snap(tmp_path / "h", hand, now + timedelta(minutes=5))
    executor.cycle(b2, rem, now + timedelta(minutes=5), log=quiet, force=True)
    assert real2.manual_orders[0]["status"] == "Submitted"
    assert any("Cancel the leftover" in a for a in alerts)


def test_cancel_orphan_never_sends_a_stop_placed_by_hand(tmp_path):
    b, _ = bridge(tmp_path)

    def never(*a, **k):
        raise AssertionError("the broker must not be called for a stop placed by hand")
    b._with_broker = never
    from ibkr_bridge.stopmove import cancel_orphan
    ok, line, hand = cancel_orphan(b, dict(symbol="CAT", qty=10, stop=90.0, ref=None, byHand=True, account=ACCT))
    assert not ok and hand and "by hand" in line


def test_a_leftover_the_system_may_not_cancel_is_handed_over(tmp_path):
    b, real = bridge(tmp_path)
    real.cancel_orphan_stop = lambda sym, perm_id=None, order_id=None: (0, "other_client")
    snap = _leftover_snap()
    now = datetime.now(timezone.utc)
    _write_snap(tmp_path, snap, now)
    alerts = []
    rem = NS(alert=lambda *a, **k: alerts.append((a[0], a[1], k.get("route", True))))
    executor.cycle(b, rem, now, log=lambda *a: None, force=True)
    _age_seen(tmp_path)
    _write_snap(tmp_path, snap, now + timedelta(minutes=5))
    executor.cycle(b, rem, now + timedelta(minutes=5), log=lambda *a: None, force=True)
    assert any("Cancel the leftover" in t and "cancel it in IBKR" in body and route is False
               for t, body, route in alerts)                                        # rings the owner, not only Claude
    real.cancel_orphan_stop = lambda sym, perm_id=None, order_id=None: (0, "held")       # not a leftover: quiet
    from ibkr_bridge.stopmove import cancel_orphan
    ok, line, hand = cancel_orphan(b, orphan_stops(_leftover_snap())[0])
    assert not ok and not hand


def test_a_second_cover_is_refused_while_one_is_going_out(tmp_path):
    b, _ = bridge(tmp_path, [Position("CAT", "STK", -10, 90.0, 95.0)])
    first = _cover(b, 91.0)
    b.store.set_status(first["id"], "approved", "tapped")
    p = b.propose(dict(type="stock_cover", symbol="CAT", qty=10, limit=96.0, account="live", purpose="sleeve",
                       ibkr_account=ACCT, tif="DAY", meta={"strategy": "protect", "cover": True}))
    assert p["status"] == "rejected" and "end up long" in (p.get("message") or "")


def test_one_cover_still_goes_through_the_owners_tap(tmp_path):
    b, _ = bridge(tmp_path, [Position("CAT", "STK", -10, 90.0, 95.0)])
    p = b.propose(dict(type="stock_cover", symbol="CAT", qty=10, limit=96.0, account="live", purpose="sleeve",
                       ibkr_account=ACCT, tif="DAY", meta={"strategy": "protect", "cover": True}))
    assert p["status"] == "proposed"
    r = b.approve(p["id"], confirm=lambda lines, st: True, by="Owner (app)")
    assert r["status"] == "submitted"                      # the overlap check doesn't count the cover itself
