"""Positions executor: one owner and one exit per holding, automatic fixes for the dangers on the board."""
import json
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from ibkr_bridge import executor
from ibkr_bridge.broker import FakeBroker
from ibkr_bridge.config import Config, LiveConfig
from ibkr_bridge.models import AccountState, Position
from ibkr_bridge.service import Bridge
from ibkr_bridge.store import Store

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 6, 11, 0, tzinfo=ET).astimezone(timezone.utc)


def bridge(tmp_path, pos=None):
    cfg = Config(state_dir=str(tmp_path))
    cfg.live = LiveConfig(enabled=True, account="U7654321", sleeve_enabled=True)
    real = FakeBroker(AccountState("U7654321", 20_000, 10_000, 10_000,
                                   pos or [Position("CAT", "STK", 10, 95, 100)]), live=True)
    return Bridge(cfg, Store(tmp_path / "t.db"), lambda ro: real, lambda ro, acct=None: real), real


def sell(rule, qty=5, **meta):
    return dict(type="stock_sell", symbol="CAT", qty=qty, limit=99, account="live", purpose="sleeve",
                meta={"rule": rule, **meta})


def test_priorities():
    assert executor.priority(sell("sell_now")) == executor.P0
    assert executor.priority(sell("crash")) == executor.P1
    assert executor.priority(sell("swing_exit")) == executor.P2
    assert executor.priority(sell(None, claude_decided=True)) == executor.P2
    assert executor.priority(sell("overnight_trim")) == executor.P3


def test_one_exit_per_holding_higher_priority_wins(tmp_path):
    b, _ = bridge(tmp_path)
    p1 = b.propose(sell("guard"), now=NOW)
    assert p1["status"] == "proposed"
    p2 = b.propose(sell("crash"), now=NOW)                          # emergency replaces the opinion
    assert p2["status"] == "proposed" and b.store.get(p1["id"])["status"] == "rejected"
    assert "replaced" in b.store.get(p1["id"])["message"]
    p3 = b.propose(sell("swing_exit"), now=NOW)                  # a lower one doesn't go in on top
    assert p3["status"] == "rejected" and "one exit per holding" in p3["message"]


def test_room_blocks_opinion_sells_on_fresh_buys(tmp_path):
    b, _ = bridge(tmp_path)
    (tmp_path / "journal").mkdir()
    (tmp_path / "journal" / "fills.json").write_text(json.dumps({"x": dict(
        sym="CAT", t=datetime(2026, 11, 6, 10, 2, tzinfo=ET).isoformat(), side="BOT", qty=10, px=100.0,
        book="real", sec="STK", ref="")}))
    p = b.propose(sell("overnight_trim"), now=NOW)
    assert p["status"] == "rejected" and "first 2 sessions" in p["message"]
    q = b.propose(sell(None, claude_decided=True), now=NOW)         # Claude's call still can
    assert q["status"] == "proposed"


def _snap(tmp_path, positions, orders, at=None):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        at=(at or datetime.now(timezone.utc)).isoformat(), all_positions=positions, open_orders=orders)))


def test_autofix_restores_a_missing_stop_after_two_looks(tmp_path, monkeypatch):
    b, _ = bridge(tmp_path, [Position("MSFT", "STK", 10, 100.0, 101.0)])
    _snap(tmp_path, [dict(symbol="MSFT", sec_type="STK", qty=10, avg_cost=100.0, market_price=101.0, account="U7654321")],
          [dict(order_id=101, symbol="MSFT", action="BUY", type="LMT", qty=5, sec_type="STK"),
           dict(order_id=102, symbol="MSFT", action="SELL", type="STP", stop=90.0, qty=5, parent=101,
                sec_type="STK")])
    monkeypatch.setattr("ibkr_bridge.room.entry_intent",
                        lambda store, sym: {"stop": 90.0, "meta": {"strategy": "reentry"}})
    now = datetime.now(timezone.utc)
    assert executor.cycle(b, None, now, log=lambda *a: None, force=True) == []      # first look: only noted
    st = json.loads((tmp_path / "executor.json").read_text())
    st["seen"] = {k: v - 200 for k, v in st["seen"].items()}
    (tmp_path / "executor.json").write_text(json.dumps(st))
    lines = executor.cycle(b, None, now, log=lambda *a: None, force=True)
    assert lines and "90.00" in lines[0]
    stops = [p for p in b.store.list(statuses=("proposed",)) if p["intent"]["type"] == "stock_stop"]
    assert len(stops) == 1 and stops[0]["intent"]["qty"] == 10 and stops[0]["intent"]["meta"]["rule"] == "executor_restore"


