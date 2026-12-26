"""Stop chaser (stopchase.py). A stray pre-market bid must not make it ask IBKR for a limit far under the stop:
IBKR can cancel the stop for that and leave the shares without one.
"""
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest
from ib_async import LimitOrder, StopLimitOrder

from ibkr_bridge import ai, autojudge, executor, stopchase
from ibkr_bridge.broker import FakeBroker
from ibkr_bridge.config import Config, LiveConfig, StandingConfig
from ibkr_bridge.models import AccountState, Position
from ibkr_bridge.service import Bridge
from ibkr_bridge.store import Store
from ibkr_bridge.tests.test_stopswap import FakeIB, broker, held, resting

ET = ZoneInfo("America/New_York")
RTH = datetime(2026, 11, 4, 11, 0, tzinfo=ET)
PRE = datetime(2026, 11, 4, 4, 30, tzinfo=ET)
NIGHT = datetime(2026, 11, 4, 20, 3, tzinfo=ET)
# The example stop: trigger 90.00, limit floor 88.00.
GAP = dict(last=85.0, bid=84.5, ask=85.5)                    # the whole book under the stop and its floor
REST = dict(last=89.0, bid=88.5, ask=89.5)                   # under the trigger, over the floor
OVER = dict(last=100.0, bid=99.5, ask=100.5)                 # over the stop
WIDE = dict(last=80.0, bid=75.0, ask=82.0)                   # under the floor, with a spread too wide to trust
SALE = 84.08                                                 # the first limit of the sale: 0.5% under GAP's bid


def order(qty=1.0, stop=90.0, limit=88.0, perm=77, ref="abc", client=27, **kw):
    return dict(symbol="CAT", account="U1", sec_type="STK", action="SELL", type="STP LMT", qty=qty, stop=stop,
                limit=limit, perm_id=perm, ref=ref, client_id=client, **kw)


def snap(*orders, qty=1.0):
    return {"all_positions": [dict(symbol="CAT", sec_type="STK", qty=qty, account="U1")],
            "open_orders": list(orders) or [order()]}


class _Store(dict):
    def __init__(self):
        super().__init__()
        self.logs = []

    def set_intent(self, pid, it):
        self[pid]["intent"] = it

    def set_status(self, pid, status, message="", now=None):
        self[pid].update(status=status, message=message)

    def log(self, *a):
        self.logs.append(a)


class _Bridge:
    def __init__(self, tmp):
        self.cfg = NS(state_path=tmp, live=NS(client_id=27))
        self.store, self.live_factory, self.mods, self.execs, self.ibkr, self.take = _Store(), object(), [], [], {}, True
        self.held, self.ibkr_qty = 10.0, {}

    def _with_broker(self, ro, fn, live=False, account=None):
        b = self

        class B:
            def open_orders(self_):
                if isinstance(b.ibkr, Exception):
                    raise b.ibkr
                return [dict(ref=k, action="SELL", limit=v, qty=b.ibkr_qty.get(k)) for k, v in b.ibkr.items()]

            def executions(self_):
                if isinstance(b.execs, Exception):
                    raise b.execs
                return b.execs

            def account_state(self_):
                if isinstance(b.held, Exception):
                    raise b.held
                return NS(stock_qty=lambda s: b.held)

            def modify_working(self_, ref, limit=None, qty=None):
                b.mods.append((ref, limit))
                if b.take:
                    b.ibkr[ref] = limit
                return 1
        return fn(B())


class T:
    """One chaser over time: go(quote, ts) as the protect loop would call it."""
    def __init__(self, tmp, now=RTH, sn=None, status="submitted", why=""):
        self.b, self.sent, self.sold, self.now, self.sn = _Bridge(tmp), [], [], now, sn or snap()
        self.status, self.why, self.fresh, self.tmp, self.logs = status, why, None, tmp, []

    def alert(self, title, body, ticker="MARKET", priority="high", kind=None, book=None, push=None, route=True):
        self.sent.append((title, body))

    def sell(self, bridge, c, limit, rationale, q, now, started):
        if isinstance(self.status, Exception):
            raise self.status
        self.sold.append((c["perm"], c["qty"], limit, c["stop"]))
        pid = f"s{len(self.sold)}"
        if self.status != "rejected":
            started(pid)
        bridge.store[pid] = dict(id=pid, status=self.status, message=self.why, intent=dict(symbol="CAT", limit=limit,
                                                                                       qty=c["qty"]))
        if self.status == "submitted":
            bridge.ibkr[pid] = limit
        return pid, self.status, self.why

    def go(self, q, ts, age=1, **kw):
        (self.tmp / "ibkr_live_snapshot.json").write_text(json.dumps(self.sn))
        at = datetime.fromtimestamp(ts - age, ET).strftime("%Y-%m-%d %H:%M:%S")
        fresh = (lambda c: self.sn["open_orders"]) if self.fresh is None else self.fresh
        return stopchase.run(self.b, self, now=self.now, log=self.logs.append, now_ts=ts, orders=fresh, sell=self.sell,
                             quotes={"CAT": dict(q, src="ibkr", **{"tickAt": at, **kw})} if q else {})

    def hold(self, q, start=1000, secs=60, step=5, **kw):
        for k in range(0, secs + 1, step):
            self.go(q, start + k, **kw)
        return self

    @property
    def rows(self):
        return json.loads((self.tmp / "stopchase.json").read_text())["rows"]

    def titles(self, part):
        return [t for t, _ in self.sent if part in t]


# ------------------------------------------------------------------ what decides
NOWS = 1_793_800_000


def q_(age=1, **kw):
    return dict(GAP, tickAt=datetime.fromtimestamp(NOWS - age, ET).strftime("%Y-%m-%d %H:%M:%S"), **kw) if not kw else \
        {**GAP, "tickAt": datetime.fromtimestamp(NOWS - age, ET).strftime("%Y-%m-%d %H:%M:%S"), **kw}


@pytest.mark.parametrize("q,why", [
    (q_(), None), (q_(age=31), "stale"), (q_(age=-40), "stale"), (dict(GAP), "stale"), (q_(tickAt="junk"), "stale"),
    (q_(lastIsPrevClose=True), "no trade"), (q_(bid=None), "two-sided"), (q_(ask=0), "two-sided"),
    (q_(last=None), "two-sided"), (q_(bid=86.0, ask=85.0), "crossed"), (q_(bid="x"), "unreadable"),
    (q_(last=100.0, bid=90.0, ask=93.0), "don't agree"),                                        # a stray bid
    (q_(last=100.0, bid=95.0, ask=101.0), "too thin"),
    (q_(last=90.0, bid=100.0, ask=100.5), "don't agree"),                                       # a stray last
    (q_(last=100.0, bid=97.5, ask=102.5), None), (q_(last=100.0, bid=97.5, ask=102.55), "too thin"),   # 5% spread
    (q_(last=100.0, bid=95.0, ask=96.0), None), (q_(last=100.0, bid=94.99, ask=96.0), "don't agree")])
def test_only_a_line_that_holds_together_decides(q, why):
    got = stopchase.untrusted(q, NOWS)
    assert got is None if why is None else why in (got or ""), got


def test_fired_means_the_whole_book_is_under_the_stop():
    f = lambda **q: stopchase.fired(90.0, 88.0, q)
    assert f(last=85.0, bid=84.5, ask=85.5) == "gap"
    assert f(last=89.0, bid=88.5, ask=89.5) == "rest"
    assert f(last=89.0, bid=87.5, ask=90.5) is None                             # someone still asks above the trigger
    assert f(last=90.5, bid=87.0, ask=87.5) is None
    assert f(last=87.0, bid=88.0, ask=88.5) == "rest"                           # it can still fill at its floor


@pytest.mark.parametrize("now", [RTH, PRE])
def test_stray_quotes_over_the_floor_sell_nothing(tmp_path, now):
    t = T(tmp_path, now)
    t.hold(dict(last=89.5, bid=80.0, ask=90.5), secs=600)                      # a stray bid
    for k in range(20):                                                        # a low bid now and then, good ones between
        t.go(dict(last=89.5, bid=85.5, ask=89.5), 2000 + 30 * k)
        t.go(dict(last=89.5, bid=89.0, ask=90.5), 2010 + 30 * k)
    t.hold(dict(last=80.0, bid=90.5, ask=91.0), 3000, secs=600)                # a stray last under a live book
    assert not t.sold and not t.titles("selling")


def test_a_dead_line_decides_nothing(tmp_path):
    t = T(tmp_path).hold(GAP, secs=300, age=40)
    assert not t.sold


def test_a_gap_in_regular_hours_sells_after_15_seconds(tmp_path):
    t = T(tmp_path)
    t.hold(GAP, secs=10)
    assert not t.sold
    t.go(GAP, 1015)
    assert t.sold == [(77, 1.0, SALE, 90.0)] and t.titles("selling now")
    t.hold(GAP, 1100, secs=300)
    assert len(t.sold) == 1                                                    # one sale per stop


