"""Tempo meter + tripwires."""
import json
import pytest

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ibkr_bridge import agentic, tempo, tripwires

ET = ZoneInfo("America/New_York")


def q(spy_last=599.0, spy_hi=601.0, spy_lo=598.0, vix=16.0, vix_pc=16.0, qqq=(500.0, 500.0)):
    return {"SPY": {"last": spy_last, "prevClose": 600.0, "high": spy_hi, "low": spy_lo},
            "QQQ": {"last": qqq[0], "prevClose": qqq[1], "high": qqq[0] + 1, "low": qqq[0] - 1},
            "VIX": {"last": vix, "prevClose": vix_pc}}


def at(h, m, day=5):
    return datetime(2026, 11, day, h, m, tzinfo=ET).astimezone(timezone.utc)


def test_a_calm_day_is_calm_and_a_steep_fall_is_storm():
    m = tempo.measure(q(), now=at(10, 0))
    assert m["level"] == "calm" and abs(m["em"] - 0.0101) < 0.0005
    # SPY 600 -> 576 (range 4.2% = 4x normal), VIX 16 -> 28 (+75%)
    m = tempo.measure(q(576.0, 600.0, 575.0, vix=28.0), now=at(10, 50))
    assert m["level"] == "storm" and any("VIX" in r["text"] for r in m["inputs"])


def test_up_at_once_down_after_30_minutes(tmp_path):
    s = tempo.update(tmp_path, q(593.0, 600.0, 592.0, vix=17.0), at(10, 0))      # 1.3x + VIX +6% -> active
    assert s["level"] == "active" and s["changed"]
    s = tempo.update(tmp_path, q(576.0, 600.0, 575.0, vix=28.0), at(10, 30))
    assert s["level"] == "storm"
    s = tempo.update(tmp_path, q(), at(10, 40))                                  # numbers calm again
    assert s["level"] == "storm"                                                 # ... but not yet 30 min
    s = tempo.update(tmp_path, q(), at(11, 11))
    assert s["level"] == "stressed"                                              # one step down, not to calm


def test_claude_can_raise_never_lower(tmp_path):
    tempo.update(tmp_path, q(), at(10, 0))
    real_now = datetime.now(ET)
    tempo.raise_floor(tmp_path, "stressed", (real_now + timedelta(hours=1)).strftime("%H:%M")
                      if real_now.hour < 22 else (real_now + timedelta(minutes=30)).isoformat(), "earnings at 14:00")
    s = tempo.update(tmp_path, q(), datetime.now(timezone.utc))
    assert s["level"] in ("stressed",)


def test_checkins_follow_the_tempo(tmp_path):
    from ibkr_bridge import sysctl
    sysctl.set_switch(tmp_path, "rounds", False, "Owner (app)")     # the cadence without the decision rounds
    tempo.update(tmp_path, q(), at(9, 40))
    assert tempo.checkin_due(tmp_path, at(9, 40)) is None                        # calm: nothing before 09:45
    assert tempo.checkin_due(tmp_path, at(9, 46)).startswith("calm")
    tempo.mark_checkin(tmp_path, at(9, 46))
    assert tempo.checkin_due(tmp_path, at(11, 0)) is None                         # calm: next is 12:30
    tempo.update(tmp_path, q(576.0, 600.0, 575.0, vix=28.0), at(11, 0))
    assert "every 5 min" in tempo.checkin_due(tmp_path, at(11, 0))
    tempo.mark_checkin(tmp_path, at(11, 0))
    assert tempo.checkin_due(tmp_path, at(11, 3)) is None and tempo.checkin_due(tmp_path, at(11, 6))


def test_tripwires_fire_once_with_the_note(tmp_path):
    now = at(10, 0)
    t1 = tripwires.add(tmp_path, "price", "MSFT", below=100, why="loses the 50-day", plan="sell half", now=now)
    t2 = tripwires.add(tmp_path, "moves", "SPY", moves=1, ref=600.0, em=0.01, why="a normal move", plan="look again",
                       now=now)
    assert t2["below"] == 594.0 and t2["above"] == 606.0
    t3 = tripwires.add(tmp_path, "time", at="15:30", why="bid still open?", plan="raise or cancel", now=now)
    t4 = tripwires.add(tmp_path, "pnl", "ACCOUNT", below_pct=-1.5, why="bad day", plan="cut the weakest", now=now)
    book = {"netLiq": 50000, "dayPnl": -1000, "positions": []}
    fired = tripwires.check(tmp_path, {"MSFT": {"last": 99.0}, "SPY": {"last": 601}}, book, at(10, 5))
    ids = {f["id"] for f in fired}
    assert t1["id"] in ids and t4["id"] in ids and t2["id"] not in ids and t3["id"] not in ids
    ev = tripwires.to_event(fired[0])
    assert ev["title"].startswith("Tripwire:") and "Your plan then" in ev["body"]
    assert agentic.is_wire(ev)
    again = tripwires.check(tmp_path, {"MSFT": {"last": 98}}, book, at(10, 6))
    assert not [f for f in again if f["id"] == t1["id"]]                         # fires once
    late = tripwires.check(tmp_path, {}, None, at(15, 31))
    assert [f["id"] for f in late] == [t3["id"]]
    assert tripwires.fired_last_hour(tmp_path, at(10, 30)) == 2