def test_autofix_never_acts_on_a_stale_snapshot(tmp_path):
    b, _ = bridge(tmp_path)
    _snap(tmp_path, [dict(symbol="CAT", sec_type="STK", qty=10, avg_cost=95, account="U7654321")], [],
          at=datetime(2026, 11, 6, 9, 0, tzinfo=timezone.utc))
    assert executor.cycle(b, None, datetime.now(timezone.utc), log=lambda *a: None, force=True) == []


def test_plan_stop_hands_off_when_price_is_through(tmp_path, monkeypatch):
    monkeypatch.setattr("ibkr_bridge.room.entry_intent", lambda store, sym: {"stop": 60.0})
    lvl, why = executor._plan_stop(tmp_path, None, "XYZ", 70.0, 61.0)
    assert lvl is None and "Claude decides" in why
    lvl, why = executor._plan_stop(tmp_path, None, "XYZ", 70.0, 75.0)
    assert lvl == 60.0 and "bought with" in why


# ---- one owner per holding — the owner's holdings get only a disaster stop
def _fills(tmp_path, rows):
    (tmp_path / "journal").mkdir(exist_ok=True)
    (tmp_path / "journal" / "fills.json").write_text(json.dumps({f"f{i}": r for i, r in enumerate(rows)}))
    from ibkr_bridge import handsoff
    handsoff._FILLS.clear()


def _buy(sym, t, ref, qty=10, px=100.0, sec="STK"):
    return dict(sym=sym, t=t.astimezone(timezone.utc).isoformat(), side="BOT", qty=qty, px=px, book="real", sec=sec,
                ref=ref)


def test_whoever_bought_last_owns_the_holding(tmp_path):
    from ibkr_bridge import handsoff
    b, _ = bridge(tmp_path)
    sysbuy = b.store.add(dict(type="stock_buy", symbol="MSFT", qty=10, limit=100.0, account="live",
                              meta={"strategy": "swingdesk"}), [], NOW)
    b.store.set_status(sysbuy["id"], "filled", "test")
    handsoff.set_mine(tmp_path, True, by="Owner (test)")
    _fills(tmp_path, [_buy("MSFT", datetime(2026, 11, 3, 10, 0, tzinfo=ET), sysbuy["id"])])
    assert handsoff.last_buyer(tmp_path, b.store, "MSFT") == "system"
    assert not handsoff.opened_by_owner(b.store, "MSFT", tmp_path)
    assert handsoff.active(tmp_path, "MSFT", b.store) is None                            # the system's: it manages it
    _fills(tmp_path, [_buy("MSFT", datetime(2026, 11, 3, 10, 0, tzinfo=ET), sysbuy["id"]),
                      _buy("MSFT", datetime(2026, 11, 25, 9, 38, tzinfo=ET), None)])   # the owner's add in the IBKR app
    assert handsoff.last_buyer(tmp_path, b.store, "MSFT") == "owner"
    assert handsoff.is_owner(tmp_path, "MSFT", b.store) and handsoff.active(tmp_path, "MSFT", b.store)
    assert not handsoff.opened_by_owner(b.store, "MSFT")                                   # the store alone says system
    assert handsoff.last_buyer(tmp_path, b.store, "CAT") is None                      # no fills: the store decides