def test_extended_hours_need_45_unbroken_seconds(tmp_path):
    t = T(tmp_path, PRE)
    t.hold(GAP, secs=40)
    assert not t.sold
    t.go(OVER, 1043)                                                           # one good reading starts over
    t.hold(GAP, 1045, secs=40)
    assert not t.sold
    t.go(dict(GAP, bid=75.0), 1088)                                            # so does one that can't be trusted
    t.hold(GAP, 1090, secs=40)
    assert not t.sold
    t.hold(GAP, 1135, secs=10)
    assert len(t.sold) == 1


def test_two_readings_far_apart_are_not_a_run(tmp_path):
    t = T(tmp_path)
    for k in range(6):
        t.go(GAP, 1000 + 121 * k)
    assert not t.sold


def test_two_readings_are_not_a_run_however_long_between(tmp_path):
    t = T(tmp_path)
    t.go(GAP, 1000)
    t.go(GAP, 1100)
    assert not t.sold
    t.go(GAP, 1105)
    assert len(t.sold) == 1


@pytest.mark.parametrize("now,bound", [(RTH, 260), (PRE, 300)])
def test_a_whole_falling_book_goes_out_in_a_stated_time(tmp_path, now, bound):
    """Every sale blocks the pass for 45 s: each stop is read in every pass, so nobody's run breaks while it waits."""
    t = T(tmp_path, now, snap(*[order(qty=1, perm=i) for i in range(1, 5)], qty=4.0))
    ts = 1000
    while len(t.sold) < 4 and ts < 2000:
        n = len(t.sold)
        t.go(GAP, ts)
        ts += 45 if len(t.sold) > n else 5
    assert len(t.sold) == 4 and ts - 1000 <= bound


def test_a_failing_stop_never_starves_the_others(tmp_path):
    t = T(tmp_path, sn=snap(*[order(qty=1, perm=i) for i in range(1, 5)], qty=4.0))
    real = t.sell
    t.sell = lambda br, c, *a: (_ for _ in ()).throw(OSError("x")) if c["perm"] < 4 else real(br, c, *a)
    ts = 1000
    while not t.sold and ts < 2000:
        t.go(GAP, ts)
        ts += 45
    assert t.sold and ts < 1400


def test_a_rested_price_then_one_gap_tick_waits_for_the_gap_itself(tmp_path):
    t = T(tmp_path)
    t.hold(REST, secs=40)
    t.go(GAP, 1043)
    t.go(GAP, 1048)
    assert not t.sold                                                          # 40 s of 'rest' don't count as a gap
    t.hold(GAP, 1050, secs=15)
    assert len(t.sold) == 1


def test_under_the_trigger_and_still_resting_for_45_seconds_sells(tmp_path):
    t = T(tmp_path).hold(REST, secs=40)
    assert not t.sold
    t.hold(REST, 1045, secs=5)
    assert len(t.sold) == 1


def test_regular_hours_stops_are_left_alone_outside_them(tmp_path):
    t = T(tmp_path, PRE, snap(order(outside_rth=False))).hold(GAP, secs=300)
    assert not t.sold
    t.now = RTH
    t.hold(GAP, 2000, secs=20)
    assert len(t.sold) == 1


@pytest.mark.parametrize("s", [snap(order(parent=9), dict(order_id=9, symbol="CAT", action="BUY", type="LMT", qty=1,
                                                         sec_type="STK")),
                               snap(order(qty=0.5), qty=0.5), snap(qty=0.0)])
def test_nothing_held_whole_means_nothing_to_chase(tmp_path, s):
    t = T(tmp_path, sn=s).hold(GAP, secs=120)
    assert not t.sold


def test_a_book_that_stays_untrustworthy_under_the_floor_rings_once(tmp_path):
    t = T(tmp_path).hold(WIDE, secs=170)
    assert not t.sent
    t.hold(WIDE, 1175, secs=900)
    assert not t.sold and len(t.titles("may be through its stop")) == 1


# ------------------------------------------------------------------ the fresh read
def test_it_sells_the_order_as_it_is_now(tmp_path):
    t = T(tmp_path, sn=snap(order(qty=5, ref="a"), qty=10.0))
    t.fresh = lambda c: [order(qty=3, stop=89.0, limit=87.0, ref="a")]
    t.hold(GAP, secs=20)
    assert t.sold[0][1] == 3 and t.sold[0][3] == 89.0


def test_a_trigger_lowered_by_hand_is_not_fired(tmp_path):
    t = T(tmp_path)
    t.fresh = lambda c: [order(stop=80.0, limit=78.0)]
    t.hold(GAP, secs=300)
    assert not t.sold and not t.sent


def test_only_this_very_order_counts(tmp_path):
    t = T(tmp_path)
    t.fresh = lambda c: [order(perm=5, ref="abc")]                             # another stop with the same reference
    t.hold(GAP, secs=20)
    assert not t.sold


def test_one_empty_answer_is_not_gone(tmp_path):
    t = T(tmp_path)
    t.fresh = lambda c: []
    t.hold(GAP, secs=20)
    t.fresh = None
    t.hold(GAP, 1025, secs=90)
    assert len(t.sold) == 1


def test_a_failed_read_sells_nothing_and_is_tried_again(tmp_path):
    t = T(tmp_path)
    t.fresh = lambda c: (_ for _ in ()).throw(TimeoutError())
    t.hold(GAP, secs=20)
    assert not t.sold
    t.fresh = None
    t.hold(GAP, 1025, secs=90)
    assert len(t.sold) == 1


@pytest.mark.parametrize("o", [order(client=0), order(ref="")])
def test_a_stop_the_system_did_not_place_is_the_owners_and_rings_once_a_day(tmp_path, o):
    t = T(tmp_path, sn=snap(o))
    for k in range(4):
        t.hold(GAP, 1000 + 300 * k, secs=100)
        t.go(OVER, 1150 + 300 * k)                                             # back over the stop and under again
    assert not t.sold and len(t.titles("sell in IBKR")) == 1


# ------------------------------------------------------------------ how it goes out
def test_two_stops_on_one_stock_are_two_stops_even_with_one_reference(tmp_path):
    t = T(tmp_path, sn=snap(order(qty=5, perm=1), order(qty=5, perm=2), qty=10.0)).hold(GAP, secs=15)
    assert [(x[0], x[1]) for x in t.sold] == [(1, 5)]                          # one sale per pass ...
    t.go(GAP, 1020)
    assert [(x[0], x[1]) for x in t.sold] == [(1, 5), (2, 5)]                  # ... the next one 5 s later


def test_a_refused_sale_is_tried_again_and_rings_first_and_last(tmp_path):
    t = T(tmp_path, status="rejected", why="another exit is already working").hold(GAP, secs=30)
    assert len(t.sold) == 1 and t.titles("refused") and not t.titles("selling now")
    t.hold(GAP, 1035, secs=1200)
    assert len(t.sold) == stopchase.MAX_TRIES and len(t.titles("refused")) == 2
    t2 = T(tmp_path / "b", status="rejected")
    (tmp_path / "b").mkdir()
    t2.hold(GAP, secs=30)
    t2.status = "submitted"
    t2.hold(GAP, 1035, secs=100)
    assert len(t2.sold) == 2 and t2.titles("selling now")


def test_an_order_ibkr_refused_is_tried_again_too(tmp_path):
    t = T(tmp_path, status="error", why="IBKR rejected — the old stop(s) were put back").hold(GAP, secs=30)
    assert len(t.sold) == 1 and t.titles("refused") and not t.titles("did not go through")
    t.hold(GAP, 1035, secs=70)
    assert len(t.sold) == 2


@pytest.mark.parametrize("status,why,title", [("proposed", "", "tap to sell"), ("approved", "", "check it"),
                                              ("proposed", "Claude unavailable (x)", "tap to sell"),
                                              ("proposed", "a stray print", "Claude says hold")])
def test_a_sale_that_is_not_at_ibkr_never_says_selling(tmp_path, status, why, title):
    t = T(tmp_path, status=status, why=why).hold(GAP, secs=200)
    assert len(t.sold) == 1 and t.titles(title) and not t.titles("selling now")


def test_claudes_hold_stays_for_the_day(tmp_path):
    t = T(tmp_path, status="proposed", why="a stray print").hold(GAP, secs=20)
    t.go(OVER, 1030)
    t.hold(GAP, 1100, secs=300)
    assert len(t.sold) == 1
    t.b.store["s1"]["status"] = "expired"                                       # nothing was sent: nothing "ended unsold"
    t.go(GAP, 1500)
    assert len(t.sent) == 1


def test_one_stops_trouble_never_hides_the_next(tmp_path):
    t = T(tmp_path, sn=snap(order(qty=5, perm=1), order(qty=5, perm=2), qty=10.0))
    real = t.sell
    t.sell = lambda br, c, *a: (_ for _ in ()).throw(KeyError("x")) if c["perm"] == 1 else real(br, c, *a)
    t.hold(GAP, secs=20)
    assert [x[0] for x in t.sold] == [2]


def test_overnight_and_holidays_are_not_its_job(tmp_path):
    for now in (datetime(2026, 11, 4, 22, 0, tzinfo=ET), datetime(2026, 11, 26, 11, 0, tzinfo=ET)):
        assert not T(tmp_path, now).hold(GAP, secs=100).sold


