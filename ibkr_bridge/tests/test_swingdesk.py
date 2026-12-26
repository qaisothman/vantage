"""The swing desk: setups from the strategy, Claude's judgment, one tap, and the exits of a plan."""
import json
import sqlite3
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest

from ibkr_bridge import ai, strategy, sysctl
from ibkr_bridge import swingdesk as sd
from ibkr_bridge.config import Config, LiveConfig
from ibkr_bridge.models import AccountState
from ibkr_bridge.tests.test_strategy import flat

ET = ZoneInfo("America/New_York")
T = lambda h, m=0, d=4: datetime(2026, 12, d, h, m, tzinfo=ET)   # day 4 = a Friday
BARS = flat(210, last=102)                                       # a close above the high of 101, exit line 99
QUIET, WEAK = flat(210), flat(210, last=95)
SETUP = strategy.setup(BARS)
ANSWER = dict(symbol="MSFT", grade="B", why="results beat, the sector moves too", risks="a report in three weeks",
              confirmations=[dict(t="a clear reason", ok=True), dict(t="volume", ok="maybe")])


class Remote:
    def __init__(self):
        self.sent, self.docs = [], {}

    def alert(self, title, body, sym="", priority="", kind="", **k):
        self.sent.append(dict(title=title, body=body, kind=kind, **k))

    def publish(self, kind, d):
        self.docs[kind] = d

    @property
    def rung(self):
        return [m for m in self.sent if m.get("push")]


class Orders:
    """The order store: propose() saves the order, and the test then changes its status."""

    def __init__(self):
        self.rows, self.expiry, self.fills = {}, {}, {}

    def get(self, pid):
        return dict(self.rows[pid]) if pid in self.rows else None

    def list(self, statuses=None, limit=300):
        return [r for r in self.rows.values() if not statuses or r["status"] in statuses]

    def set_status(self, pid, status, message="", **_):
        self.rows[pid].update(status=status, message=message)

    def set_expiry(self, pid, t):
        self.expiry[pid] = t

    def events_for(self, pid, kind=None):
        return self.fills.get(pid, [])


class Bridge:
    def __init__(self, folder, answer=None):
        self.cfg, self.store, self.proposed, self.answer = cfg(folder), Orders(), [], answer or {}

    def propose(self, it):
        self.proposed.append(it)
        rid = f"o{len(self.proposed)}"
        self.store.rows[rid] = dict(id=rid, status="proposed", intent=it, message="", created_at=T(10, 31).isoformat(),
                                    expires_at=T(15, 45).isoformat())
        return {"id": rid, "status": "proposed", "intent": it, **self.answer}

    def autopilot(self, only=None):
        return []


def cfg(folder):
    return Config(state_dir=str(folder))


def quote(last, at, sym="MSFT"):
    return {sym: {"last": last, "src": "ibkr", "at": at.isoformat()}}


def snapshot(folder, at, shares=0.0, orders=(), cash=30_000):
    held = [dict(symbol="MSFT", sec_type="STK", qty=shares)] if shares else []
    (folder / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        at=at.isoformat(), all_positions=held, open_orders=list(orders), account=dict(cash=cash, net_liquidation=30_000))))


def saved(folder, pid="P"):
    return sd.load(folder)["plans"][pid]


def plan(folder, **kw):
    """A saved plan for MSFT: price 102, exit line 99."""
    row = sd.row("MSFT", BARS, SETUP, T(10, 15).date(), 102.0)
    p, why = sd.clean(ANSWER, row, SETUP, T(10, 15))
    assert p, why
    p.update(dict(id="P", createdAt=T(10, 16).isoformat(), status="armed") | kw)
    with sd.edit(folder) as d:
        d["plans"]["P"] = p
    return p


def open_plan(folder, **kw):
    return plan(folder, **{**dict(status="open", qty0=30, sold=0, oid="buy1", heldBefore=0, fillAt=T(10, 40).isoformat()),
                           **kw})


@pytest.fixture(autouse=True)
def account(monkeypatch):
    from ibkr_bridge import sizing
    monkeypatch.setattr(sizing, "active_net_liq", lambda state, live_cfg=None: 30_000.0)
    monkeypatch.setattr(ai, "yahoo_quote", lambda s, yf=None: None)
    sd._QCACHE.clear()
    sd._LAST_MANAGE.clear()


# ---------------------------------------------------------------- the run
@pytest.fixture
def bars(monkeypatch):
    """What the market shows: MSFT has a setup, and the market filter is open."""
    now = {"SPY": flat(210, last=101), "MSFT": BARS, "KO": QUIET}
    monkeypatch.setattr(sd, "daily_bars", lambda state, names, at, log=print: {s: now[s] for s in names if s in now})
    monkeypatch.setattr(sd, "_quotes", lambda state, names, at: quote(102.5, at))
    return now


def answers(plans=(), updates=(), watch=()):
    asked = []

    def decide(user):
        asked.append(user)
        return dict(market="calm", plans=list(plans), updates=list(updates), watch=list(watch))
    return decide, asked