def test_the_owners_holding_gets_only_a_disaster_stop(tmp_path):
    from ibkr_bridge import handsoff
    b, _ = bridge(tmp_path, [Position("LIN", "STK", 10, 100.0, 104.0)])
    handsoff.set_mine(tmp_path, True, by="Owner (test)")
    _fills(tmp_path, [_buy("LIN", datetime(2026, 12, 1, 10, 0, tzinfo=ET), None, qty=10, px=100.0)])
    (tmp_path / "stopaudit").mkdir()
    _snap(tmp_path, [dict(symbol="LIN", sec_type="STK", qty=10, avg_cost=100.0, market_price=104.0,
                          account="U7654321")], [])
    import ibkr_bridge.heat as heat
    orig = heat.atrs
    heat.atrs = lambda state: {"LIN": 0.04}                                            # 4% a day
    try:
        now = datetime.now(timezone.utc)
        executor.cycle(b, None, now, log=lambda *a: None, force=True)
        st = json.loads((tmp_path / "executor.json").read_text())
        st["seen"] = {k: v - 200 for k, v in st["seen"].items()}
        (tmp_path / "executor.json").write_text(json.dumps(st))
        executor.cycle(b, None, now, log=lambda *a: None, force=True)
    finally:
        heat.atrs = orig
    stops = [p for p in b.store.list(statuses=("proposed", "submitted", "filled", "approved"))
             if p["intent"]["type"] == "stock_stop"]
    assert len(stops) == 1, [p["message"] for p in b.store.list()]
    it = stops[0]["intent"]
    assert it["meta"]["rule"] == "own_disaster" and it["stop"] == 88.0                # 100 x (1 - 3 x 4%)
    assert handsoff.exempt(it)                                                           # this rule passes hands-off


def test_the_owners_disaster_stop_is_capped_at_15_percent_and_never_at_the_price(tmp_path):
    import ibkr_bridge.heat as heat
    orig = heat.atrs
    heat.atrs = lambda state: {"NEM": 0.09}                                            # a 9%-a-day stock
    try:
        assert executor._own_disaster(tmp_path, "NEM", 50.0, 60.0)[0] == 42.5          # 15% cap, not 27%
        lvl, why = executor._own_disaster(tmp_path, "NEM", 50.0, 44.0)                  # already near the line
        assert lvl is None and "you decide" in why
    finally:
        heat.atrs = orig


def test_a_holding_marked_hands_off_gets_no_stop_at_all(tmp_path):
    from ibkr_bridge import handsoff
    b, _ = bridge(tmp_path, [Position("LIN", "STK", 10, 100.0, 104.0)])
    handsoff.set_symbol(tmp_path, "LIN", True, by="Owner (test)")
    _snap(tmp_path, [dict(symbol="LIN", sec_type="STK", qty=10, avg_cost=100.0, market_price=104.0,
                          account="U7654321")], [])
    now = datetime.now(timezone.utc)
    executor.cycle(b, None, now, log=lambda *a: None, force=True)
    st = json.loads((tmp_path / "executor.json").read_text())
    st["seen"] = {k: v - 200 for k, v in st["seen"].items()}
    (tmp_path / "executor.json").write_text(json.dumps(st))
    executor.cycle(b, None, now, log=lambda *a: None, force=True)
    assert not [p for p in b.store.list() if p["intent"]["type"] == "stock_stop"]