def test_switched_off_it_sends_nothing_new(tmp_path, monkeypatch):
    monkeypatch.setattr("ibkr_bridge.sysctl.module_on", lambda *a, **k: False)
    assert not T(tmp_path).hold(GAP, secs=100).sold


@pytest.mark.parametrize("junk", ["", "null", "[]", "{", '{"day": "2026-11-04"}', '{"day": "2026-11-04", "rows": [1]}',
                                  '{"day": "2026-11-04", "rows": {"CAT:77": 1, "x": {"sale": "s9"}}}'])
def test_a_broken_state_file_never_stops_it(tmp_path, junk):
    t = T(tmp_path)
    (tmp_path / "stopchase.json").write_text(junk)
    assert len(t.hold(GAP, secs=20).sold) == 1


def test_a_full_disk_never_stops_an_exit(tmp_path, monkeypatch):
    t = T(tmp_path)
    t.hold(GAP, secs=10)
    monkeypatch.setattr(stopchase.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("full")))
    t.go(GAP, 1015)
    assert len(t.sold) == 1


# ------------------------------------------------------------------ the sale afterwards
LOW = dict(last=80.0, bid=79.5, ask=80.5)


def sale(tmp_path, **kw):
    t = T(tmp_path, **kw).hold(GAP, secs=15)
    assert len(t.sold) == 1
    return t


def test_it_follows_the_bid_reads_back_and_rings(tmp_path):
    t = sale(tmp_path)
    t.hold(LOW, 1020, secs=50)
    assert not t.b.mods                                                        # 60 s first
    t.go(dict(GAP, bid=SALE), 1080)
    assert not t.b.mods                                                        # the bid is at the limit: it fills
    t.go(dict(LOW, bid=70.0), 1145)
    t.go(LOW, 1210, age=99)
    assert not t.b.mods                                                        # strays and dead lines lower nothing
    t.go(LOW, 1275)
    assert t.b.mods == [("s1", round(79.5 * .995, 2))] and t.b.store["s1"]["intent"]["limit"] == t.b.mods[0][1]
    ts, px = 1275, 79.5
    for _ in range(12):
        ts, px = ts + 65, px * .97
        t.go(dict(last=px, bid=px, ask=px + .05), ts)
    assert len(t.b.mods) == stopchase.MAX_STEPS and len(t.sold) == 1 and len(t.titles("still not sold")) == 1


def test_a_change_ibkr_ignored_is_read_back(tmp_path):
    t = sale(tmp_path)
    t.b.take = False
    t.go(LOW, 1080)
    assert t.b.store["s1"]["intent"]["limit"] != t.b.ibkr["s1"]
    t.go(dict(GAP, bid=SALE), 1145)
    assert t.b.store["s1"]["intent"]["limit"] == t.b.ibkr["s1"]


def test_unsold_for_ten_minutes_rings_even_without_a_quote(tmp_path):
    t = sale(tmp_path)
    for k in range(12):
        t.go({}, 1080 + 65 * k)
    assert len(t.titles("still not sold")) == 1


@pytest.mark.parametrize("end", stopchase.DEAD)
def test_a_sale_that_ended_unsold_rings_once(tmp_path, end):
    t = sale(tmp_path)
    assert stopchase.selling(tmp_path, "CAT")
    t.b.store["s1"]["status"] = end
    t.hold(GAP, 1100, secs=300)
    assert len(t.titles("did not go through")) == 1 and not stopchase.selling(tmp_path, "CAT") and len(t.sold) == 1


def test_a_sale_that_dies_with_the_session_rings_at_once_even_with_the_chaser_off(tmp_path, monkeypatch):
    t = sale(tmp_path)
    monkeypatch.setattr("ibkr_bridge.sysctl.module_on", lambda *a, **k: False)
    t.now, t.b.store["s1"]["status"] = NIGHT, "cancelled"
    t.go({}, 1100)
    assert t.titles("did not go through") and not stopchase.selling(tmp_path, "CAT")


def test_a_sale_ibkr_lost_is_settled_not_followed_for_ever(tmp_path):
    t = sale(tmp_path)
    t.b.ibkr = {}
    t.go(GAP, 1080)
    assert not t.titles("did not go through")                                  # one empty answer is not "gone"
    t.go(GAP, 1145)
    assert t.titles("did not go through") and t.b.store["s1"]["status"] == "cancelled"
    assert not stopchase.selling(tmp_path, "CAT")


def test_a_lost_sale_that_sold_is_done_quietly(tmp_path):
    t = sale(tmp_path)
    t.b.ibkr, t.b.execs = {}, [dict(ref="s1", side="SLD", shares=1.0), dict(ref="zz", side="SLD", shares=9.0)]
    t.go(GAP, 1080)
    t.go(GAP, 1145)
    assert len(t.sent) == 1 and t.b.store["s1"]["status"] == "submitted" and list(t.rows.values())[0]["done"] == "sold"


@pytest.mark.parametrize("what", ["ibkr", "execs", "held"])
def test_an_unreadable_ibkr_is_not_unsold(tmp_path, what):
    t = sale(tmp_path)
    if what != "ibkr":
        t.b.ibkr = {}
    setattr(t.b, what, TimeoutError())
    for k in range(5):
        t.go(GAP, 1080 + 65 * k)
    assert not t.titles("did not go through") and t.b.store["s1"]["status"] == "submitted"


def test_another_orders_fill_is_not_this_sale(tmp_path):
    t = sale(tmp_path)
    t.b.ibkr, t.b.execs = {}, [dict(ref="zz", side="SLD", shares=9.0), dict(ref="s1", side="BOT", shares=9.0)]
    t.go(GAP, 1080)
    t.go(GAP, 1145)
    assert t.titles("did not go through")


def test_a_partly_sold_lost_sale_is_settled(tmp_path):
    t = sale(tmp_path, sn=snap(order(qty=5), qty=5.0))
    t.b.ibkr, t.b.execs = {}, [dict(ref="s1", side="SLD", shares=1.0)]
    t.go(GAP, 1080)
    t.go(GAP, 1145)
    assert t.titles("did not go through") and t.b.store["s1"]["status"] == "cancelled"     # never blocks a later exit
    assert [(x[1], x[2]["qty"]) for x in t.b.store.logs] == [("partial_fill", 1.0)]


def test_a_lost_sale_of_shares_that_are_gone_is_not_unsold(tmp_path):
    t = sale(tmp_path)
    t.b.ibkr, t.b.held = {}, 0.0                                               # yesterday's fills aren't listed today
    t.go(GAP, 1080)
    t.go(GAP, 1145)
    assert len(t.sent) == 1                                                    # one empty portfolio read is not "gone"
    t.go(GAP, 1210)
    assert not t.titles("did not go through") and t.titles("no longer held")
    t2 = T(tmp_path / "b")
    (tmp_path / "b").mkdir()
    t2.hold(GAP, secs=15)
    t2.b.ibkr, t2.b.held = {}, 0.0
    t2.go(GAP, 1080)
    t2.go(GAP, 1145)
    t2.b.held = 10.0                                                           # it was a glitch: the sale ended unsold
    t2.go(GAP, 1210)
    assert t2.titles("did not go through") and not t2.titles("no longer held")


def test_a_sale_that_shows_up_again_is_not_settled(tmp_path):
    t = sale(tmp_path)
    t.b.ibkr = {}
    t.go(GAP, 1080)
    ex = t.b.execs
    class Back(list):
        def __iter__(s):
            t.b.ibkr = {"s1": SALE}
            return iter(ex)
    t.b.execs = Back()
    t.go(GAP, 1145)
    assert not t.titles("did not go through") and t.b.store["s1"]["status"] == "submitted"


def test_the_owners_other_sell_order_is_named_and_the_stop_is_tried_again_without_end(tmp_path):
    t = T(tmp_path, status="error", why="10 CAT are already in another sell order at IBKR — cancel that order in IBKR, "
                                        "then I can sell")
    t.hold(GAP, secs=900)
    assert len(t.sold) > stopchase.MAX_TRIES and len(t.sent) == 1 and t.titles("cancel your other sell order")
    assert list(t.rows.values())[0]["tries"] == 0


class Restores(T):
    """IBKR refuses the sale and the stop comes back as a NEW order; the snapshot is 5 minutes old."""
    def __init__(self, tmp, **kw):
        super().__init__(tmp, status="error", why="IBKR rejected — the old stop(s) were put back", **kw)
        self.perm, self.others = 77, []
        self.fresh = lambda c: [order(perm=self.perm)] + self.others

    def sell(self, *a):
        self.perm += 1
        return super().sell(*a)


def test_a_stop_put_back_as_a_new_order_is_retried_after_a_minute_with_its_count(tmp_path):
    t = Restores(tmp_path)
    t.hold(GAP, secs=15)
    assert [x[0] for x in t.sold] == [77] and list(t.rows) == ["CAT:78"]
    t.hold(GAP, 1020, secs=70)
    assert [x[0] for x in t.sold] == [77, 78]                                  # no snapshot refresh needed
    t.hold(GAP, 1095, secs=900)
    assert [x[0] for x in t.sold] == [77, 78, 79, 80, 81] and len(t.titles("refused")) == 2
    t.sn = snap(order(perm=82))                                                # the snapshot catches up
    t.hold(GAP, 2000, secs=300)
    assert len(t.sold) == 5 and len(t.sent) == 2