def test_checkin_events_are_urgent(tmp_path):
    agentic.enqueue(tmp_path, dict(title="Check-in (tempo STORM)", body="x", kind="market"))
    assert agentic.ready(tmp_path)


# ---------------------------------------------------------------- around the clock
def night_q(es=6000.0, es_pc=6000.0, spy=570.0, vix=28.0):
    return {"ES=F": {"last": es, "prevClose": es_pc}, "NQ=F": {"last": 20000.0, "prevClose": 20000.0},
            "SPY": {"last": spy, "prevClose": 600.0, "high": 600.0, "low": 570.0},     # IBKR 'close' = yesterday's
            "VIX": {"last": vix, "prevClose": 16.0}}


def test_night_reads_futures_from_the_close_not_yesterday():
    m = tempo.measure(night_q(), now=at(22, 0))                     # Thu 22:00: futures flat after a storm day
    assert m["phase"] == "overnight" and m["level"] == "calm"       # SPY's -5% day is not the night's move
    m = tempo.measure(night_q(es=5880.0), now=at(22, 0))       # ES -2% vs a 1.8% normal day (VIX 28)
    assert m["level"] == "active"
    m = tempo.measure(night_q(es=5700.0), now=at(3, 0, day=6))
    assert m["level"] == "storm" and "since the close" in m["inputs"][0]["text"]
    m = tempo.measure(night_q(vix=31.0), now=at(23, 0))
    assert m["level"] == "active"                                    # a high VIX at the close


def test_the_night_starts_fresh_from_the_last_regular_reading(tmp_path):
    day = night_q()
    s = tempo.update(tmp_path, day, at(15, 59), book={"netLiq": 50000, "dayPnl": -2000})
    assert s["level"] in ("stressed", "storm")                       # the day itself
    s = tempo.update(tmp_path, night_q(es=5995.0, spy=571.0), at(16, 2), book={"netLiq": 50100, "dayPnl": -1900})
    assert s["key"] == "N:2026-11-06" and s["level"] == "calm" and s["ref"]["SPY"] == 570.0
    s = tempo.update(tmp_path, night_q(es=5995.0, spy=571.0), at(16, 7), book={"netLiq": 48500, "dayPnl": -3500})
    assert s["level"] == "stressed"                                  # account -3% since the close
    assert any(r["name"] == "Your account" for r in s["inputs"])


def test_checkins_around_the_clock(tmp_path):
    tempo.update(tmp_path, night_q(), at(2, 0, day=6))
    assert tempo.checkin_due(tmp_path, at(2, 0, day=6)) is None      # calm night: no look at 02:00
    tempo.update(tmp_path, night_q(), at(4, 6, day=6))
    assert tempo.checkin_due(tmp_path, at(4, 6, day=6)) is None      # no 04:05 look
    tempo.update(tmp_path, night_q(), at(8, 51, day=6))
    assert tempo.checkin_due(tmp_path, at(8, 51, day=6)).startswith("calm: 08:50")
    tempo.mark_checkin(tmp_path, at(8, 51, day=6))
    tempo.update(tmp_path, night_q(es=5700.0), at(9, 0, day=6))
    assert tempo.current(tmp_path)["level"] == "storm"
    assert tempo.checkin_due(tmp_path, at(9, 0, day=6)) is None      # a storm pre-market: every 30 min, not 5
    due = tempo.checkin_due(tmp_path, at(9, 22, day=6))
    assert due and "every 30 min" in due and "pre" in due
    assert tempo.checkin_due(tmp_path, at(12, 0, day=7)) is None     # Saturday: closed