def test_the_owners_add_in_the_app_rings_once(tmp_path):
    from ibkr_bridge import handsoff
    b, _ = bridge(tmp_path)
    handsoff.set_mine(tmp_path, True, by="Owner (test)")
    sysbuy = b.store.add(dict(type="stock_buy", symbol="UNH", qty=10, limit=100.0, account="live",
                              meta={"strategy": "claude"}), [], NOW)
    _fills(tmp_path, [_buy("UNH", datetime(2026, 11, 20, 10, 0, tzinfo=ET), sysbuy["id"])])
    assert handsoff.transfers(tmp_path, b.store, ["UNH"]) == []                          # first pass records
    assert handsoff.transfers(tmp_path, b.store, ["UNH"]) == []
    _fills(tmp_path, [_buy("UNH", datetime(2026, 11, 20, 10, 0, tzinfo=ET), sysbuy["id"]),
                      _buy("UNH", datetime(2026, 11, 25, 9, 40, tzinfo=ET), None)])
    assert handsoff.transfers(tmp_path, b.store, ["UNH"]) == ["UNH"]
    assert handsoff.transfers(tmp_path, b.store, ["UNH"]) == []                          # once


def test_the_crash_protocol_still_acts_on_the_owners_holdings(tmp_path):
    from ibkr_bridge import handsoff
    handsoff.set_mine(tmp_path, True, by="Owner (test)")
    it = dict(type="stock_sell", symbol="MSFT", qty=1, limit=100.0, account="live", meta={"rule": "crash"})
    assert handsoff.exempt(it) and handsoff.violation(tmp_path, it, None) is None
    assert handsoff.violation(tmp_path, dict(it, meta={"rule": "swing_exit"}), None)      # any other exit is refused
    assert handsoff.symbol_off(tmp_path, "MSFT") is None


# ---- the weekly cap on new system positions (LiveConfig.max_new_week)
def test_weekly_cap_counts_system_positions_not_the_owners(tmp_path):
    b, _ = bridge(tmp_path)
    mon = datetime(2026, 12, 14, 10, 0, tzinfo=ET)          # a Monday

    def placed(sym, when, **meta):
        p = b.store.add(dict(type="stock_buy", symbol=sym, qty=1, limit=50.0, account="live", purpose="sleeve",
                             meta=meta), [], when.astimezone(timezone.utc))
        b.store.set_status(p["id"], "submitted", "test", now=when.astimezone(timezone.utc))
    placed("AAA", mon, strategy="swingdesk")
    placed("BBB", mon.replace(day=15), strategy="claude", claude_decided=True)
    placed("BBB", mon.replace(day=15), strategy="claude", claude_decided=True)   # same name = one position
    placed("CCC", mon.replace(day=16), strategy="reentry", reentry=True)
    placed("DDD", mon, strategy="ask", asked=True)                              # the owner's ask: not counted
    placed("EEE", mon.replace(day=11), strategy="swingdesk")                    # last week: not counted
    thu = mon.replace(day=17).astimezone(timezone.utc)
    assert b._live_new_week(thu) == 3
    nxt = datetime(2026, 12, 21, 10, 0, tzinfo=ET).astimezone(timezone.utc)
    assert b._live_new_week(nxt) == 0


def test_weekly_cap_refuses_the_fourth_system_name_but_not_the_owners_ask():
    from datetime import date as _d
    from ibkr_bridge import risk
    from ibkr_bridge.config import LiveConfig
    lc = LiveConfig(enabled=True, sleeve_enabled=True, account="U1", strategies=["swingdesk", "ask"])
    st = AccountState("U1", 20000, 20000, 20000, [])
    it = dict(type="stock_buy", symbol="FFF", qty=2, limit=50.0, stop=46.0, account="live", purpose="sleeve",
              meta={"strategy": "swingdesk"})
    assert not any("this week" in x for x in risk.check_live(it, st, lc, "swingdesk", 2, _d(2026, 12, 17)))
    v = risk.check_live(it, st, lc, "swingdesk", 3, _d(2026, 12, 17))
    assert any("3 new system positions this week (max 3)" in x for x in v)
    from ibkr_bridge import overlimit
    soft, hard = overlimit.split([x for x in v if "this week" in x])
    assert soft and not hard                                                  # the owner's tap can still send it
    it["meta"] = {"strategy": "ask", "asked": True}
    assert not any("this week" in x for x in risk.check_live(it, st, lc, "ask", 9, _d(2026, 12, 17)))