@pytest.mark.parametrize("others", [[order(perm=90)], [order(perm=90), order(perm=91)]])
def test_two_orders_that_look_alike_are_never_guessed(tmp_path, others):
    t = Restores(tmp_path)
    t.others = others
    t.hold(GAP, secs=15)
    assert "CAT:78" not in t.rows


@pytest.mark.parametrize("other", [dict(ref="zz"), dict(stop=89.0), dict(action="BUY"), dict(symbol="KO"),
                                   dict(type="LMT")])
def test_only_the_same_stop_counts_as_put_back(tmp_path, other):
    t = Restores(tmp_path)
    t.fresh = lambda c: [order(perm=77)] if not t.sold else [dict(order(perm=99), **other)]
    t.hold(GAP, secs=15)
    assert list(t.rows) == ["CAT:77"]


def test_an_unreadable_book_after_a_refusal_keeps_the_row(tmp_path):
    t = Restores(tmp_path)
    t.fresh = lambda c: [order(perm=77)] if not t.sold else (_ for _ in ()).throw(TimeoutError())
    t.hold(GAP, secs=15)
    assert list(t.rows) == ["CAT:77"] and t.titles("refused")


@pytest.mark.parametrize("extra,words", [("", "still rests"), (" — NO STOP at IBKR now on CAT", "Check its stop")])
def test_the_push_never_claims_a_stop_that_may_be_gone(tmp_path, extra, words):
    t = T(tmp_path, status="error", why="10 CAT are already in another sell order at IBKR — cancel that order in IBKR, "
                                        "then I can sell" + extra).hold(GAP, secs=20)
    assert words in t.sent[0][1]


def test_at_the_open_an_untriggered_stop_is_looked_at_every_15_seconds(tmp_path):
    t = T(tmp_path, datetime(2026, 11, 4, 9, 31, tzinfo=ET), snap(order(outside_rth=False, status="PreSubmitted")))
    n = []
    t.fresh = lambda c: n.append(1) or t.sn["open_orders"]
    t.hold(GAP, secs=75)
    assert 4 <= len(n) <= 6


def test_a_sale_another_process_is_sending_is_not_claudes_hold(tmp_path):
    t = T(tmp_path, status="proposed", why="busy: another process is sending it right now").hold(GAP, secs=15)
    assert not t.titles("Claude") and not list(t.rows.values())[0].get("hold")


def test_extstops_sale_claude_held_is_no_sale_in_progress(tmp_path):
    stopchase.register(tmp_path, "CAT", "U1", "x1", 1000)
    stopchase.held_back(tmp_path, "x1", "a stray")
    assert not stopchase.selling(tmp_path, "CAT")


def test_a_smaller_order_than_asked_is_booked_as_it_is(tmp_path):
    t = sale(tmp_path, sn=snap(order(qty=5), qty=5.0))
    t.b.ibkr_qty["s1"] = 1.0
    t.go(GAP, 1080)
    assert t.b.store["s1"]["intent"]["qty"] == 1
    t.b.ibkr, t.b.execs = {}, [dict(ref="s1", side="SLD", shares=1.0)]
    t.go(GAP, 1145)
    t.go(GAP, 1210)
    assert not t.titles("did not go through")


def test_a_sale_sent_and_never_confirmed_is_settled_by_ibkr(tmp_path):
    t = sale(tmp_path, status="approved")
    t.hold(GAP, 1020, secs=170)
    assert not t.titles("did not go through")                                  # it may still be on its way
    t.hold(GAP, 1200, secs=130)
    assert len(t.titles("did not go through")) == 1 and t.b.store["s1"]["status"] == "cancelled"
    (tmp_path / "b").mkdir()
    t2 = sale(tmp_path / "b", status="approved")
    t2.b.ibkr["s1"] = SALE
    t2.hold(GAP, 1200, secs=130)
    assert t2.b.store["s1"]["status"] == "submitted" and not t2.titles("did not go through")


def test_a_sale_the_owner_taps_after_claudes_hold_is_followed(tmp_path):
    t = T(tmp_path, status="proposed", why="a stray print").hold(GAP, secs=15)
    assert not stopchase.selling(tmp_path, "CAT")                             # the stop still rests: the fixer may act
    t.b.store["s1"]["status"], t.b.ibkr["s1"] = "submitted", SALE
    t.go(LOW, 1100)
    t.go(LOW, 1170)
    assert t.b.mods and stopchase.selling(tmp_path, "CAT")


def test_a_sale_of_extstop_is_followed_like_its_own(tmp_path):
    t = T(tmp_path, PRE)
    t.b.store["x1"] = dict(id="x1", status="submitted", message="", intent=dict(symbol="CAT", limit=84.0, qty=10))
    t.b.ibkr["x1"] = 84.0
    stopchase.register(tmp_path, "CAT", "U1", "x1", 1000)
    t.go(LOW, 1070)
    assert t.b.mods and stopchase.selling(tmp_path, "CAT")
    stopchase.drop(tmp_path, "x1")
    assert not stopchase.selling(tmp_path, "CAT")


def test_a_stop_that_sold_while_being_cancelled_rings_nothing(tmp_path):
    t = T(tmp_path, status="error", why="CAT's stop has nothing left to sell (it filled or is gone)").hold(GAP, secs=20)
    assert len(t.sold) == 1 and not t.sent


@pytest.mark.parametrize("now", [RTH, PRE])
def test_a_book_that_is_good_and_bad_in_turn_still_rings(tmp_path, now):
    t = T(tmp_path, now)
    for k in range(60):
        t.go(GAP if k % 2 else dict(last=85.0, bid=82.0, ask=87.0), 1000 + 5 * k)
    assert not t.sold and len(t.titles("may be through its stop")) == 1


def test_a_price_back_over_the_floor_with_a_good_book_resets_the_ring(tmp_path):
    t = T(tmp_path, sn=snap(order()))
    t.hold(WIDE, secs=150)
    t.go(dict(last=89.0, bid=88.5, ask=90.5), 1155)                            # over the floor, not fired: the row stays
    t.hold(WIDE, 1160, secs=150)
    assert not t.sent


def test_a_book_back_over_the_floor_starts_that_clock_over(tmp_path):
    t = T(tmp_path).hold(WIDE, secs=150)
    t.go(OVER, 1155)
    t.hold(WIDE, 1160, secs=150)
    assert not t.sent


@pytest.mark.parametrize("how", ["read", "send"])
def test_a_fired_stop_nothing_can_be_done_about_rings_on_the_third_time(tmp_path, how):
    t = T(tmp_path)
    if how == "read":
        t.fresh = lambda c: (_ for _ in ()).throw(TimeoutError())
    else:
        t.sell = lambda *a: (_ for _ in ()).throw(OSError("db"))
    t.hold(GAP, secs=130)
    assert not t.titles("can't be sold")
    t.hold(GAP, 1135, secs=600)
    assert len(t.titles("can't be sold")) == 1


@pytest.mark.parametrize("hh,mm,status,rth,sold", [(9, 31, "PreSubmitted", False, 0), (9, 31, "Submitted", False, 1),
                                                   (9, 33, "PreSubmitted", False, 1), (9, 31, "PreSubmitted", True, 1)])
def test_at_the_open_ibkrs_own_trigger_decides(tmp_path, hh, mm, status, rth, sold):
    t = T(tmp_path, datetime(2026, 11, 4, hh, mm, tzinfo=ET), snap(order(outside_rth=rth, status=status))).hold(GAP, secs=20)
    assert len(t.sold) == sold


def test_an_open_sale_is_followed_on_the_next_day(tmp_path):
    t = sale(tmp_path)
    t.now = datetime(2026, 11, 5, 11, 0, tzinfo=ET)
    t.b.store["s1"]["status"] = "expired"
    t.go({}, 90_000)
    assert t.titles("did not go through")


def test_a_filled_sale_is_done_quietly_and_one_sales_trouble_stays_its_own(tmp_path):
    t = sale(tmp_path, sn=snap(order(qty=5, perm=1), qty=10.0))
    t.b.store["s1"]["status"] = "filled"
    t.go(GAP, 1100)
    assert len(t.sent) == 1 and list(t.rows.values())[0]["done"] == "sold"
    t2 = T(tmp_path / "b", sn=snap(order(qty=5, perm=1), order(qty=5, perm=2), qty=10.0))
    (tmp_path / "b").mkdir()
    t2.hold(GAP, secs=20)
    t2.b.store["s1"] = 5                                                        # unreadable
    t2.b.store["s2"]["status"] = "expired"
    t2.go(GAP, 1200)
    assert len(t2.titles("did not go through")) == 1


# ------------------------------------------------------------------ through the real Bridge
@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr(ai, "quotes", lambda *a, **k: {})
    monkeypatch.setattr("yfinance.download", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))


def real_bridge(tmp_path, exits=True, price=85.0):
    cfg = Config(state_dir=str(tmp_path))
    cfg.live = LiveConfig(enabled=True, account="U7654321", sleeve_enabled=True)
    cfg.standing = StandingConfig(exits=exits)
    fb = FakeBroker(AccountState("U7654321", 50_000, 20_000, 20_000, [Position("CAT", "STK", 10, 100, price)]), live=True)
    return Bridge(cfg, Store(tmp_path / "t.db"), lambda ro: fb, lambda ro, acct=None: fb), fb