def test_a_run_turns_a_setup_into_a_plan_with_the_levels_of_the_strategy(tmp_path, bars):
    decide, asked = answers([ANSWER], watch=[dict(symbol="KO", why="no reason for the move")])
    r = Remote()
    assert sd.run_job(cfg(tmp_path), r, slot="am", now=T(10, 15), decide=decide).startswith("1 new (MSFT B)")
    (row,) = asked[0]["rows"]
    assert row["symbol"] == "MSFT" and row["setup"] and row["breakout"] == 101 and row["exitLine"] == 99
    (p,) = sd.load(tmp_path)["plans"].values()
    assert (p["status"], p["grade"], p["entry"]["level"], p["wrongIf"]["level"]) == ("armed", "B", 102.5, 99)
    assert p["entry"]["until"] == "2026-12-04" and p["range"] == round(SETUP.daily_range, 4)
    assert [c["ok"] for c in p["confirmations"]] == [True, None]
    assert "New idea: MSFT (B)" in r.rung[0]["title"] and r.docs["swing_plans"]["watch"][0]["symbol"] == "KO"


def test_claude_is_not_asked_without_a_setup_or_an_open_plan(tmp_path, bars):
    decide, asked = answers([ANSWER])
    bars["MSFT"] = QUIET
    assert sd.run_job(cfg(tmp_path), None, now=T(10, 15), decide=decide) == "no setup"
    bars["MSFT"], bars["SPY"] = BARS, WEAK
    assert "market filter" in sd.run_job(cfg(tmp_path), None, now=T(10, 15), decide=decide)
    del bars["SPY"]
    assert "no history" in sd.run_job(cfg(tmp_path), None, now=T(10, 15), decide=decide)
    assert not asked and [r["why"] for r in sd.load(tmp_path)["runs"]][0] == "no setup"


@pytest.mark.parametrize("sym", ["KO", "XYZ", "SPY"])
def test_claude_cannot_add_a_name_that_has_no_setup(tmp_path, bars, sym):
    decide, _ = answers([dict(ANSWER, symbol=sym)])
    assert "dropped" in sd.run_job(cfg(tmp_path), None, now=T(10, 15), decide=decide)
    assert not sd.load(tmp_path)["plans"]


def test_a_holding_outside_the_watch_list_is_no_candidate(tmp_path, bars):
    bars["XYZ"] = BARS
    bars["MSFT"] = QUIET
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({"all_positions": [dict(symbol="XYZ", sec_type="STK",
                                                                                         qty=5)]}))
    assert "XYZ" in sd.watch_list(tmp_path)
    assert sd.run_job(cfg(tmp_path), None, now=T(10, 15), decide=answers()[0]) == "no setup"


def test_a_price_back_under_the_exit_line_makes_no_plan():
    row = sd.row("MSFT", BARS, SETUP, T(10, 15).date(), 98.5)
    p, why = sd.clean(ANSWER, row, SETUP, T(10, 15))
    assert p is None and "under the exit line" in why


def test_a_plan_made_after_the_close_is_for_the_next_session():
    row = sd.row("MSFT", BARS, SETUP, T(16, 30).date())
    assert sd.clean(ANSWER, row, SETUP, T(16, 30))[0]["entry"]["until"] == "2026-12-07"     # Friday evening -> Monday


def test_the_review_can_cancel_close_and_raise_but_only_where_it_fits(tmp_path, bars):
    plan(tmp_path)
    with sd.edit(tmp_path) as d:
        for sym, status in (("KO", "open"), ("CAT", "open"), ("HON", "ordered")):
            d["plans"][sym] = dict(d["plans"]["P"], id=sym, symbol=sym, status=status)
    decide, _ = answers(updates=[dict(id="P", action="cancel", why="the news was wrong"),
                                 dict(id="KO", action="close", why="x"),
                                 dict(id="CAT", action="raise_stop", level=101, why="y"),
                                 dict(id="HON", action="cancel", why="an order waits: the owner decides"), "junk"])
    out = sd.run_job(cfg(tmp_path), Remote(), now=T(16, 30), decide=decide)
    ps = sd.load(tmp_path)["plans"]
    assert "3 updates" in out and ps["P"]["status"] == "cancelled" and ps["KO"]["closeAsked"] == "x"
    assert ps["CAT"]["raiseTo"] == 101 and ps["HON"]["status"] == "ordered"


def test_a_failed_answer_of_claude_changes_nothing(tmp_path, bars):
    def broken(user):
        raise RuntimeError("overloaded")
    assert "Claude failed" in sd.run_job(cfg(tmp_path), None, now=T(10, 15), decide=broken)
    assert "Claude failed" in sd.run_job(cfg(tmp_path), None, now=T(10, 15), decide=lambda user: ([], 0))
    assert not sd.load(tmp_path)["plans"]


def test_the_switch_stops_the_desk(tmp_path, bars):
    sysctl.set_switch(tmp_path, "swingdesk", False, by="Owner (app)")
    assert "switched off" in sd.run_job(cfg(tmp_path), None, now=T(10, 15), decide=answers([ANSWER])[0])