def test_tripwire_times_roll_to_the_next_session(tmp_path):
    t = tripwires.add(tmp_path, "time", at="09:30", why="hedge at the open", plan="buy SPY puts", now=at(22, 0))
    assert t["at"].startswith("2026-11-06T09:30")
    assert not tripwires.check(tmp_path, {}, None, at(22, 1))
    assert [f["id"] for f in tripwires.check(tmp_path, {}, None, at(9, 31, day=6))] == [t["id"]]
    fri = tripwires.add(tmp_path, "time", at="09:30", why="x", plan="y", now=at(22, 0, day=6))
    assert fri["at"].startswith("2026-11-09T09:30")                  # Friday night -> Monday
    es = tripwires.add(tmp_path, "price", "ES", below=5900, why="night drop", plan="sell leveraged", now=at(22, 0))
    assert es["symbol"] == "ES=F" and es["expires"].startswith("2026-11-06T20:00")
    fired = tripwires.check(tmp_path, {"ES=F": {"last": 5880}}, None, at(23, 0))
    assert [f["id"] for f in fired] == [es["id"]]


def test_fingerprint_with_a_stock_and_an_option_on_the_same_name(tmp_path):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({"all_positions": [
        {"symbol": "SPY", "qty": 10}, {"symbol": "SPY", "expiry": "20270115", "strike": 600, "qty": 1}]}))
    tempo.update(tmp_path, night_q(), at(22, 0))
    from types import SimpleNamespace as NS
    fp = tempo._fingerprint(night_q(), 0.018, NS(store=None), tmp_path, "active")
    assert "SPY" in fp