C = dict(symbol="CAT", account="U7654321", qty=5.0, stop=90.0, limit=88.0, ref="abc", perm=77)


def send(b, started=None, c=C):
    return stopchase._sell(b, c, SALE, "STOP GAPPED", GAP, datetime.now(timezone.utc), started)


def test_the_sale_goes_through_the_standing_exits_and_the_one_door(tmp_path, monkeypatch):
    b, fb = real_bridge(tmp_path)
    monkeypatch.setattr(autojudge, "judge", lambda *a, **k: (True, "down — emergency rule acted",
                                                            "rules (Claude unavailable)", True))
    seen = []
    pid, status, _ = send(b, lambda p: seen.append((p, b.store.get(p)["status"], dict(fb.orders))))
    it = b.store.get(pid)["intent"]
    assert status == "submitted" and (it["cancel_stops_of"], it["cancel_stop_perm"], it["qty"]) == ("abc", 77, 5)
    assert it["meta"]["rule"] == "stop_gap" and it["account"] == "live" and not it.get("cancel_stops")
    assert seen == [(pid, "proposed", {})]                                     # known before anything was sent


def test_the_second_rung_of_a_stock_goes_out_while_the_first_still_works(tmp_path, monkeypatch):
    b, fb = real_bridge(tmp_path)
    monkeypatch.setattr(autojudge, "judge", lambda *a, **k: (True, "ok", "Claude", True))
    assert send(b)[1] == "submitted"
    fb.state.positions[0].qty = 5                                              # the first one just sold
    assert send(b, c=dict(C, ref="def", perm=78))[1] == "submitted"            # its record is not settled yet
    plain = b.propose(dict(type="stock_sell", symbol="CAT", qty=5, limit=84, account="live", purpose="sleeve",
                           cancel_stops=True, meta={"rule": "crash"}))
    assert plain["status"] == "rejected" and "already working" in plain["message"]      # any other exit still waits
    b.store.db.execute("UPDATE proposals SET submitted_at=?",
                       ((datetime.now(timezone.utc) - timedelta(hours=21)).isoformat(),))
    plain = b.propose(dict(plain["intent"]))
    assert plain["status"] == "proposed"                                       # a DAY order from yesterday is over


def test_claudes_no_leaves_the_sale_for_the_owners_tap(tmp_path, monkeypatch):
    b, fb = real_bridge(tmp_path)
    monkeypatch.setattr(autojudge, "judge", lambda *a, **k: (False, "a stray print", "Claude", True))
    pid, status, why = send(b)
    assert status == "proposed" and why == "a stray print" and not fb.orders


@pytest.mark.parametrize("exc", [TimeoutError("t"), OSError("o"), KeyError("k")])
def test_a_sale_that_could_not_be_sent_is_withdrawn_never_sent_later(tmp_path, monkeypatch, exc):
    b, fb = real_bridge(tmp_path)
    monkeypatch.setattr(b, "autopilot", lambda *a, **k: (_ for _ in ()).throw(exc))
    pid, status, why = send(b)
    assert status == "rejected" and "could not be sent" in why and type(exc).__name__ in why


def test_a_busy_gateway_is_no_tap_to_sell(tmp_path, monkeypatch):
    b, fb = real_bridge(tmp_path)
    monkeypatch.setattr(autojudge, "judge", lambda *a, **k: (True, "ok", "Claude", True))
    monkeypatch.setattr(b, "approve", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("client busy")))
    pid, status, why = send(b)
    assert status == "rejected" and "client busy" in why and not fb.orders


def test_claudes_no_is_never_withdrawn_as_unsent(tmp_path, monkeypatch):
    b, fb = real_bridge(tmp_path)
    monkeypatch.setattr(autojudge, "judge", lambda *a, **k: (True, "ok", "Claude", True))
    monkeypatch.setattr(autojudge, "gate", lambda *a, **k: (False, "a stray print"))     # the door says no at approval
    pid, status, why = send(b)
    assert status == "proposed" and why == "a stray print"


def test_a_sale_another_process_holds_is_left_to_it(tmp_path, monkeypatch):
    b, fb = real_bridge(tmp_path)
    monkeypatch.setattr(b, "autopilot", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("locked")))
    monkeypatch.setattr("ibkr_bridge.locks.acquire", lambda *a, **k: None)
    pid, status, why = send(b)
    assert status == "proposed" and why.startswith("busy:")


def test_without_the_standing_exits_it_waits_for_the_owners_tap(tmp_path):
    b, fb = real_bridge(tmp_path, exits=False)
    assert send(b)[1] == "proposed"


@pytest.mark.parametrize("rule,age,sent", [("stop_gap", 60, 1), ("stop_gap", 180, 0), ("ext_emergency", 180, 0),
                                           ("crash", 180, 1)])
def test_an_old_emergency_sale_never_goes_out_by_itself(tmp_path, monkeypatch, rule, age, sent):
    b, fb = real_bridge(tmp_path)
    asked, noon = [], datetime(2026, 12, 16, 12, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)
    monkeypatch.setattr(autojudge, "judge", lambda *a, **k: (True, "ok", "Claude", True))
    p = b.propose(dict(type="stock_sell", symbol="CAT", qty=5, limit=84, account="live", purpose="sleeve",
                       cancel_stops=True, meta={"rule": rule}), now=noon)
    monkeypatch.setattr(b, "approve", lambda pid, *a, **k: asked.append(pid) or dict(b.store.get(pid)))
    b.autopilot(now=noon + timedelta(seconds=age))
    assert len(asked) == sent


@pytest.mark.parametrize("orders,ok", [([], True), ([("LMT", 10)], False), ([("STP LMT", 10)], True)])
def test_a_restored_stop_is_not_placed_on_shares_being_sold(tmp_path, orders, ok):
    b, fb = real_bridge(tmp_path)
    oo = [dict(symbol="CAT", sec_type="STK", action="SELL", type=t, qty=q, stop=75.0) for t, q in orders]
    it = dict(type="stock_stop", symbol="CAT", qty=10, stop=80.0, meta={"rule": "executor_restore"})
    got = b._stop_vs_broker(NS(open_orders=lambda: oo), it, None)
    assert (not got) is ok
    assert not b._stop_vs_broker(NS(open_orders=lambda: oo), dict(it, meta={"rule": "stop_check"}), None)


def test_only_the_emergency_itself_is_sent(tmp_path, monkeypatch):
    b, fb = real_bridge(tmp_path)
    monkeypatch.setattr(autojudge, "judge", lambda *a, **k: (True, "ok", "Claude", True))
    other = b.propose(dict(type="stock_sell", symbol="CAT", qty=1, limit=84, account="live", purpose="sleeve",
                           meta={"rule": "own_exit_now"}))
    asked = []
    monkeypatch.setattr(b, "approve", lambda pid, *a, **k: asked.append(pid) or dict(b.store.get(pid)))
    b.autopilot(only=other["id"])
    b.autopilot(only="nope")
    pid = b.propose(dict(type="stock_stop", symbol="CAT", qty=10, stop=80.0, limit=80.0, account="live",
                         purpose="sleeve", meta={"strategy": "protect"}))["id"]
    b.propose(dict(type="stock_sell", symbol="CAT", qty=2, limit=84, account="live", purpose="sleeve",
                   meta={"rule": "crash"}))
    b.autopilot(only=pid)
    assert asked == [pid]


def test_an_emergency_never_waits_minutes_for_claude(tmp_path, monkeypatch):
    b, fb = real_bridge(tmp_path)
    got = []

    def call(cfg, job, model, system, user, post=None, **k):
        post({"x": 1}, "key")
    monkeypatch.setattr(ai, "call", call)
    monkeypatch.setattr(ai, "_post", lambda body, key, timeout=240: got.append(timeout) or (_ for _ in ()).throw(
        TimeoutError("slow")))
    import importlib
    aj = importlib.reload(autojudge)
    ok, why, by, _ = aj.judge(b.cfg, b.store, {"id": "e", "intent": dict(type="stock_sell", symbol="CAT", qty=1, limit=1,
                                               account="live", meta={"rule": "stop_gap"})}, log=lambda *_: None)
    assert ok and by == "rules (Claude unavailable)" and got and max(got) <= 30


@pytest.mark.parametrize("text,ok", [('{"verdict": "no", "why": "x"}', False), ('{"verdict": "ok"}', True),
                                     ("", True), ('{"verdict": "maybe"}', True),
                                     ('{"verdict": "No - a stray print"}', False), ('{"verdict": " no."}', False),
                                     ('{"verdict": "OK."}', True), ('{"verdict": "ok - numbers fine"}', True),
                                     ('{"verdict": "not sure"}', True), ('{"verdict": "none"}', True)])