def test_a_second_run_waits_for_the_first_one(tmp_path, bars, monkeypatch):
    monkeypatch.setattr(sd, "SLOT_WAIT_S", 5)
    with sd._one_run(tmp_path) as free:
        assert free
        out = []
        t = threading.Thread(target=lambda: out.append(sd.run_job(cfg(tmp_path), None, now=T(10, 15),
                                                                  decide=answers([ANSWER])[0])))
        t.start()
        t.join(0.2)
        assert not out
    t.join(8)
    assert out and out[0].startswith("1 new")


def test_the_question_is_never_cut_in_the_middle():
    u = dict(rows=[dict(symbol=f"S{i}", note="x" * 300) for i in range(400)], openPlans=[dict(id="1", why="y" * 900)])
    s = sd.fit_user(u, cap=40_000)
    d = json.loads(s)
    assert len(s) <= 40_000 and d["rows"][0]["symbol"] == "S0" and "left out" in d["rowsNote"]


def test_the_prompt_carries_the_strategy_and_names_no_level_for_claude_to_set():
    text = sd.SYSTEM.format(max_new=3)
    assert strategy.SUMMARY in text and "at most 3" in text and "SWING DESK" in text[:400]


# ---------------------------------------------------------------- daily bars
def frame(days, close=100.0):
    pd = pytest.importorskip("pandas")
    return pd.DataFrame(dict(High=[close + 1] * len(days), Low=[close - 1] * len(days), Close=[close] * len(days)),
                        index=pd.to_datetime(days))


def test_only_finished_sessions_count_and_a_missing_one_is_read_again(tmp_path, monkeypatch):
    import sys
    pd = pytest.importorskip("pandas")
    calls = []

    def download(names, **_):
        calls.append(list(names))
        days = dict(MSFT=["2026-12-02", "2026-12-03", "2026-12-04"], KO=["2026-12-01", "2026-12-02"])
        return pd.concat({s: frame(days[s]) for s in names}, axis=1, sort=True)
    monkeypatch.setitem(sys.modules, "yfinance", NS(download=download))
    got = sd.daily_bars(tmp_path, ["MSFT", "KO"], T(10, 15))
    assert len(got["MSFT"]) == 2 and "KO" not in got                      # Friday is not over; KO misses Thursday
    sd.daily_bars(tmp_path, ["MSFT", "KO"], T(10, 20))
    assert calls == [["MSFT", "KO"], ["KO"]]
    assert len(sd.daily_bars(tmp_path, ["MSFT"], T(16, 30))["MSFT"]) == 3


@pytest.mark.parametrize("at, day", [(T(10, 15), "2026-12-03"), (T(16, 5), "2026-12-03"), (T(16, 30), "2026-12-04"),
                                     (T(12, 0, 6), "2026-12-04")])
def test_last_session(at, day):
    assert sd.last_session(at).isoformat() == day


# ---------------------------------------------------------------- the loop
def test_the_loop_starts_each_slot_once_and_the_order_job_at_the_open(tmp_path):
    b, started = Bridge(tmp_path), []
    go = lambda at: sd.cycle(b, None, now=at, spawn=started.append, quotes={})
    plan(tmp_path)
    go(T(9, 0))
    assert not started                                                     # before the open: the plan waits
    go(T(9, 31))
    go(T(9, 32))
    assert started == [["fire", "--id", "P"]]                              # started once, tried again after 10 minutes
    go(T(9, 42))
    assert len(started) == 2
    sd._set(tmp_path, "P", status="no_order")
    for at in (T(10, 15), T(10, 20), T(16, 30), T(16, 46), T(16, 50)):
        go(at)
    assert started[2:] == [["run", "--slot", "am"], ["run", "--slot", "close"], ["grade"]]
    go(T(10, 15, 5))
    assert len(started) == 5                                               # Saturday


def test_a_plan_without_an_order_ends_with_its_session(tmp_path):
    plan(tmp_path)
    sd.cycle(Bridge(tmp_path), None, now=T(9, 31, 7), spawn=lambda a: None, quotes={})
    assert saved(tmp_path)["status"] == "expired"


def test_the_switch_keeps_the_exits_of_approved_plans(tmp_path):
    open_plan(tmp_path)
    sysctl.set_switch(tmp_path, "swingdesk", False, by="Owner (app)")
    snapshot(tmp_path, T(15, 50), 30)
    b = Bridge(tmp_path)
    out = sd.cycle(b, None, now=T(15, 52), spawn=lambda a: pytest.fail("no jobs while off"), quotes=quote(98, T(15, 52)))
    assert b.proposed[0]["qty"] == 30 and any("wrong" in x for x in out)


def test_a_stale_read_never_revives_a_cancelled_plan(tmp_path):
    plan(tmp_path)
    sd._set(tmp_path, "P", status="cancelled")
    assert sd._set(tmp_path, "P", expect=("armed",), status="ordered") == {}
    assert saved(tmp_path)["status"] == "cancelled"


