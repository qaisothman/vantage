"""Stops rest at IBKR for regular hours only; a wider emergency line is watched outside them (extstop.py)."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest

from ibkr_bridge import broker, extstop, stopchase

ET = ZoneInfo("America/New_York")

def test_every_stop_rests_for_regular_hours_only():
    stop = dict(type="stock_stop", symbol="AMZN", qty=10, limit=100.0, stop=100.0, account="paper", meta={"strategy": "ask"})
    buy = dict(type="stock_buy", symbol="AMZN", qty=10, limit=110.0, stop=100.0, account="paper", meta={})
    assert "GTC, regular hours" in broker.describe(stop)[0] and "GTC, regular hours" in broker.describe(buy)[1]


def test_emergency_line_and_which_holdings_rely_on_it():
    assert extstop.emergency_level(100.0, 0.02) == 95.0 and extstop.emergency_level(100.0, 0.08) == 92.0
    snap = dict(all_positions=[dict(symbol="AMZN", sec_type="STK", qty=10, account="U1"),
                               dict(symbol="HON", sec_type="STK", qty=10, account="U1"),
                               dict(symbol="KO", sec_type="STK", qty=10, account="U1")],
                open_orders=[dict(symbol="AMZN", account="U1", action="SELL", type="STP LMT", stop=100.0, qty=10,
                                  sec_type="STK", outside_rth=False),
                             dict(symbol="HON", account="U1", action="SELL", type="STP LMT", stop=90.0, qty=10,
                                  sec_type="STK", outside_rth=True),
                             dict(symbol="KO", account="U1", action="SELL", type="STP LMT", stop=90.0, qty=10,
                                  sec_type="STK")])                                   # no field: IBKR covers it
    rows = extstop.rth_only_stops(snap)
    assert list(rows) == [("U1", "AMZN")] and rows[("U1", "AMZN")] == dict(trigger=100.0, qty=10)


class _B:
    def __init__(self, tmp):
        self.cfg = NS(state_path=tmp)
        self.made, self.only, self.after = [], [], dict(status="submitted", message="")
        self.store = NS(list=lambda statuses=(), limit=0: [], get=lambda pid: self.after, events_for=lambda *a: [])

    def propose(self, it, now=None):
        self.made.append(it)
        return {"status": "proposed", "id": "x"}

    def autopilot(self, now=None, only=None):
        self.only.append(only)
        return []


def xq(ts, last, bid=None, ask=None, age=1, **kw):
    """An IBKR line that updated `age` s ago, with a tight book unless given."""
    at = datetime.fromtimestamp(ts - age, ET).strftime("%Y-%m-%d %H:%M:%S")
    return {"AMZN": dict(last=last, bid=bid or last - .05, ask=ask or last + .05, tickAt=at, **kw)}


def test_after_hours_emergency_needs_two_readings_under_the_line(tmp_path, monkeypatch):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        all_positions=[dict(symbol="AMZN", sec_type="STK", qty=10, account="U1")],
        open_orders=[dict(symbol="AMZN", account="U1", action="SELL", type="STP LMT", stop=100.0, qty=10,
                          sec_type="STK", outside_rth=False)])))
    monkeypatch.setattr(extstop, "atr_of", lambda state, sym: 0.05)              # line = 100 x 0.95 = 95
    b = _B(tmp_path)
    after = datetime(2026, 11, 19, 16, 30, tzinfo=ET).astimezone(timezone.utc)
    assert extstop.cycle(b, None, after, quotes=xq(1000, 98.0), now_ts=1000) == [] and not b.made
    assert extstop.cycle(b, None, after, quotes=xq(1000, 94.0), now_ts=1000) == []   # first reading
    assert extstop.cycle(b, None, after, quotes=xq(1040, 93.0), now_ts=1040) == []  # too soon
    assert extstop.cycle(b, None, after, quotes=xq(1100, 94.0), now_ts=1100) == []   # the same print
    out = extstop.cycle(b, None, after, quotes=xq(1110, 92.0, 91.0), now_ts=1110)
    assert out and b.made[0]["meta"]["rule"] == "ext_emergency" and b.made[0]["cancel_stops"]
    assert b.made[0]["limit"] == round(91.0 * (1 - extstop.LIMIT_UNDER_BID), 2) and b.made[0]["qty"] == 10
    assert (b.made[0]["account"], b.made[0]["purpose"], b.made[0]["ibkr_account"]) == ("live", "sleeve", "U1")   # real money
    assert b.only == ["x"]                                                        # this order alone
    assert extstop.cycle(b, None, after, quotes=xq(2000, 90.0), now_ts=2000) == []   # once a session
    regular = datetime(2026, 11, 19, 11, 0, tzinfo=ET).astimezone(timezone.utc)
    assert extstop.session(regular) is None


def test_a_bounce_back_over_the_line_resets_the_first_reading(tmp_path, monkeypatch):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        all_positions=[dict(symbol="AMZN", sec_type="STK", qty=10, account="U1")],
        open_orders=[dict(symbol="AMZN", account="U1", action="SELL", type="STP LMT", stop=100.0, qty=10,
                          sec_type="STK", outside_rth=False)])))
    monkeypatch.setattr(extstop, "atr_of", lambda state, sym: 0.05)
    b = _B(tmp_path)
    pre = datetime(2026, 11, 20, 7, 0, tzinfo=ET).astimezone(timezone.utc)
    extstop.cycle(b, None, pre, quotes=xq(1000, 94.0), now_ts=1000)
    extstop.cycle(b, None, pre, quotes=xq(1040, 96.0), now_ts=1040)                 # back over the line
    assert extstop.cycle(b, None, pre, quotes=xq(1100, 93.0), now_ts=1100) == [] and not b.made


def _ext(tmp_path, monkeypatch):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        all_positions=[dict(symbol="AMZN", sec_type="STK", qty=10, account="U1")],
        open_orders=[dict(symbol="AMZN", account="U1", action="SELL", type="STP LMT", stop=100.0, qty=10,
                          sec_type="STK", outside_rth=False)])))
    monkeypatch.setattr(extstop, "atr_of", lambda state, sym: 0.05)
    sent = []
    rem = NS(alert=lambda title, body, *a, **k: sent.append((title, body)))
    pre = datetime(2026, 11, 20, 7, 0, tzinfo=ET).astimezone(timezone.utc)
    b = _B(tmp_path)
    return b, sent, lambda q, ts: extstop.cycle(b, rem, pre, quotes=q, now_ts=ts, log=lambda m: None)


@pytest.mark.parametrize("kw", [dict(bid=80.0), dict(age=120), dict(lastIsPrevClose=True), dict(bid=85.0, ask=99.0),
                                dict(bid=90.0, ask=0.001), dict(bid=100.0, ask=101.0)])
def test_a_stray_or_stale_line_is_no_emergency_reading(tmp_path, monkeypatch, kw):
    b, sent, go = _ext(tmp_path, monkeypatch)
    for k, last in enumerate((94.0, 93.0, 92.0)):
        go(xq(1000 + 70 * k, last, **kw), 1000 + 70 * k)
    assert not b.made and not sent


@pytest.mark.parametrize("status,words,again", [("submitted", "sent to IBKR", False), ("proposed", "your tap", False),
                                                ("error", "NOT sent", True), ("rejected", "NOT sent", True)])
def test_the_emergency_push_says_what_really_happened(tmp_path, monkeypatch, status, words, again):
    b, sent, go = _ext(tmp_path, monkeypatch)
    b.after = dict(status=status, message="m")
    go(xq(1000, 94.0), 1000)
    go(xq(1100, 93.0), 1100)
    assert len(sent) == 1 and words in sent[0][1] and len(b.made) == 1
    go(xq(1200, 92.0), 1200)
    go(xq(1300, 91.0), 1300)
    assert len(b.made) == 1                                                        # cool-down
    for ts, px in ((1500, 90.0), (1600, 89.0), (1700, 88.0)):
        go(xq(ts, px), ts)
    assert len(b.made) == (2 if again else 1)


def _two(tmp_path, monkeypatch):
    b, sent, go = _ext(tmp_path, monkeypatch)
    pos = [dict(symbol=s, sec_type="STK", qty=10, account="U1") for s in ("BAD", "AMZN")]
    oo = [dict(symbol=s, account="U1", action="SELL", type="STP LMT", stop=100.0, qty=10, sec_type="STK", outside_rth=False)
          for s in ("BAD", "AMZN")]
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(all_positions=pos, open_orders=oo)))
    real = b.propose
    b.propose = lambda it, now=None: (_ for _ in ()).throw(OSError("no account")) if it["symbol"] == "BAD" else real(it)

    def step(ts, px):
        q = xq(ts, px)
        go({"BAD": q["AMZN"], "AMZN": q["AMZN"]}, ts)
    return b, sent, step


def test_one_holdings_trouble_never_hides_the_next_and_rings(tmp_path, monkeypatch):
    b, sent, step = _two(tmp_path, monkeypatch)
    for k in range(40):
        step(1000 + 15 * k, 94.0 - .01 * k)
    assert [m["symbol"] for m in b.made] == ["AMZN"]
    assert len([t for t, _ in sent if t.startswith("BAD: the emergency sale can't be sent")]) == 1


def test_an_error_after_it_may_have_been_sent_rings_at_once(tmp_path, monkeypatch):
    b, sent, go = _ext(tmp_path, monkeypatch)
    b.store.events_for = lambda *a: (_ for _ in ()).throw(OSError("database is locked"))
    go(xq(1000, 94.0), 1000)
    go(xq(1100, 93.0), 1100)
    assert len([t for t, _ in sent if "can't be sent" in t]) == 1


def test_a_full_disk_never_stops_the_emergency_sale(tmp_path, monkeypatch):
    b, sent, go = _ext(tmp_path, monkeypatch)
    go(xq(1000, 94.0), 1000)
    import os
    monkeypatch.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(OSError("full")))
    go(xq(1100, 93.0), 1100)
    assert len(b.made) == 1 and b.only == ["x"]


def test_a_stale_line_or_a_thin_book_in_between_starts_over(tmp_path, monkeypatch):
    b, sent, go = _ext(tmp_path, monkeypatch)
    for mid in (dict(age=120), dict(bid=70.0)):
        go(xq(1000, 94.0), 1000)
        go(xq(1040, 93.0, **mid), 1040)
        go(xq(1100, 92.0), 1100)
        assert not b.made
        go(xq(1110, 99.0), 1110)                                                   # over the line: from the start


def test_the_owners_other_sell_order_is_named_once_and_asked_again(tmp_path, monkeypatch):
    b, sent, go = _ext(tmp_path, monkeypatch)
    b.after = dict(status="error", message="10 AMZN are already in another sell order at IBKR: cancel that order, "
                                           "then I can sell")
    for k in range(80):
        go(xq(1000 + 15 * k, 94.0 - .01 * k), 1000 + 15 * k)
    assert len(b.made) > extstop.MAX_TRIES and len(sent) == 1 and "then I can sell" in sent[0][1]
    assert json.loads((tmp_path / "extstop.json").read_text())["tries"] == {"U1|AMZN": 0}
    assert json.loads((tmp_path / "stopchase.json").read_text())["rows"] == {}


def test_claudes_no_is_no_sale_in_progress(tmp_path, monkeypatch):
    b, sent, go = _ext(tmp_path, monkeypatch)
    b.after = dict(status="proposed", message="")
    b.store.events_for = lambda *a: [dict(detail="a stray print")]
    go(xq(1000, 94.0), 1000)
    go(xq(1100, 93.0), 1100)
    assert b.made and not stopchase.selling(tmp_path, "AMZN") and "your tap" in sent[0][1]


def test_the_whole_book_must_be_under_the_stop_and_not_too_wide():
    assert not extstop.sane(dict(last=94.0, bid=92.0, ask=101.0), 95.0, 100.0)
    assert extstop.sane(dict(last=94.0, bid=92.0, ask=100.0), 95.0, 100.0)
    assert not extstop.sane(dict(last=90.0, bid=85.0, ask=94.0), 95.0, 100.0)      # just over 10% wide


def test_the_emergency_sale_is_followed_and_a_dead_one_is_not(tmp_path, monkeypatch):
    b, sent, go = _ext(tmp_path, monkeypatch)
    during = []
    b.autopilot = lambda now=None, only=None: during.append(stopchase.selling(tmp_path, "AMZN")) or []
    go(xq(1000, 94.0), 1000)
    go(xq(1100, 93.0), 1100)
    assert during == [True] and stopchase.selling(tmp_path, "AMZN")                # known before it is sent, and after
    (tmp_path / "b").mkdir()
    b, sent, go = _ext(tmp_path / "b", monkeypatch)
    b.after = dict(status="error", message="IBKR rejected")
    go(xq(1000, 94.0), 1000)
    go(xq(1100, 93.0), 1100)
    assert not stopchase.selling(tmp_path / "b", "AMZN")
    rows = json.loads((tmp_path / "b" / "stopchase.json").read_text())["rows"]
    assert rows == {}


def test_a_failing_emergency_sale_stops_after_four_and_rings_first_and_last(tmp_path, monkeypatch):
    b, sent, go = _ext(tmp_path, monkeypatch)
    b.after = dict(status="error", message="IBKR rejected")
    for k in range(300):
        go(xq(1000 + 15 * k, 94.0 - .01 * k), 1000 + 15 * k)
    assert len(b.made) == extstop.MAX_TRIES and len(sent) == 2


def test_one_emergency_sale_per_pass_and_the_next_holding_follows(tmp_path, monkeypatch):
    b, sent, go = _ext(tmp_path, monkeypatch)
    names = ("AAA", "AMZN")
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        all_positions=[dict(symbol=s, sec_type="STK", qty=10, account="U1") for s in names],
        open_orders=[dict(symbol=s, account="U1", action="SELL", type="STP LMT", stop=100.0, qty=10, sec_type="STK",
                          outside_rth=False) for s in names])))
    both = lambda ts, px: go({s: xq(ts, px)["AMZN"] for s in names}, ts)
    both(1000, 94.0)
    both(1100, 93.0)
    assert len(b.made) == 1
    both(1110, 92.0)
    assert sorted(m["symbol"] for m in b.made) == ["AAA", "AMZN"]


@pytest.mark.parametrize("bid,limit", [(89.0, 88.11), (84.0, 85.5)])
def test_the_emergency_limit_stays_near_the_last_trade(tmp_path, monkeypatch, bid, limit):
    b, sent, go = _ext(tmp_path, monkeypatch)
    go(xq(1000, 91.0, bid, bid + 2), 1000)
    go(xq(1100, 90.0, bid, bid + 2), 1100)
    assert abs(b.made[0]["limit"] - limit) < 0.011


@pytest.mark.parametrize("junk", ["[]", "null", "{"])
def test_a_broken_emergency_state_never_stops_it(tmp_path, monkeypatch, junk):
    b, sent, go = _ext(tmp_path, monkeypatch)
    (tmp_path / "extstop.json").write_text(junk)
    go(xq(1000, 94.0), 1000)
    go(xq(1100, 93.0), 1100)
    assert len(b.made) == 1


def test_bid_and_last_must_agree_both_ways():
    assert not extstop.sane(dict(last=100.0, bid=89.0, ask=90.0), 110.0)           # the bid 11% under the trade
    assert not extstop.sane(dict(last=89.0, bid=100.0, ask=101.0), 110.0)          # the trade 11% under the book
    assert extstop.sane(dict(last=100.0, bid=91.0, ask=92.0), 110.0)


def test_a_killed_process_never_sends_the_emergency_sale_twice(tmp_path, monkeypatch):
    b, sent, go = _ext(tmp_path, monkeypatch)
    seen = []
    b.autopilot = lambda now=None, only=None: seen.append(json.loads((tmp_path / "extstop.json").read_text())["sold"])
    go(xq(1000, 94.0), 1000)
    go(xq(1100, 93.0), 1100)
    assert seen == [["U1|AMZN"]]


def test_the_chaser_leaves_regular_hours_stops_alone_after_hours():
    snap = dict(all_positions=[dict(symbol="AMZN", sec_type="STK", qty=10, account="U1")],
                open_orders=[dict(symbol="AMZN", account="U1", action="SELL", type="STP LMT", stop=100.0, limit=98.0,
                                  qty=10, sec_type="STK", outside_rth=False)])
    assert stopchase.candidates(snap)[0]["rth_only"] is True


def test_a_thin_quote_is_not_an_emergency():
    assert extstop.sane({"last": 94.0, "bid": 93.5, "ask": 94.5}, 95.0)
    assert extstop.sane({"last": 80.0, "bid": 76.0, "ask": 83.0}, 95.0)             # a deep fall with a 9% spread
    assert not extstop.sane({"last": 90.0, "bid": 70.0, "ask": 90.0}, 95.0)         # 25% spread
    assert not extstop.sane({"last": 90.0, "bid": 70.0}, 95.0)                       # stray bid
    assert not extstop.sane({"last": 96.0, "bid": 95.5, "ask": 96.5}, 95.0)         # over the line


def test_mixed_stops_are_watched_for_the_uncovered_shares():
    snap = dict(all_positions=[dict(symbol="CAT", sec_type="STK", qty=10, account="U1")],
                open_orders=[dict(symbol="CAT", account="U1", action="SELL", type="STP LMT", stop=85.0, qty=4,
                                  sec_type="STK", outside_rth=True),
                             dict(symbol="CAT", account="U1", action="SELL", type="STP LMT", stop=90.0, qty=6,
                                  sec_type="STK", outside_rth=False)])
    assert extstop.rth_only_stops(snap)[("U1", "CAT")] == dict(trigger=90.0, qty=10)


def test_extstop_with_a_real_bridge_hands_off_and_refusals(tmp_path, monkeypatch):
    from ibkr_bridge.broker import FakeBroker
    from ibkr_bridge.config import Config, LiveConfig
    from ibkr_bridge.models import AccountState, Position
    from ibkr_bridge.service import Bridge
    from ibkr_bridge.store import Store
    from ibkr_bridge import handsoff
    cfg = Config(state_dir=str(tmp_path))
    cfg.live = LiveConfig(enabled=True, account="U1", sleeve_enabled=True)
    real = FakeBroker(AccountState("U1", 50_000, 20_000, 20_000, [Position("AMZN", "STK", 10, 110.0, 105.0)]), live=True)
    b = Bridge(cfg, Store(tmp_path / "t.db"), lambda ro: real, lambda ro, acct=None: real)
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        all_positions=[dict(symbol="AMZN", sec_type="STK", qty=10, account="U1")],
        open_orders=[dict(symbol="AMZN", account="U1", action="SELL", type="STP LMT", stop=100.0, qty=10,
                          sec_type="STK", outside_rth=False)])))
    monkeypatch.setattr(extstop, "atr_of", lambda state, sym: 0.05)
    assert "ext_emergency" in handsoff.EMERGENCY_RULES                           # hands-off never blocks it
    after = datetime(2026, 11, 19, 16, 30, tzinfo=ET).astimezone(timezone.utc)
    extstop.cycle(b, None, after, quotes=xq(1000, 94.0, 93.5), now_ts=1000)
    monkeypatch.setattr(b, "propose", lambda it, now=None: {"id": "r", "status": "rejected", "message": "nope"})
    extstop.cycle(b, None, after, quotes=xq(1100, 93.0, 92.5), now_ts=1100)
    st = json.loads((tmp_path / "extstop.json").read_text())
    assert st["sold"] == []                                                      # refused: not given up
    made = []
    monkeypatch.setattr(b, "propose", lambda it, now=None: made.append(it) or {"status": "proposed", "id": "x"})
    monkeypatch.setattr(b, "autopilot", lambda now=None, only=None: [])
    extstop.cycle(b, None, after, quotes=xq(1500, 92.0, 91.5), now_ts=1500)   # after the cool-down
    extstop.cycle(b, None, after, quotes=xq(1600, 91.0, 90.5), now_ts=1600)
    assert made and made[0]["meta"]["rule"] == "ext_emergency"


def test_stopchase_session_follows_the_calendar_and_skips_regular_hours_stops_after_hours():
    half_day = datetime(2026, 11, 27, 14, 0, tzinfo=ET).astimezone(timezone.utc)    # Friday after Thanksgiving
    assert stopchase.session(half_day) == "extended"
    assert stopchase.session(datetime(2026, 11, 26, 11, 0, tzinfo=ET).astimezone(timezone.utc)) is None   # holiday
    assert stopchase.session(datetime(2026, 11, 20, 11, 0, tzinfo=ET).astimezone(timezone.utc)) == "regular"


def test_night_guard_widens_only_system_regular_hours_stops(monkeypatch):
    from ibkr_bridge import gapguard
    monkeypatch.setattr(extstop, "atr_of", lambda state, sym: 0.05)
    assert gapguard.night_level(100.0, False, "order001", "/x", "AMZN") == 95.0
    assert gapguard.night_level(100.0, True, "order001", "/x", "AMZN") == 100.0      # extended-hours stop
    assert gapguard.night_level(100.0, False, "", "/x", "AMZN") == 100.0           # the owner's hand-placed stop


def test_a_stray_bid_never_triggers_the_emergency_sale(tmp_path, monkeypatch):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        all_positions=[dict(symbol="AMZN", sec_type="STK", qty=10, account="U1")],
        open_orders=[dict(symbol="AMZN", account="U1", action="SELL", type="STP LMT", stop=100.0, qty=10,
                          sec_type="STK", outside_rth=False)])))
    monkeypatch.setattr(extstop, "atr_of", lambda state, sym: 0.05)
    b = _B(tmp_path)
    after = datetime(2026, 11, 19, 16, 30, tzinfo=ET).astimezone(timezone.utc)
    extstop.cycle(b, None, after, quotes=xq(1000, 94.0, 70.0), now_ts=1000)
    extstop.cycle(b, None, after, quotes=xq(1100, 93.0, 70.0), now_ts=1100)
    assert not b.made


def test_a_sell_resting_far_above_does_not_count_as_being_sold():
    st = NS(list=lambda statuses=(), limit=0: [
        dict(intent=dict(account="live", type="stock_sell", symbol="AMZN", qty=10, limit=110.0)),
        dict(intent=dict(account="live", type="stock_sell", symbol="AMZN", qty=2, limit=101.0))])
    assert extstop.working_sells(st, "AMZN", None, last=100.0) == 2


def test_a_refused_sale_waits_before_it_is_tried_again(tmp_path, monkeypatch):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        all_positions=[dict(symbol="AMZN", sec_type="STK", qty=10, account="U1")],
        open_orders=[dict(symbol="AMZN", account="U1", action="SELL", type="STP LMT", stop=100.0, qty=10,
                          sec_type="STK", outside_rth=False)])))
    monkeypatch.setattr(extstop, "atr_of", lambda state, sym: 0.05)
    after = datetime(2026, 11, 19, 16, 30, tzinfo=ET).astimezone(timezone.utc)
    (tmp_path / "extstop.json").write_text(json.dumps({
        "session": "2026-11-19:after", "seen": {"U1|AMZN": {"ts": 900.0, "last": 94.5}},
        "sold": []}))
    calls = []
    b = _B(tmp_path)
    b.after = dict(status="rejected", message="no")
    b.propose = lambda it, now=None: calls.append(it) or {"id": "r", "status": "rejected", "message": "no"}
    extstop.cycle(b, None, after, quotes=xq(1000, 94.0, 93.5), now_ts=1000)
    assert len(calls) == 1
    extstop.cycle(b, None, after, quotes=xq(1005, 93.0, 92.5), now_ts=1005)
    extstop.cycle(b, None, after, quotes=xq(1100, 92.0, 91.5), now_ts=1100)   # cooling down
    assert len(calls) == 1