def test_an_unreadable_answer_is_not_a_no_to_an_emergency(tmp_path, monkeypatch, text, ok):
    b, fb = real_bridge(tmp_path)
    import importlib
    aj = importlib.reload(autojudge)
    monkeypatch.setattr(ai, "call", lambda *a, **k: dict(text=text, usd=0))
    p = lambda rule: {"id": "e" + rule, "intent": dict(type="stock_sell", symbol="CAT", qty=1, limit=1, account="live",
                                                       meta={"rule": rule})}
    assert aj.judge(b.cfg, b.store, p("stop_gap"), log=lambda *_: None)[0] is ok
    got = aj.judge(b.cfg, b.store, p("swing_exit"), log=lambda *_: None)
    assert got[0] is ('"ok' in text.lower()) and (got[2] == "Claude" or not text or "not sure" in text)


# ------------------------------------------------------------------ the broker
def stp(oid=1, qty=10, lim=88.0, trig=90.0, ref="abc"):
    return resting("KO", StopLimitOrder("SELL", qty, lim, trig, tif="GTC", outsideRth=True, orderRef=ref), oid)


def gap_sale(qty=5, ref="abc", perm=None):
    return dict(type="stock_sell", symbol="KO", qty=qty, limit=85.0, account="paper", cancel_stops_of=ref,
                cancel_stop_perm=perm, meta={"rule": "stop_gap"})


def test_the_gap_sale_replaces_only_its_own_stop():
    ib = FakeIB([stp(1, 5, ref="abc"), stp(2, 5, ref="def")])
    broker(ib, [held("KO", 10)]).place(gap_sale(), "new")
    w = {t.order.orderRef: (t.order.orderType, t.order.totalQuantity) for t in ib.working("KO")}
    assert w == {"def": ("STP LMT", 5), "new": ("LMT", 5)}


def test_a_stop_that_filled_while_being_cancelled_is_not_sold_again():
    a = stp(1, 5, ref="abc")
    ib = FakeIB([a, stp(2, 5, ref="def")], fill_on_cancel={a.order.permId})
    with pytest.raises(RuntimeError, match="nothing left to sell"):
        broker(ib, [held("KO", 10)]).place(gap_sale(), "new")
    assert [t.order.orderRef for t in ib.working("KO")] == ["def"]


def test_a_partly_filled_stop_sells_only_the_rest():
    a = stp(1, 5, ref="abc")
    a.orderStatus.filled = 3
    ib = FakeIB([a])
    broker(ib, [held("KO", 7)]).place(gap_sale(), "new")
    assert [(t.order.orderRef, t.order.totalQuantity) for t in ib.working("KO")] == [("new", 2)]


def test_a_stop_that_is_not_there_any_more_means_no_sale():
    ib = FakeIB([])
    with pytest.raises(RuntimeError, match="nothing left to sell"):
        broker(ib, [held("KO", 10)]).place(gap_sale(), "new")
    assert not ib.trades


def test_a_refused_gap_sale_puts_the_stop_back():
    ib = FakeIB([stp(1, 5, ref="abc")], refuse=lambda c, o: o.orderType == "LMT")
    with pytest.raises(RuntimeError, match="put back on KO"):
        broker(ib, [held("KO", 5)]).place(gap_sale(), "new")
    assert [(t.order.orderRef, t.order.auxPrice) for t in ib.working("KO")] == [("abc", 90.0)]


def crash_sale(qty=10, **kw):
    return dict(type="stock_sell", symbol="KO", qty=qty, limit=85.0, account="paper", cancel_stops=True,
                meta={"rule": "crash"}, **kw)


def test_any_sale_that_takes_stops_down_sells_only_what_is_left():
    a = stp(1, 5, ref="abc")
    ib = FakeIB([a, stp(2, 5, ref="def")], fill_on_cancel={a.order.permId})
    broker(ib, [held("KO", 10)]).place(crash_sale(), "new")
    assert [(t.order.orderRef, t.order.totalQuantity) for t in ib.working("KO")] == [("new", 5)]


def ext_sale(qty=10):
    return dict(crash_sale(qty), meta={"rule": "ext_emergency"})


@pytest.mark.parametrize("make", [gap_sale, ext_sale])
def test_the_owners_own_working_sale_is_never_sold_again(make):
    ib = FakeIB([stp(1, 10), resting("KO", LimitOrder("SELL", 3, 120.0, orderRef=""), 9)])
    ib.trades.append(ib.trades[1])                                              # IBKR lists it twice
    broker(ib, [held("KO", 10)]).place(make(10), "new")
    assert [t.order.totalQuantity for t in ib.working("KO") if t.order.orderRef == "new"] == [7]


def test_an_emergency_with_no_stop_left_is_still_capped():
    ib = FakeIB([resting("KO", LimitOrder("SELL", 10, 85.0, orderRef="sellnow"), 9)])
    with pytest.raises(RuntimeError, match="then I can sell"):
        broker(ib, [held("KO", 10)]).place(ext_sale(), "new")                   # both together would be short 10
    ib = FakeIB([])
    with pytest.raises(RuntimeError, match="every share is sold"):
        broker(ib, []).place(ext_sale(), "new")
    ib = FakeIB([])
    broker(ib, [held("KO", 5)]).place(ext_sale(10), "new")
    assert ib.working("KO")[0].order.totalQuantity == 5


@pytest.mark.parametrize("make", [gap_sale, ext_sale])
def test_a_sale_that_cannot_go_out_never_touches_the_stop(make):
    tr = stp(1, 10)
    ib = FakeIB([tr, resting("KO", LimitOrder("SELL", 10, 120.0), 9)])
    cancelled = []
    ib.cancelOrder = lambda o: cancelled.append(o)
    for _ in range(3):
        with pytest.raises(RuntimeError, match="then I can sell"):
            broker(ib, [held("KO", 10)]).place(make(10), "new")
    assert not cancelled and tr.orderStatus.status == "Submitted" and len(ib.trades) == 2


def test_a_crash_sale_is_not_blocked_by_a_far_take_profit():
    ib = FakeIB([stp(1, 10), resting("KO", LimitOrder("SELL", 10, 120.0), 9)])
    broker(ib, [held("KO", 10)]).place(crash_sale(), "new")
    assert [t.order.totalQuantity for t in ib.working("KO") if t.order.orderRef == "new"] == [10]


@pytest.mark.parametrize("other", [dict(sym="PG"), dict(acct="U_OTHER"), dict(status="Filled"), dict(status="Cancelled")])
def test_only_this_holdings_working_sales_count(other):
    o = resting(other.get("sym", "KO"), LimitOrder("SELL", 3, 120.0), 9, other.get("status", "Submitted"))
    o.order.account = other.get("acct", "DU1")
    ib = FakeIB([stp(1, 10), o])
    broker(ib, [held("KO", 10)]).place(ext_sale(), "new")
    assert [t.order.totalQuantity for t in ib.working("KO") if t.order.orderRef == "new"] == [10]


def test_a_glitchy_empty_portfolio_never_blocks_an_exit():
    ib = FakeIB([stp(1, 10)])
    b = broker(ib, [])
    b._positions_qty = lambda c: 10
    b.place(crash_sale(), "new")
    assert [(t.order.orderRef, t.order.totalQuantity) for t in ib.working("KO")] == [("new", 10)]


def test_a_sale_without_stops_to_cancel_keeps_its_size():
    ib = FakeIB([])
    broker(ib, []).place(crash_sale(6), "new")
    assert ib.working("KO")[0].order.totalQuantity == 6


def test_our_own_cancel_that_still_reads_submitted_is_waited_for():
    tr = stp(1, 5)
    tr.order.clientId = 27
    ib = LateIB([tr])
    ib.client.clientId = 27
    ib.cancelOrder = lambda o: ib.todo.append((ib.t + 3.5, tr, "Cancelled"))     # still 'Submitted' at 2 s
    broker(ib, [held("KO", 5)]).place(gap_sale(), "new")
    assert [t.order.orderRef for t in ib.working("KO")] == ["new"]


@pytest.mark.parametrize("client,words", [(27, "NO STOP at IBKR"), (0, "placed by hand")])
def test_a_stop_that_never_cancels_sends_nothing(client, words):
    tr = stp(1, 5)
    tr.order.clientId = client
    ib = LateIB([tr])
    ib.client.clientId = 27
    ib.cancelOrder = lambda o: None
    with pytest.raises(RuntimeError, match=words):
        broker(ib, [held("KO", 5)]).place(gap_sale(), "new")


def test_other_cancel_stops_sales_keep_their_size():
    ib = FakeIB([])
    broker(ib, [held("KO", 10)]).place(dict(gap_sale(6), meta={"rule": "swing_exit"}), "new")
    assert ib.working("KO")[0].order.totalQuantity == 6


def test_the_gap_sale_takes_one_order_of_two_with_the_same_reference():
    ib = FakeIB([stp(1, 5, trig=90.0), stp(2, 5, trig=80.0, lim=78.0)])
    broker(ib, [held("KO", 10)]).place(gap_sale(perm=ib.trades[0].order.permId), "new")
    assert sorted((t.order.orderType, t.order.auxPrice if t.order.orderType != "LMT" else 0)
                  for t in ib.working("KO")) == [("LMT", 0), ("STP LMT", 80.0)]