# ---------------------------------------------------------------- the order
def fire(folder, last=102.5, at=T(10, 31), quotes=None, bridge=None, remote=None):
    b = bridge or Bridge(folder)
    out = sd.fire_job(b.cfg, b, remote, "P", now=at, quote_fn=lambda s: quote(last, at) if quotes is None else quotes)
    return out, b


def test_the_order_has_the_stop_and_the_size_of_the_strategy_and_waits_for_the_tap(tmp_path):
    plan(tmp_path)
    snapshot(tmp_path, T(10, 30))
    r = Remote()
    out, b = fire(tmp_path, remote=r)
    (it,) = b.proposed
    assert "ready" in out and it["type"] == "stock_buy" and it["limit"] == round(102.5 * sd.LIMIT_OVER, 2)
    assert it["stop"] == strategy.stop(it["limit"], SETUP.daily_range)
    assert it["qty"] == strategy.shares(30_000, it["limit"], it["stop"])
    assert it["meta"]["needs_tap"] and it["meta"]["plan"] == "P" and "asked" not in it["meta"]
    assert r.rung[0]["action"]["category"] == "ORDER" and "Valid until 15:45" in r.rung[0]["body"]
    p = saved(tmp_path)
    assert p["status"] == "ordered" and p["firePx"] == 102.5 and b.store.expiry["o1"] == T(15, 45)
    assert p["worstUsd"] == pytest.approx((it["limit"] - it["stop"]) * it["qty"], abs=0.01)


def test_an_order_never_spends_more_than_the_limit_for_one_name_or_the_free_cash():
    p = dict(range=2.0)
    full, _ = sd.share_order(p, 100.0, 30_000, 30_000, 30_000)
    assert full["qty"] == int(150 / 4) and not full["cut"]
    name, _ = sd.share_order(p, 100.0, 30_000, 2_000, 30_000)
    assert name["qty"] == 19 and "one name" in name["cut"]
    cash, _ = sd.share_order(p, 100.0, 30_000, 30_000, 1_500)
    assert cash["qty"] == 14 and "free cash" in cash["cut"]
    assert "buys no share" in sd.share_order(p, 100.0, 30_000, 30_000, 50)[1]
    assert "risks more" in sd.share_order(dict(range=200.0), 1_000.0, 30_000, 30_000, None)[1]
    assert "not worth" in sd.share_order(p, 100.0, 30_000, 1_000, None)[1]


def test_free_cash_leaves_out_the_buys_already_sent(tmp_path):
    from ibkr_bridge.sizing import free_cash
    assert free_cash(tmp_path) is None
    snapshot(tmp_path, T(10), cash=10_000)
    store = Orders()
    buy = dict(type="stock_buy", account="live", qty=10, limit=100)
    store.rows = {k: dict(id=k, status=s, intent=it) for k, s, it in (
        ("a", "submitted", buy), ("b", "proposed", buy), ("c", "approved", dict(buy, account="paper")))}
    assert free_cash(tmp_path, store) == 9_000


@pytest.mark.parametrize("last, why", [(98.5, "under the exit line"), (105.5, "moved more than")])
def test_no_order_when_the_price_left_the_plan(tmp_path, last, why):
    plan(tmp_path)
    snapshot(tmp_path, T(10, 30))
    r = Remote()
    out, b = fire(tmp_path, last, remote=r)
    assert why in out and not b.proposed and saved(tmp_path)["status"] == "no_order"
    assert r.sent and not r.rung                                           # the market's reason: the inbox, no ring


def test_no_order_when_the_position_list_is_old_or_hands_off_is_on(tmp_path):
    plan(tmp_path)
    snapshot(tmp_path, T(10, 0), 50)
    out, b = fire(tmp_path)
    assert "position list" in out and not b.proposed
    plan(tmp_path)
    snapshot(tmp_path, T(10, 30))
    (tmp_path / "handsoff.json").write_text(json.dumps({"symbols": {"MSFT": {"on": True}}}))
    assert "hands-off" in fire(tmp_path)[0]


def test_a_fault_of_the_system_rings(tmp_path):
    class Broken(Bridge):
        def propose(self, it):
            raise AttributeError("no attribute 'get'")
    down = dict(status="rejected", message="['Error 1100: Connectivity between IBKR and TWS has been lost']")
    for b in (Broken(tmp_path), Bridge(tmp_path, down)):
        plan(tmp_path)
        snapshot(tmp_path, T(10, 30))
        r = Remote()
        fire(tmp_path, bridge=b, remote=r)
        assert len(r.rung) == 1 and "fault" in r.rung[0]["title"] and r.rung[0]["kind"] == "system"


def test_an_order_is_never_priced_from_a_line_that_stands_still(tmp_path, monkeypatch):
    plan(tmp_path)
    snapshot(tmp_path, T(10, 30))
    dead = {"MSFT": {"last": 100.0, "src": "ibkr", "at": T(10, 31).isoformat(), "lastIsPrevClose": True}}
    out, b = fire(tmp_path, quotes=dead)
    p = saved(tmp_path)
    assert "tries again" in out and p["status"] == "armed" and p["priceTries"] == 1
    assert (T(10, 31) - sd._ts(p["fireStarted"])).total_seconds() == 600 - sd.PRICE_RETRY_S
    monkeypatch.setattr(ai, "yahoo_quote", lambda s, yf=None: {"last": 102.0, "at": T(10, 32).isoformat()})
    fire(tmp_path, quotes=dead, at=T(10, 33), bridge=b)
    assert len(b.proposed) == 1