def test_the_bridge_holds_the_fourth_system_name_of_the_week_for_the_owners_tap(tmp_path):
    b, _ = bridge(tmp_path)
    mon = datetime(2026, 12, 14, 10, 0, tzinfo=ET).astimezone(timezone.utc)
    for sym in ("AAA", "BBB", "CCC"):
        p = b.store.add(dict(type="stock_buy", symbol=sym, qty=1, limit=50.0, account="live", purpose="sleeve",
                             meta={"strategy": "claude"}), [], mon)
        b.store.set_status(p["id"], "submitted", "test", now=mon)
    thu = datetime(2026, 12, 17, 11, 0, tzinfo=ET).astimezone(timezone.utc)
    p = b.propose(dict(type="stock_buy", symbol="FFF", qty=2, limit=40.0, stop=37.0, account="live",
                       purpose="sleeve", rationale="t", meta={"strategy": "claude"}), now=thu)
    said = (p.get("message") or "") + " ".join((p["intent"].get("meta") or {}).get("over_limit") or [])
    assert "3 new system positions this week" in said, p


def test_restored_stop_without_a_plan_is_three_daily_moves(tmp_path, monkeypatch):
    # no entry stop and no stop-check row -> cost - 3 daily moves, at most 15%, no minimum
    monkeypatch.setattr("ibkr_bridge.room.entry_intent", lambda store, sym: {})
    monkeypatch.setattr("ibkr_bridge.heat.atrs", lambda state: {"XYZ": 0.015, "ABC": 0.06})
    assert executor._plan_stop(tmp_path, None, "XYZ", 100.0, 110.0) == (95.5, "cost − 3 daily moves (max 15%)")
    assert executor._plan_stop(tmp_path, None, "ABC", 100.0, 130.0)[0] == 85.0


# ---- who owns the shares
def test_option_fills_never_decide_who_owns_the_shares(tmp_path):
    from ibkr_bridge import handsoff
    b, _ = bridge(tmp_path)
    handsoff.set_mine(tmp_path, True, by="Owner (test)")
    call = b.store.add(dict(type="option_buy", symbol="MSFT", qty=1, limit=5.0, account="live",
                            meta={"strategy": "swingdesk"}), [], NOW)
    _fills(tmp_path, [_buy("MSFT", datetime(2026, 11, 3, 10, 0, tzinfo=ET), None, qty=10),          # the owner's shares
                      _buy("MSFT", datetime(2026, 11, 20, 10, 0, tzinfo=ET), call["id"], qty=1, sec="OPT")])
    assert handsoff.last_buyer(tmp_path, b.store, "MSFT") == "owner"           # case A: a system call doesn't take them
    sysbuy = b.store.add(dict(type="stock_buy", symbol="UNH", qty=10, limit=100.0, account="live",
                              meta={"strategy": "swingdesk"}), [], NOW)
    _fills(tmp_path, [_buy("UNH", datetime(2026, 11, 3, 10, 0, tzinfo=ET), sysbuy["id"]),
                      _buy("UNH", datetime(2026, 11, 20, 10, 0, tzinfo=ET), None, qty=1, sec="OPT")])
    assert handsoff.last_buyer(tmp_path, b.store, "UNH") == "system"         # case B: the owner's call doesn't take them
    assert handsoff.transfers(tmp_path, b.store, ["UNH"]) == [] and handsoff.transfers(tmp_path, b.store, ["UNH"]) == []


def test_a_half_written_fills_file_keeps_the_last_good_owner(tmp_path):
    import os
    from ibkr_bridge import handsoff
    b, _ = bridge(tmp_path)
    _fills(tmp_path, [_buy("MSFT", datetime(2026, 11, 3, 10, 0, tzinfo=ET), None)])
    assert handsoff.last_buyer(tmp_path, b.store, "MSFT") == "owner"
    f = tmp_path / "journal" / "fills.json"
    f.write_text('{"x": {"sym": "NV')                                        # mid-write
    os.utime(f, (time.time() + 5, time.time() + 5))
    assert handsoff.last_buyer(tmp_path, b.store, "MSFT") == "owner"