@pytest.mark.parametrize("other,sold", [(2, 3), (0, 5)])
def test_the_gap_sale_never_sells_what_the_owners_order_already_sells(other, sold):
    ib = FakeIB([stp(1, 5)])
    if other:
        ib.trades.append(resting("KO", LimitOrder("SELL", other, 120.0, orderRef="by_owner"), 9))
    broker(ib, [held("KO", 5)]).place(gap_sale(), "new")
    assert [t.order.totalQuantity for t in ib.working("KO") if t.order.orderRef == "new"] == [sold]


def test_all_shares_already_being_sold_means_no_sale_and_the_stop_comes_back():
    ib = FakeIB([stp(1, 5), resting("KO", LimitOrder("SELL", 5, 120.0, orderRef="by_owner"), 9)])
    with pytest.raises(RuntimeError, match="already in another sell order"):
        broker(ib, [held("KO", 5)]).place(gap_sale(), "new")
    assert sorted(t.order.orderRef for t in ib.working("KO")) == ["abc", "by_owner"]


def test_an_order_the_owner_places_while_the_stop_is_being_cancelled_still_caps():
    ib = FakeIB([stp(1, 5)])
    real = ib.cancelOrder

    def cancel(o):
        real(o)
        if o.orderRef == "abc":
            ib.trades.append(resting("KO", LimitOrder("SELL", 5, 120.0, orderRef="by_owner"), 9))
    ib.cancelOrder = cancel
    with pytest.raises(RuntimeError, match="then I can sell"):
        broker(ib, [held("KO", 5)]).place(gap_sale(), "new")
    assert sorted(t.order.orderRef for t in ib.working("KO")) == ["abc", "by_owner"]


def test_shares_sold_by_hand_meanwhile_are_not_sold_again():
    ib = FakeIB([stp(1, 5)])
    with pytest.raises(RuntimeError, match="no sale sent"):
        broker(ib, []).place(gap_sale(), "new")
    assert not ib.working("KO")


class LateIB(FakeIB):
    """IBKR answers late: the n-th sleep after placing / cancelling."""
    def __init__(self, trades, kill_after=None, cancel_after=None):
        super().__init__(trades)
        self.kill_after, self.cancel_after, self.t, self.todo = kill_after, cancel_after, 0.0, []

    def placeOrder(self, c, o):
        tr = super().placeOrder(c, o)
        if o.orderType == "LMT" and self.kill_after is not None:
            self.todo.append((self.t + self.kill_after, tr, "Cancelled"))
        return tr

    def cancelOrder(self, o):
        for tr in self.trades:
            if tr.order.orderId == o.orderId:
                if self.cancel_after is None:
                    tr.orderStatus.status = "Cancelled"
                else:
                    tr.orderStatus.status = "PendingCancel"
                    self.todo.append((self.t + self.cancel_after, tr, "Cancelled"))

    def sleep(self, s=0):
        self.t += s
        for at, tr, status in self.todo:
            if self.t >= at:
                tr.orderStatus.status = status


def test_a_sale_ibkr_cancels_three_seconds_later_puts_the_stop_back():
    ib = LateIB([stp(1, 5)], kill_after=3)
    with pytest.raises(RuntimeError, match="put back on KO"):
        broker(ib, [held("KO", 5)]).place(gap_sale(), "new")
    assert [t.order.orderRef for t in ib.working("KO")] == ["abc"]


def test_a_cancel_that_takes_four_seconds_still_sells():
    ib = LateIB([stp(1, 5)], cancel_after=3.5)
    broker(ib, [held("KO", 5)]).place(gap_sale(), "new")
    assert [t.order.orderRef for t in ib.working("KO")] == ["new"]


def test_a_cancel_that_never_lands_sends_nothing_and_rings():
    ib = LateIB([stp(1, 5)], cancel_after=60)
    with pytest.raises(RuntimeError, match="NO STOP at IBKR"):
        broker(ib, [held("KO", 5)]).place(gap_sale(), "new")
    assert not [t for t in ib.trades if t.order.orderRef == "new"]


# ------------------------------------------------------------------ a missing stop, and Claude out of credit
def test_restoring_a_missing_stop_does_not_wait_for_claude():
    assert "executor_restore" in autojudge.EMERGENCY_RULES
    assert autojudge.is_emergency({"meta": {"rule": "executor_restore"}})
    assert not autojudge.is_emergency({"meta": {"rule": "stop_check"}})        # an ordinary stop move still does


@pytest.mark.parametrize("msg,down", [
    ('Anthropic API 400: {"message":"Your credit balance is too low to access the Anthropic API."}', True),
    ('Anthropic API 400: {"message":"You have reached your specified API usage limits."}', True),
    ('Anthropic API 400: {"message":"messages.4: user messages must have non-empty content"}', False),
    ('Anthropic API 400: {"message":"x-anthropic-billing-header is a reserved keyword"}', False)])
def test_out_of_credit_is_an_outage(msg, down):
    assert ai.route_down(RuntimeError(msg)) is down


def fixer(tmp_path, monkeypatch):
    b, fb = real_bridge(tmp_path, exits=False, price=100.0)
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        at=datetime.now(timezone.utc).isoformat(), open_orders=[], all_positions=[dict(
            symbol="CAT", sec_type="STK", qty=10, avg_cost=100, market_price=100, account="U7654321")])))
    monkeypatch.setattr("ibkr_bridge.room.entry_intent", lambda s, sym: {"stop": 90.0, "meta": {}})
    (tmp_path / "executor.json").write_text(json.dumps({"seen": {"CAT|nostop": time.time() - 200}}))
    old = b.propose(dict(type="stock_stop", symbol="CAT", qty=10, stop=85.0, limit=85.0, account="live",
                         purpose="sleeve", meta={"strategy": "protect", "rule": "stop_check"}))
    assert old["status"] == "proposed"
    return b, old["id"]


def stops(b):
    return [(p["intent"]["meta"]["rule"], p["intent"]["stop"]) for p in b.store.list(statuses=("proposed",))
            if p["intent"]["type"] == "stock_stop"]


def run_fixer(b):
    return executor.cycle(b, None, datetime.now(timezone.utc), log=lambda *a: None, force=True)


def test_a_stop_refused_because_claude_was_down_does_not_block_the_fixer(tmp_path, monkeypatch):
    b, old = fixer(tmp_path, monkeypatch)
    b.store.log(old, "claude_no", "Claude unavailable (Anthropic API 400) — waits for your tap")
    run_fixer(b)
    assert ("executor_restore", 90.0) in stops(b)


@pytest.mark.parametrize("events", [[], [("claude_no", "the trigger is above the price")],
                                    [("claude_no", "Claude unavailable (x)"), ("claude_no", "numbers wrong")],
                                    [("claude_no", "Claude unavailable (x)"), ("app_approve", "")]])
def test_any_other_waiting_stop_still_holds_the_fixer_back(tmp_path, monkeypatch, events):
    b, old = fixer(tmp_path, monkeypatch)
    for k, d in events:
        b.store.log(old, k, d)
    run_fixer(b)
    assert stops(b) == [("stop_check", 85.0)]


def test_the_fixer_leaves_a_stop_that_is_being_sold(tmp_path, monkeypatch):
    b, old = fixer(tmp_path, monkeypatch)
    b.store.log(old, "claude_no", "Claude unavailable (x)")
    (tmp_path / "stopchase.json").write_text(json.dumps({"rows": {"CAT:abc": dict(symbol="CAT", sale="s1")}}))
    run_fixer(b)
    assert stops(b) == [("stop_check", 85.0)]


def down(b, pid):
    b.store.log(pid, "claude_no", "Claude unavailable (x)")


def again(tmp_path):
    st = json.loads((tmp_path / "executor.json").read_text())
    st["acted"] = {}
    (tmp_path / "executor.json").write_text(json.dumps(st))


def restores(b):
    return [p for p in b.store.list(limit=500) if p["intent"]["meta"].get("rule") == "executor_restore"]


def test_the_fixer_gives_up_after_three_and_hands_it_over_once(tmp_path, monkeypatch):
    b, old = fixer(tmp_path, monkeypatch)
    down(b, old)
    rang = []
    rem = NS(alert=lambda title, *a, **k: rang.append(title))
    for _ in range(8):
        executor.cycle(b, rem, datetime.now(timezone.utc), log=lambda *a: None, force=True)
        for p in restores(b):
            down(b, p["id"])
        again(tmp_path)
    assert len(restores(b)) == executor.RESTORES_DAY and len([x for x in rang if "needs a decision" in x]) == 1


def test_between_two_tries_there_are_ten_minutes(tmp_path, monkeypatch):
    b, old = fixer(tmp_path, monkeypatch)
    down(b, old)
    for _ in range(4):
        run_fixer(b)
        for p in restores(b):
            down(b, p["id"])
    assert len(restores(b)) == 1


def test_the_owners_reject_stands_for_the_day(tmp_path, monkeypatch):
    b, old = fixer(tmp_path, monkeypatch)
    b.store.log(old, "app_reject", "")
    b.store.set_status(old, "rejected", "rejected in the app")
    run_fixer(b)
    assert not restores(b)