def test_the_tries_for_a_price_end_and_start_again_each_session(tmp_path):
    p = plan(tmp_path)
    p["entry"]["until"] = "2026-12-07"
    r = Remote()
    for k in range(sd.PRICE_TRIES - 1):
        assert "tries again" in fire(tmp_path, quotes={}, at=T(10, 31 + 2 * k), remote=r)[0] and not r.sent
    assert "tries again" in fire(tmp_path, quotes={}, at=T(9, 31, 7), remote=r)[0]
    assert saved(tmp_path)["priceTries"] == 1
    fire(tmp_path, quotes={}, at=T(9, 33, 7), remote=r)
    assert "no live price" in fire(tmp_path, quotes={}, at=T(9, 35, 7), remote=r)[0] and "fault" in r.rung[0]["title"]


def test_a_price_from_before_the_open_is_no_order_price():
    et = T(9, 32, 7)
    q = {"MSFT": {"last": 100.0, "src": "ibkr", "at": et.isoformat(), "tickAt": "2026-12-07 09:28:00"}}
    assert sd.order_price(q, "MSFT", et) is None
    q["MSFT"]["tickAt"] = "2026-12-07 09:31:40"
    assert sd.order_price(q, "MSFT", et) == 100.0
    assert sd.order_price({"MSFT": {"last": 100.0, "at": "2026-12-07 09:25"}}, "MSFT", et) is None
    assert sd.order_price({"MSFT": {"last": 100.0, "at": "2026-12-07 09:30"}}, "MSFT", et) == 100.0


def test_an_order_waits_until_a_quarter_to_the_close():
    assert sd.day_valid(T(10, 31)) == T(15, 45)
    assert sd.day_valid(T(15, 40)) == T(16, 0)             # at least 20 minutes, never past the close
    half = datetime(2026, 11, 27, 10, 0, tzinfo=ET)        # the day after Thanksgiving: 13:00 close
    assert sd.day_valid(half) == datetime(2026, 11, 27, 12, 45, tzinfo=ET)


def test_the_order_passes_the_real_risk_check(tmp_path):
    from ibkr_bridge import risk
    plan(tmp_path)
    snapshot(tmp_path, T(10, 30))
    _, b = fire(tmp_path)
    st = AccountState("U1", 30_000, 30_000, 30_000, [])
    lc = LiveConfig(enabled=True, sleeve_enabled=True, account="U1")
    assert risk.check_live(b.proposed[0], st, lc, "swingdesk", 0, T(10).date()) == []
    night = dict(b.proposed[0], overnight=True)
    assert any("night session" in x for x in risk.check_live(night, st, lc, "swingdesk", 0, T(10).date()))


# ---------------------------------------------------------------- the order waits, fills or ends
def ordered(folder, **kw):
    """-> (bridge, remote) with an order that waits for the tap: limit 102.91, stop about 98.8, priced at 102.5."""
    plan(folder)
    snapshot(folder, T(10, 30))
    r = Remote()
    _, b = fire(folder, remote=r)
    sd._set(folder, "P", **kw)
    r.sent.clear()
    return b, r


@pytest.mark.parametrize("last, why", [(98.5, "exit line"), (99.5, "own stop"), (100.0, "daily range")])
def test_a_waiting_order_that_no_longer_fits_is_withdrawn(tmp_path, last, why):
    b, r = ordered(tmp_path)
    assert sd._waiting(b, r, tmp_path, T(11, 5), quote(last, T(11, 5)))
    p = saved(tmp_path)
    assert b.store.rows["o1"]["status"] == "rejected" and p["status"] == "missed" and why in p["why"]
    assert r.sent and not r.rung
    sd._set(tmp_path, "P", status="ordered")
    sd._sync_orders(b, tmp_path, T(11, 6))                                 # the sync never calls it "you skipped it"
    assert saved(tmp_path)["status"] == "missed" and "skipped" not in saved(tmp_path)["why"]


def test_an_old_price_or_the_owners_tap_never_withdraws(tmp_path):
    b, r = ordered(tmp_path)
    old = {"MSFT": {"last": 98, "at": T(10, 40).isoformat()}}
    sd._waiting(b, r, tmp_path, T(11, 5), old)
    assert b.store.rows["o1"]["status"] == "proposed"
    real, reads = b.store.get, []

    def get(pid):                                          # the owner taps between the first read and the lock
        reads.append(pid)
        if len(reads) > 1:
            b.store.rows[pid]["status"] = "approved"
        return real(pid)
    b.store.get = get
    sd._waiting(b, r, tmp_path, T(11, 5), quote(98, T(11, 5)))
    assert b.store.rows["o1"]["status"] == "approved" and saved(tmp_path)["status"] == "ordered"