def test_the_owners_disaster_stop_is_an_emergency_and_counts_toward_the_daily_tries():
    from ibkr_bridge import autojudge
    assert "own_disaster" in autojudge.EMERGENCY_RULES and "own_disaster" in executor.RESTORE_RULES


def test_questions_about_the_owners_holding_go_to_the_owner_not_claude(tmp_path):
    from ibkr_bridge import handsoff
    b, _ = bridge(tmp_path, [Position("LIN", "STK", 10, 100.0, 104.0)])
    handsoff.set_mine(tmp_path, True, by="Owner (test)")
    _fills(tmp_path, [_buy("LIN", datetime(2026, 12, 1, 10, 0, tzinfo=ET), None, qty=10, px=100.0)])
    _snap(tmp_path, [dict(symbol="LIN", sec_type="STK", qty=10, avg_cost=100.0, market_price=104.0,
                          account="U7654321")],
          [dict(order_id=101, symbol="LIN", action="SELL", type="LMT", qty=10, sec_type="STK", account="U7654321")])
    sent = []
    rm = type("R", (), {"alert": lambda self, *a, **k: sent.append((a, k))})()
    now = datetime.now(timezone.utc)
    executor.cycle(b, rm, now, log=lambda *a: None, force=True)
    st = json.loads((tmp_path / "executor.json").read_text())
    st["seen"] = {k: v - 200 for k, v in st["seen"].items()}
    (tmp_path / "executor.json").write_text(json.dumps(st))
    executor.cycle(b, rm, now, log=lambda *a: None, force=True)
    mine = [a for a, k in sent if "sell order for 10 is working" in a[1]]
    assert mine and mine[0][0] == "Your LIN has no stop" and all(k.get("route") is False
                                                                   for a, k in sent if a[1] == mine[0][1])


def test_the_weekly_cap_never_counts_a_name_twice_or_one_already_held(tmp_path):
    from datetime import date as _d
    from ibkr_bridge import risk
    lc = LiveConfig(enabled=True, sleeve_enabled=True, account="U1", strategies=["swingdesk"])
    st = AccountState("U1", 20000, 20000, 20000, [Position("KO", "STK", 10, 60.0, 61.0)])
    it = dict(type="stock_buy", symbol="EEE", qty=2, limit=50.0, stop=46.0, account="live", purpose="sleeve",
              meta={"strategy": "swingdesk"})
    week = {"AAA", "BBB", "EEE"}
    assert not any("this week" in x for x in risk.check_live(it, st, lc, "swingdesk", 3, _d(2026, 12, 17),
                                                                    week_syms=week))      # more of EEE
    ko = dict(it, symbol="KO", limit=61.0, stop=58.0)
    assert not any("this week" in x for x in risk.check_live(ko, st, lc, "swingdesk", 3, _d(2026, 12, 17),
                                                                    week_syms=week))      # an add to a holding
    new = dict(it, symbol="FFF")
    assert any("this week" in x for x in risk.check_live(new, st, lc, "swingdesk", 3, _d(2026, 12, 17),
                                                                week_syms=week))


def test_a_sunday_night_buy_belongs_to_the_new_week(tmp_path):
    b, _ = bridge(tmp_path)
    sun = datetime(2026, 12, 13, 21, 5, tzinfo=ET).astimezone(timezone.utc)
    p = b.store.add(dict(type="stock_buy", symbol="AAA", qty=1, limit=50.0, account="live", purpose="sleeve",
                         meta={"strategy": "swingdesk"}), [], sun)
    b.store.set_status(p["id"], "submitted", "test", now=sun)
    assert b._live_new_week(datetime(2026, 12, 14, 10, 0, tzinfo=ET).astimezone(timezone.utc)) == 1
    assert b._live_new_week(datetime(2026, 12, 11, 15, 0, tzinfo=ET).astimezone(timezone.utc)) == 0
    assert b._live_new_week(sun) == 1                                           # judged in the new week too