def test_claudes_real_no_is_handed_over_not_repeated(tmp_path, monkeypatch):
    b, old = fixer(tmp_path, monkeypatch)
    again(tmp_path)
    run_fixer(b)
    down(b, old)
    run_fixer(b)
    p, = restores(b)
    b.store.log(p["id"], "claude_no", "the trigger is above the price")
    b.store.set_status(p["id"], "expired", "")
    b.store.set_status(old, "expired", "")
    again(tmp_path)
    rang = []
    for _ in range(3):
        executor.cycle(b, NS(alert=lambda t, *a, **k: rang.append(t)), datetime.now(timezone.utc), log=lambda *a: None,
                       force=True)
        again(tmp_path)
    assert len(restores(b)) == 1 and len(rang) == 1


@pytest.mark.parametrize("kind,detail", [("app_reject", ""), ("claude_no", "too tight")])
def test_an_answer_to_a_raise_is_no_answer_to_a_missing_stop(tmp_path, monkeypatch, kind, detail):
    b, old = fixer(tmp_path, monkeypatch)
    b.store.log(old, kind, detail)
    b.store.set_status(old, "rejected", "")
    b.store.db.execute("UPDATE proposals SET created_at=? WHERE id=?",
                       ((datetime.now(timezone.utc) - timedelta(seconds=230)).isoformat(), old))
    run_fixer(b)
    assert len(restores(b)) == (1 if datetime.now(ET).hour or datetime.now(ET).minute > 5 else len(restores(b)))


@pytest.mark.parametrize("status,since,placed", [("proposed", 200, 1), ("approved", 200, 0), ("approved", 1000, 1)])
def test_a_waiting_raise_never_keeps_a_lost_stop_away(tmp_path, monkeypatch, status, since, placed):
    b, old = fixer(tmp_path, monkeypatch)
    b.store.set_status(old, status, "")
    b.store.db.execute("UPDATE proposals SET created_at=? WHERE id=?",
                       ((datetime.now(timezone.utc) - timedelta(seconds=since + 30)).isoformat(), old))
    (tmp_path / "executor.json").write_text(json.dumps({"seen": {"CAT|nostop": time.time() - since}}))
    run_fixer(b)
    assert len(restores(b)) == placed


def _rings(b, tmp_path, secs):
    rang = []
    (tmp_path / "executor.json").write_text(json.dumps({"seen": {"CAT|nostop": time.time() - secs}}))
    for _ in range(2):
        executor.cycle(b, NS(alert=lambda t, body, *a, **k: rang.append(body)), datetime.now(timezone.utc),
                       log=lambda *a: None, force=True)
    return rang


@pytest.mark.parametrize("secs,n", [(200, 0), (2000, 1)])
def test_a_stop_that_waits_half_an_hour_for_a_tap_is_told_once(tmp_path, monkeypatch, secs, n):
    b, old = fixer(tmp_path, monkeypatch)
    assert len(_rings(b, tmp_path, secs)) == n


@pytest.mark.parametrize("secs,n", [(200, 0), (1000, 1)])
def test_a_sale_only_the_store_knows_about_is_told_once(tmp_path, monkeypatch, secs, n):
    b, old = fixer(tmp_path, monkeypatch)
    down(b, old)
    s = b.propose(dict(type="stock_sell", symbol="CAT", qty=1, limit=100, account="live", purpose="sleeve",
                       meta={"rule": "sell_now"}))
    b.store.set_status(s["id"], "submitted", "")
    assert len(_rings(b, tmp_path, secs)) == n and not restores(b)


def test_two_reasons_on_one_day_are_both_told(tmp_path, monkeypatch):
    b, old = fixer(tmp_path, monkeypatch)
    down(b, old)
    rang = []
    rem = NS(alert=lambda t, body, *a, **k: rang.append(body))
    go = lambda: (executor.cycle(b, rem, datetime.now(timezone.utc), log=lambda *a: None, force=True), again(tmp_path))
    snap_ = tmp_path / "ibkr_live_snapshot.json"
    base = json.loads(snap_.read_text())
    snap_.write_text(json.dumps(dict(base, open_orders=[dict(symbol="CAT", account="U7654321", sec_type="STK",
                                                             action="SELL", type="LMT", qty=10, limit=100)])))
    go()
    snap_.write_text(json.dumps(base))
    monkeypatch.setattr("ibkr_bridge.room.entry_intent", lambda s, sym: {"stop": 99.5, "meta": {}})
    go()
    go()
    assert len(rang) == 2


@pytest.mark.parametrize("status,hours,blocked", [("submitted", 1, True), ("approved", 1, True), ("filled", 1, False),
                                                  ("submitted", 30, False)])
def test_no_stop_on_shares_the_system_is_selling(tmp_path, monkeypatch, status, hours, blocked):
    b, old = fixer(tmp_path, monkeypatch)
    down(b, old)
    s = b.propose(dict(type="stock_sell", symbol="CAT", qty=10, limit=100, account="live", purpose="sleeve",
                       meta={"rule": "sell_now"}))
    b.store.set_status(s["id"], status, "")
    b.store.db.execute("UPDATE proposals SET created_at=? WHERE id=?",
                       ((datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(), s["id"]))
    run_fixer(b)
    assert bool(restores(b)) is not blocked


def test_no_stop_on_top_of_the_owners_working_sale(tmp_path, monkeypatch):
    b, old = fixer(tmp_path, monkeypatch)
    down(b, old)
    s = json.loads((tmp_path / "ibkr_live_snapshot.json").read_text())
    s["open_orders"] = [dict(symbol="CAT", account="U7654321", sec_type="STK", action="SELL", type="LMT", qty=10, limit=100)]
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(s))
    rang = []
    for _ in range(3):
        executor.cycle(b, NS(alert=lambda t, *a, **k: rang.append(t)), datetime.now(timezone.utc), log=lambda *a: None,
                       force=True)
        again(tmp_path)
    assert not restores(b) and len(rang) == 1


@pytest.mark.parametrize("last_stop,level", [(95.0, 95.0), (80.0, 90.0), (99.45, 99.45), (99.5, None),
                                              (101.0, None)])
def test_a_stop_comes_back_where_it_was_never_lower(tmp_path, monkeypatch, last_stop, level):
    b, old = fixer(tmp_path, monkeypatch)
    down(b, old)
    st = json.loads((tmp_path / "executor.json").read_text())
    st["lastStop"] = {"U7654321|CAT": last_stop, "U7654321|GONE": 50.0}
    (tmp_path / "executor.json").write_text(json.dumps(st))
    run_fixer(b)
    assert [p["intent"]["stop"] for p in restores(b)] == ([level] if level else [])
    assert list(json.loads((tmp_path / "executor.json").read_text())["lastStop"]) == ["U7654321|CAT"]


def test_a_better_stop_already_prepared_sets_the_level(tmp_path, monkeypatch):
    b, old = fixer(tmp_path, monkeypatch)
    down(b, old)
    monkeypatch.setattr("ibkr_bridge.room.entry_intent", lambda s, sym: {"stop": 80.0, "meta": {}})
    run_fixer(b)
    assert [p["intent"]["stop"] for p in restores(b)] == [80.0]                # a RAISE Claude never saw is no level
    p, = restores(b)
    b.store.set_intent(p["id"], dict(p["intent"], stop=95.0))
    down(b, p["id"])
    again(tmp_path)
    run_fixer(b)
    assert sorted(p["intent"]["stop"] for p in restores(b)) == [95.0, 95.0]


def test_resting_stops_are_remembered_only_from_a_read_that_saw_them():
    pos = [dict(symbol="KO", account="U1", qty=3), dict(symbol="JNJ", account="U1", qty=1)]
    o = lambda sym, stop, **k: dict(symbol=sym, account="U1", action="SELL", type="STP LMT", stop=stop, sec_type="STK", **k)
    st = {"lastStop": {"U1|JNJ": 90.0, "U1|OLD": 10.0}}
    executor.last_stops(st, dict(orders_ok=False, all_positions=pos, open_orders=[o("KO", 50)]))
    assert st["lastStop"] == {"U1|JNJ": 90.0, "U1|OLD": 10.0}
    executor.last_stops(st, dict(all_positions=pos, open_orders=[
        o("KO", 50), o("KO", 52), o("KO", 99, parent=7), dict(order_id=7, symbol="KO", action="BUY")]))
    assert st["lastStop"] == {"U1|JNJ": 90.0, "U1|KO": 52.0}


def test_a_broken_fixer_state_never_stops_it(tmp_path, monkeypatch):
    b, old = fixer(tmp_path, monkeypatch)
    (tmp_path / "executor.json").write_text("[]")
    run_fixer(b)
    assert json.loads((tmp_path / "executor.json").read_text())["seen"]


def test_a_stop_waits_while_the_shares_are_being_sold(tmp_path):
    from ibkr_bridge.service import Bridge
    b = object.__new__(Bridge)
    b._stream_last = lambda sym: None
    oo = [dict(symbol="MSFT", action="SELL", sec_type="STK", type="LMT", qty=10.0)]
    broker = NS(open_orders=lambda: oo)
    it = dict(type="stock_stop", symbol="MSFT", qty=10, stop=90.0, meta=dict(rule="executor_restore"))
    v = Bridge._stop_vs_broker(b, broker, it, None)
    assert any("being sold right now" in x for x in v), v