def test_one_reminder_after_30_minutes(tmp_path):
    b, r = ordered(tmp_path)
    for at in (T(10, 55), T(11, 2), T(11, 40)):
        sd._waiting(b, r, tmp_path, at, quote(102.5, at))
    assert len(r.rung) == 1 and "Still waiting" in r.rung[0]["title"] and r.rung[0]["action"]["id"] == "o1"
    b, r = ordered(tmp_path, orderAt=T(15, 10).isoformat())
    sd._waiting(b, r, tmp_path, T(15, 51), quote(102.5, T(15, 51)))
    assert not r.sent                                                      # its time is over


@pytest.mark.parametrize("status, becomes", [("filled", "open"), ("submitted", "working"), ("rejected", "skipped"),
                                             ("expired", "missed")])
def test_the_plan_follows_its_order(tmp_path, status, becomes):
    b, _ = ordered(tmp_path)
    b.store.rows["o1"]["status"] = status
    sd._sync_orders(b, tmp_path, T(11, 0))
    p = saved(tmp_path)
    assert p["status"] == becomes
    assert (p["worstUsd"] == 0) == (becomes in ("skipped", "missed"))
    if becomes == "open":
        assert p["qty0"] == b.proposed[0]["qty"]


def test_a_part_fill_never_counts_more_than_filled(tmp_path):
    b, _ = ordered(tmp_path)
    b.store.rows["o1"]["status"] = "filled"
    b.store.fills["o1"] = [dict(detail=dict(partial=True, qty=5)), dict(detail=dict(partial=True, qty=10))]
    sd._sync_orders(b, tmp_path, T(11, 0))
    assert saved(tmp_path)["qty0"] == 10
    b, _ = ordered(tmp_path, status="working")
    b.store.rows["o1"]["status"] = "cancelled"
    sd._sync_orders(b, tmp_path, T(16, 2))
    assert saved(tmp_path)["status"] == "working"                          # wait for a list newer than the order
    snapshot(tmp_path, T(16, 1), 500)                                      # the owner bought more meanwhile
    sd._sync_orders(b, tmp_path, T(16, 2))
    assert saved(tmp_path)["status"] == "open" and saved(tmp_path)["qty0"] == b.proposed[0]["qty"]


@pytest.mark.parametrize("made, valid", [(T(10, 31), T(15, 45)), (T(15, 31, 3), T(10, 50))])
def test_a_plan_whose_order_job_died_finds_its_order(tmp_path, made, valid):
    """An order of an earlier day is not revived: it ends now."""
    b, _ = ordered(tmp_path, status="proposing", oid=None, proposingAt=made.isoformat())
    b.store.rows["o1"]["created_at"] = made.isoformat()
    sd._recover(b, tmp_path, saved(tmp_path), T(10, 50))
    assert saved(tmp_path)["oid"] == "o1" and b.store.expiry["o1"] == valid
    b.store.rows.clear()
    sd._recover(b, tmp_path, dict(saved(tmp_path)), T(10, 50))
    sd._set(tmp_path, "P", status="proposing")
    sd._recover(b, tmp_path, saved(tmp_path), T(10, 50))
    assert saved(tmp_path)["status"] == "no_order"


# ---------------------------------------------------------------- the exits
def test_exit_steps():
    p = dict(wrongIf=dict(level=99), stopNow=None)
    assert sd.exit_step(p, 30, 98, False) is None                          # only the close counts
    assert sd.exit_step(p, 30, 98, True)["kind"] == "wrong" and sd.exit_step(p, 30, 99, True) is None
    assert sd.exit_step(dict(p, closeAsked="x"), 30, 105, False)["kind"] == "close"
    assert sd.exit_step(dict(p, raiseTo=101), 30, 105, False) == dict(kind="stop", level=101, why="the desk raised it")
    assert sd.exit_step(dict(p, raiseTo=104.5), 30, 105, False) is None    # too near to the price
    assert sd.exit_step(dict(p, raiseTo=101, stopNow=101), 30, 105, False) is None
    assert sd.exit_step(p, 0, 98, True) is None


def test_the_exit_line_follows_the_strategy_and_never_falls(tmp_path):
    open_plan(tmp_path)
    higher = flat(30, 110, 110)                                            # lowest price of 10 days: 109
    sd.raise_exits(tmp_path, {"MSFT": higher}, T(16, 45))
    assert saved(tmp_path)["wrongIf"]["level"] == 109
    sd.raise_exits(tmp_path, {"MSFT": flat(30, 90, 90)}, T(16, 45, 7))
    assert saved(tmp_path)["wrongIf"]["level"] == 109


def test_a_position_list_from_before_the_fill_never_closes_the_plan(tmp_path):
    open_plan(tmp_path)
    b = Bridge(tmp_path)
    for listed, now, status in ((T(10, 38), T(10, 42), "open"), (T(10, 45), T(10, 46), "closed")):
        snapshot(tmp_path, listed)
        sd.manage(b, None, tmp_path, now, False, quote(103, now))
        assert saved(tmp_path)["status"] == status