# ---- system option plans on a stock the owner has held
def test_the_systems_option_plan_keeps_its_exits_on_a_stock_the_owner_once_held(tmp_path):
    from ibkr_bridge import handsoff
    b, _ = bridge(tmp_path)
    handsoff.set_mine(tmp_path, True, by="Owner (test)")
    _fills(tmp_path, [_buy("MSFT", datetime(2026, 10, 25, 10, 0, tzinfo=ET), None, qty=5)])     # the owner's shares
    it = dict(type="option_close", symbol="MSFT", qty=1, limit=5.0, expiry="20261218", strike=200.0, right="C",
              account="live", meta={"rule": "assignment_risk", "system_plan": True})
    assert handsoff.violation(tmp_path, it, b.store) is None
    assert handsoff.violation(tmp_path, dict(it, meta={"rule": "assignment_risk"}), b.store)  # not the system's plan
    handsoff.set_symbol(tmp_path, "MSFT", True, by="Owner (test)")
    assert handsoff.violation(tmp_path, it, b.store)                                           # an explicit hands-off wins


def test_a_fraction_or_an_option_on_the_name_is_not_a_held_position_for_the_weekly_cap():
    from datetime import date as _d
    from ibkr_bridge import risk
    lc = LiveConfig(enabled=True, sleeve_enabled=True, account="U1", strategies=["swingdesk"])
    it = dict(type="stock_buy", symbol="NEE", qty=2, limit=50.0, stop=46.0, account="live", purpose="sleeve",
              meta={"strategy": "swingdesk"})
    for pos in (Position("NEE", "STK", 0.5, 100.0, 101.0), Position("NEE", "OPT", 1, 2.5, 3.0, "20261218", 100.0, "C")):
        st = AccountState("U1", 20000, 20000, 20000, [pos])
        assert any("this week" in x for x in risk.check_live(it, st, lc, "swingdesk", 3, _d(2026, 12, 17),
                                                                    week_syms=set())), pos


def test_an_add_to_shares_held_before_monday_uses_no_weekly_slot(tmp_path):
    b, _ = bridge(tmp_path)
    _fills(tmp_path, [_buy("KO", datetime(2026, 12, 2, 10, 0, tzinfo=ET), None, qty=10)])
    mon = datetime(2026, 12, 14, 10, 0, tzinfo=ET).astimezone(timezone.utc)
    for sym in ("KO", "AAA"):
        p = b.store.add(dict(type="stock_buy", symbol=sym, qty=1, limit=50.0, account="live", purpose="sleeve",
                             meta={"strategy": "swingdesk"}), [], mon)
        b.store.set_status(p["id"], "submitted", "test", now=mon)
    assert b._live_new_week_syms(mon) == {"AAA"}


def test_a_waiting_stop_question_on_the_owners_holding_goes_to_the_owner():
    import inspect
    src = inspect.getsource(executor.cycle)
    assert "(tell if owner_w else handoff).append(" in src


def test_the_daily_range_comes_from_the_closes_in_date_order(tmp_path, monkeypatch):
    days = {f"2026-11-{d:02d}": 102.0 if d % 2 else 100.0 for d in range(2, 28)}
    monkeypatch.setattr("ibkr_bridge.heat.atrs", lambda state: {})
    monkeypatch.setattr("ibkr_bridge.corrisk.closes",
                        lambda state, syms, today: {"XYZ": dict(sorted(days.items(), reverse=True))})
    assert 0.024 < executor._atr_frac(tmp_path, "XYZ") < 0.026                  # 2% changes, scaled to a daily range
    monkeypatch.setattr("ibkr_bridge.corrisk.closes", lambda state, syms, today: {})
    assert executor._atr_frac(tmp_path, "XYZ") == executor.DEFAULT_RANGE