def test_no_timed_checkins_overnight_unless_turned_back_on(tmp_path):
    """No timed Claude runs in the overnight session (tripwires still wake it) unless they are turned back on."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from ibkr_bridge import tempo, rules
    et = ZoneInfo("America/New_York")
    night = datetime(2026, 11, 6, 1, 30, tzinfo=et)            # Friday 01:30 = overnight session
    tempo._save(tmp_path, {"key": tempo.session_key(night), "level": "storm", "phase": "overnight"})
    assert tempo.checkin_due(tmp_path, night) is None
    rules.set_setting(tmp_path, "overnight_checkins", True)
    assert tempo.checkin_due(tmp_path, night)
    pre = datetime(2026, 11, 6, 5, 0, tzinfo=et)               # pre-market keeps its cadence
    tempo._save(tmp_path, {"key": tempo.session_key(pre), "level": "storm", "phase": "pre"})
    rules.set_setting(tmp_path, "overnight_checkins", None)
    assert tempo.checkin_due(tmp_path, pre)


def test_own_tripwires_never_make_a_storm():
    """Claude's own fired wires lift the tempo to ACTIVE at most: many of them in a calm market must not make a
    STORM."""
    m = tempo.measure(q(), wires_hour=12, now=at(10, 0))
    assert m["level"] == "active"


def test_tripwire_upkeep_alone_does_not_ring(tmp_path, monkeypatch):
    agentic.enqueue(tmp_path, dict(title="Check-in (tempo ACTIVE)", body="...", kind="market", priority="normal"))
    monkeypatch.setattr(agentic, "quiet_now", lambda cfg, now=None: None)
    monkeypatch.setattr("ibkr_bridge.agent.run", lambda cfg, q, **kw: dict(
        answer=json.dumps({"events": [{"i": [1], "title": "x", "body": "nothing new", "push": False}]}),
        actions=["TRIPWIRE removed [aaaa01]", "TRIPWIRE [aaaa02] SPY below 590"], usd=0.05, steps=2, tools=[]))
    from types import SimpleNamespace as NS
    from ibkr_bridge.config import AIConfig

    class St:
        def list(self, statuses=None, limit=100):
            return []
    pushes = []
    agentic.dispatch(NS(cfg=NS(state_path=tmp_path, ai=AIConfig(gate_mode="off")), store=St()),
                     NS(alert=lambda *a, **k: pushes.append(a), publish=lambda *a: None), log=lambda *a: None)
    assert pushes == []


def test_pre_market_has_one_look_unless_a_storm(tmp_path):
    """An active or stressed pre-market has one check-in, at 08:50, to limit cost."""
    for lvl in ("active", "stressed"):
        assert tempo.cadence_min(lvl, "pre") is None
    assert tempo.cadence_min("storm", "pre") == 30 and tempo.cadence_min("storm", "pre", paced=True) == 60
    assert tempo.cadence_min("active", "after") == 90 and tempo.cadence_min("stressed", "regular") == 15
    pre = at(6, 30, day=6)
    tempo._save(tmp_path, {"key": tempo.session_key(pre), "level": "stressed", "phase": "pre"})
    assert tempo.checkin_due(tmp_path, pre) is None
    assert "08:50" in tempo.checkin_due(tmp_path, at(8, 52, day=6))


class _Rem:
    def __init__(self):
        self.sent = []

    def alert(self, title, body, ticker="MARKET", priority="high", kind=None, **kw):
        self.sent.append(dict(title=title, body=body, kind=kind, **kw))


def test_a_note_wire_never_wakes_claude(tmp_path):
    from ibkr_bridge import tripwires
    t = tripwires.add(tmp_path, "price", "SPY", above=610, why="record high area", plan="nothing",
                      then={"action": "note"}, now=at(10, 0))
    fired = tripwires.check(tmp_path, {"SPY": {"last": 611.0}}, None, at(10, 5))
    rem = _Rem()
    assert fired and tripwires.act(None, rem, tmp_path, fired[0], {"SPY": {"last": 611.0}}) is True
    assert rem.sent[0]["push"] is False and rem.sent[0]["route"] is False
    assert tripwires.fired_last_hour(tmp_path, at(10, 6)) == 0       # and it doesn't feed the tempo meter
    assert "note it" in tripwires.then_text(t)


def test_an_order_wire_prepares_its_order_without_claude(tmp_path, monkeypatch):
    from ibkr_bridge import tripwires, agent
    seen = {}

    def fake(bridge, state, x, px, lvl, log=print):
        seen.update(x=x, px=px, lvl=lvl)
        x["orderIds"] = ["p1"]
        return "order ready to approve", ["BUY 5 KO @ 99.00 — waits for your tap"]
    monkeypatch.setattr(agent, "_fire_plan", fake)
    tripwires.add(tmp_path, "price", "KO", below=100.0, why="support at 100", plan="buy at support",
                  then={"action": "buy", "limits": [99.0, 98.0], "stop": 90.0, "junk": 1}, now=at(10, 0))
    fired = tripwires.check(tmp_path, {"KO": {"last": 99.5}}, None, at(10, 5))
    rem = _Rem()
    assert tripwires.act(object(), rem, tmp_path, fired[0], {"KO": {"last": 99.5}}) is True
    assert seen["x"]["then"]["limits"] == [99.0, 98.0] and "junk" not in seen["x"]["then"] and seen["lvl"] == 100.0
    assert rem.sent[0]["kind"] == "orders" and rem.sent[0]["push"] is True and "order ready" in rem.sent[0]["title"]
    row = [r for r in json.loads((tmp_path / "tripwires.json").read_text()) if r["symbol"] == "KO"][0]
    assert row["planStatus"] == "order ready to approve" and row["planLines"]


def test_a_plan_that_cannot_run_wakes_claude(tmp_path, monkeypatch):
    from ibkr_bridge import tripwires, agent
    tripwires.add(tmp_path, "price", "KO", below=100.0, why="w", plan="p",
                  then={"action": "buy", "limits": [99.0]}, now=at(10, 0))
    fired = tripwires.check(tmp_path, {"KO": {"last": 99.0}}, None, at(10, 5))
    assert tripwires.act(None, _Rem(), tmp_path, fired[0], {"KO": {"last": 99.0}}) is False     # no bridge here

    def boom(*a, **k):
        raise RuntimeError("broker down")
    monkeypatch.setattr(agent, "_fire_plan", boom)
    assert tripwires.act(object(), _Rem(), tmp_path, fired[0], {"KO": {"last": 99.0}}) is False


def test_order_plans_need_a_price_wire_and_real_fields(tmp_path):
    import pytest
    from ibkr_bridge import tripwires
    with pytest.raises(ValueError):
        tripwires.add(tmp_path, "time", at="15:30", why="w", plan="p", then={"action": "buy", "limits": [1]}, now=at(10, 0))
    with pytest.raises(ValueError):
        tripwires.add(tmp_path, "price", "KO", below=90, why="w", plan="p", then={"action": "buy"}, now=at(10, 0))
    with pytest.raises(ValueError):
        tripwires.add(tmp_path, "price", "KO", below=90, why="w", plan="p", then={"action": "sell", "qty": 2}, now=at(10, 0))
    with pytest.raises(ValueError):
        tripwires.add(tmp_path, "price", "KO", below=90, why="w", plan="p", then={"action": "short"}, now=at(10, 0))


@pytest.mark.parametrize("pnl,level", [(-1100, "stressed"), (-600, "active"), (-2600, "storm"), (900, "active"),
                                       (2600, "active"), (600, "active"), (400, "calm")])
def test_a_gain_is_never_stress(pnl, level):
    m = tempo.measure({}, {"netLiq": 50000, "dayPnl": pnl}, now=at(11, 0))
    assert m["level"] == level
    m = tempo.measure({}, {"netLiq": 50000 + pnl}, now=at(17, 0), ref={"netLiq": 50000})
    assert m["level"] == level