@pytest.mark.parametrize("ref, field, value", [("buy1", "cancel_stops_of", "buy1"), ("restored", "keep_qty", 50)])
def test_an_exit_sells_only_the_shares_of_the_plan(tmp_path, ref, field, value):
    """The owner's own 50 shares keep a stop, also when the plan's stop was placed again under another reference."""
    open_plan(tmp_path, heldBefore=50)
    snapshot(tmp_path, T(15, 50), 80, [dict(symbol="MSFT", action="SELL", type="STP LMT", qty=30, ref=ref)])
    b = Bridge(tmp_path)
    sd.manage(b, None, tmp_path, T(15, 52), True, quote(98, T(15, 52)))
    (it,) = b.proposed
    assert it["qty"] == 30 and it[field] == value and "cancel_stops" not in it and it["meta"]["rule"] == "plan_wrong"


def test_a_sale_counts_only_when_it_fills(tmp_path):
    open_plan(tmp_path)
    b = Bridge(tmp_path)

    def turn(at, shares=30):
        snapshot(tmp_path, at - timedelta(minutes=1), shares)
        sd.manage(b, None, tmp_path, at, True, quote(98, at))
        return saved(tmp_path)
    p = turn(T(15, 52))
    assert len(b.proposed) == 1 and p["status"] == "open" and not p["sold"]
    turn(T(15, 54))
    assert len(b.proposed) == 1                                            # still waiting: nothing new
    b.store.rows["o1"]["status"] = "expired"
    sd._set(tmp_path, "P", exitPending=T(15, 0).isoformat())
    turn(T(15, 56))
    assert len(b.proposed) == 2
    b.store.rows["o2"]["status"] = "filled"
    p = turn(T(15, 58), shares=0)
    assert p["status"] == "closed" and p["sold"] == 30


def test_a_waiting_sale_makes_room_for_the_exit_under_the_line_and_a_working_one_does_not(tmp_path):
    open_plan(tmp_path, closeAsked="the reason is gone")
    b = Bridge(tmp_path)

    def turn(at, last, closing):
        snapshot(tmp_path, at - timedelta(minutes=1), 30)
        sd._set(tmp_path, "P", exitPending=None)
        sd.manage(b, None, tmp_path, at, closing, quote(last, at))
    turn(T(11, 0), 104, False)
    turn(T(11, 30), 104, False)
    assert len(b.proposed) == 1 and b.proposed[0]["meta"]["rule"] == "plan_desk"
    turn(T(15, 52), 98, True)
    assert b.store.rows["o1"]["status"] == "rejected" and b.proposed[1]["meta"]["rule"] == "plan_wrong"
    b.store.rows["o2"]["status"] = "submitted"
    turn(T(15, 56), 97, True)
    assert len(b.proposed) == 2 and b.store.rows["o2"]["status"] == "submitted"


def test_a_raised_stop_waits_after_a_refusal_and_skips_names_the_owner_holds_too(tmp_path, monkeypatch):
    from ibkr_bridge import stopmove
    calls = []
    monkeypatch.setattr(stopmove, "raise_stop", lambda *a, **k: calls.append(a[2]) or (False, "room"))
    open_plan(tmp_path, raiseTo=101)

    def turn(at, shares=30):
        snapshot(tmp_path, at - timedelta(minutes=1), shares)
        sd.manage(Bridge(tmp_path), None, tmp_path, at, False, quote(105, at))
        return len(calls)
    assert [turn(T(11, 0)), turn(T(11, 1)), turn(T(11, 16))] == [1, 1, 2]
    assert turn(T(11, 40), shares=70) == 2                                 # the owner bought 40 after the plan
    sd._set(tmp_path, "P", heldBefore=20)
    assert turn(T(12, 0), shares=50) == 2


def test_the_window_before_the_close():
    at = lambda h, m: datetime(2026, 1, 1, h, m).time()
    assert sd.daily_window(T(12)) == (at(15, 50), at(15, 58))
    assert sd.daily_window(datetime(2026, 11, 27, 12, 0, tzinfo=ET)) == (at(12, 50), at(12, 58))


def test_other_stop_rules_leave_the_plans_shares_alone(tmp_path):
    open_plan(tmp_path)
    store = NS(db=sqlite3.connect(str(tmp_path / "bridge.db")))
    assert sd.own_symbols(store, T(11)) == set()                           # no fresh list: nothing is skipped
    snapshot(tmp_path, T(11), 30)
    assert sd.own_symbols(store, T(11, 2)) == {"MSFT"}
    snapshot(tmp_path, T(12), 50)                                          # the owner bought 20 more
    assert sd.own_symbols(store, T(12, 2)) == set()
    snapshot(tmp_path, T(13), 30)
    sd._set(tmp_path, "P", heldBefore=10)                                  # the plan bought into the owner's shares
    assert sd.own_symbols(store, T(13, 2)) == set()
    sd._set(tmp_path, "P", heldBefore=0)
    sysctl.set_switch(tmp_path, "swingdesk", False, by="Owner (app)")
    assert sd.own_symbols(store, T(13, 2)) == set()


def test_other_modules_know_the_exits_of_a_plan():
    from ibkr_bridge.autojudge import EMERGENCY_RULES
    assert {"plan_wrong", "plan_trail"} <= EMERGENCY_RULES and "plan_desk" not in EMERGENCY_RULES


# ---------------------------------------------------------------- prices
def test_prices_are_read_once_in_a_few_seconds_and_keep_every_name(tmp_path, monkeypatch):
    n = []
    monkeypatch.setattr(ai, "quotes", lambda syms: n.append(list(syms)) or {s: {"last": 1.0} for s in syms})
    t0 = T(15, 51)
    for i in range(8):
        sd._quotes(tmp_path, ["AAPL"] if i % 2 else ["MSFT"], t0 + timedelta(seconds=i))
    assert len(n) == 2 and set(n[1]) == {"AAPL", "MSFT"}
    sd._quotes(tmp_path, ["MSFT"], t0 + timedelta(seconds=40))
    assert len(n) == 3


def test_every_plan_gets_a_price_not_only_the_first_twelve(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(ai, "quotes", lambda names: asked.append(names) or {s: {"last": 10.0} for s in list(names)[:12]})
    names = [f"S{k:02d}" for k in range(20)]
    assert set(names) <= set(sd._quotes(tmp_path, names, T(15, 52))) and max(len(a) for a in asked) <= 10


def test_a_stream_line_without_a_trade_is_no_price(tmp_path, monkeypatch):
    et = T(15, 52)
    line = lambda last, **k: {"last": last, "src": "ibkr", "at": et.isoformat(), **k}
    q = {"A": line(100.0, lastIsPrevClose=True), "B": line(101.0, tickAt="2026-12-04 13:05:00"),
         "C": line(102.0, tickAt="2026-12-04 15:51:30")}
    assert [sd.fresh_last(q, s, et) for s in "ABC"] == [None, None, 102.0]
    monkeypatch.setattr(ai, "quotes", lambda names: {s: q[s] for s in names if s in q})
    monkeypatch.setattr(ai, "yahoo_quote", lambda s, yf=None: {"last": 99.0, "at": "2026-12-04 15:50"})
    got = sd._quotes(tmp_path, list("ABC"), et)
    assert [got[s]["last"] for s in "ABC"] == [99.0, 99.0, 102.0]


def test_quotes_pass_the_time_of_the_stream_line_through(monkeypatch):
    from ibkr_bridge import stream
    monkeypatch.setattr(stream, "read", lambda *a, **k: {"ABC": {"last": 5.0, "prevClose": 4.0, "at": "x", "src": "ibkr",
                                                                "tickAt": "2026-10-21 13:05:00", "lastIsPrevClose": True}})
    got = ai.quotes(["ABC"])["ABC"]
    assert got["tickAt"] == "2026-10-21 13:05:00" and got["lastIsPrevClose"] is True and "bid" in got


# ---------------------------------------------------------------- grading
def days(*rows):
    """The history of a stock: BARS, then these (high, low, close) sessions from Friday 4 December."""
    names = ["2026-12-04", "2026-12-07", "2026-12-08"]
    return [("2026-01-01", *x) for x in zip(BARS.high, BARS.low, BARS.close)] + [(d, *x) for d, x in zip(names, rows)]


@pytest.mark.parametrize("rows, outcome, r", [
    ([(103, 101, 102), (103, 97, 102)], "stop", -1),
    ([(103, 101, 102), (103, 98.5, 98.5)], "exit", (98.5 - 102) / (2 * SETUP.daily_range)),
    ([(103, 101, 102), (110, 102, 109)], "open", 7 / (2 * SETUP.daily_range))])
def test_a_plan_is_graded_in_multiples_of_its_risk(tmp_path, rows, outcome, r):
    plan(tmp_path)
    sd._set(tmp_path, "P", status="skipped")                               # not taken, still graded
    sd.grade_job(cfg(tmp_path), None, now=T(16, 46, 8), bars_fn=lambda names: {"MSFT": days(*rows)})
    rec = json.loads((tmp_path / "swingdesk" / "record.json").read_text())
    g = rec["graded"]["P"]
    assert g["outcome"] == outcome and g["r"] == pytest.approx(r, abs=0.01) and g["status"] == "skipped"
    assert bool(sd.record(tmp_path)) == (outcome != "open")
    if outcome == "stop":
        assert sd.record_line(tmp_path) == "Finished plans, taken or not: B: 1 plans, 0 gained, mean -1.00 times the risk"


def test_the_grade_uses_an_exit_line_that_rises_with_the_price():
    up = [(100 + 2 * i, 98 + 2 * i, 99 + 2 * i) for i in range(1, 16)]
    rows = [(f"d{i:02d}", *x) for i, x in enumerate([*up, (130, 108, 109)])]
    bars = strategy.Bars(*(old + tuple(x[k] for x in rows) for k, old in ((1, BARS.high), (2, BARS.low), (3, BARS.close))))
    p = dict(entry=dict(level=102), range=SETUP.daily_range, wrongIf=dict(level=99))
    assert sd.grade_one(p, rows[2:], bars, len(BARS) + 2)["outcome"] == "exit"
