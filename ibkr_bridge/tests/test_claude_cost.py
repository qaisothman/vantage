"""Claude cost controls: non-urgent events ride with the next check-in, time tripwires next to a check-in fold
into it, the stressed cadence outside regular hours is 30 minutes, and the cost ledger records what each run
costs.
"""
import json

import pytest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ibkr_bridge import agentic, ai, tempo, tripwires

ET = ZoneInfo("America/New_York")


def at(h, m, day=5):
    return datetime(2026, 11, day, h, m, tzinfo=ET).astimezone(timezone.utc)


def ev(title, kind="market", priority="normal", body="..."):
    return dict(title=title, body=body, kind=kind, priority=priority)


def test_what_waits_and_what_doesnt():
    held = [ev("News: Apple changes a supplier"), ev("Headlines: AAPL (2), CAT"),
            ev("Today: US jobs report"), ev("VIX above 25: 25.5"), ev("Pre-market [SELLOFF]: SPY -2.0%"),
            dict(ev("High-yield vs Treasuries (HYG/IEF 20d): warn"), defer=True)]
    now_ = [ev("Tripwire: CAT below 100", priority="high"), ev("Check-in (tempo STORM)"),
            ev("Guard: UNH down 10% today", kind="guard"), ev("Stopped out of NEM at 90.00", kind="reentry"),
            ev("System check: CAT has no stop", kind="system"), ev("Market status: SELLOFF (was GO)"),
            ev("CAT -5.0% pre-market"), ev("NEM hit 50"),
            ev("News: Caterpillar guides down", priority="high", body="bearish · stock · now · you hold CAT")]
    assert all(agentic.deferrable(e) for e in held)
    assert not any(agentic.deferrable(e) for e in now_)
    assert agentic.deferrable(ev("News: market-wide", priority="high", body="bearish · market · now · market-wide"))


def test_held_news_never_starts_its_own_run(tmp_path):
    t0 = datetime.now(timezone.utc)
    agentic.enqueue(tmp_path, ev("News: Apple boosts purchase commitments"))
    assert not agentic.ready(tmp_path, t0 + timedelta(minutes=5))           # no own Claude run
    assert not agentic.ready(tmp_path, t0 + timedelta(minutes=46))           # not after 45 minutes either
    assert agentic._take(tmp_path) == ([], [])                               # and it stays in the queue to ride
    agentic.enqueue(tmp_path, ev("Check-in (tempo ACTIVE)"))
    assert agentic.ready(tmp_path, t0)                                       # rides with the check-in
    batch, _ = agentic._take(tmp_path)
    assert [b["title"] for b in batch] == ["Check-in (tempo ACTIVE)", "News: Apple boosts purchase commitments"]
    assert agentic.pending_deferred(tmp_path) == 0


def test_extended_hours_stressed_every_30(tmp_path):
    aft = datetime(2026, 11, 6, 17, 0, tzinfo=ET)
    tempo._save(tmp_path, {"key": tempo.session_key(aft), "level": "stressed", "phase": "after"})
    assert "every 30 min" in tempo.checkin_due(tmp_path, aft)
    tempo.mark_checkin(tmp_path, aft)
    assert tempo.checkin_due(tmp_path, aft + timedelta(minutes=16)) is None
    assert tempo.checkin_due(tmp_path, aft + timedelta(minutes=31))
    tempo._save(tmp_path, {"key": tempo.session_key(aft), "level": "storm", "phase": "after"})
    assert "every 5 min" in tempo.checkin_due(tmp_path, aft)                 # a storm keeps its 5 minutes
    pre = datetime(2026, 11, 6, 5, 0, tzinfo=ET)                             # pre-market = 08:50 only
    tempo._save(tmp_path, {"key": tempo.session_key(pre), "level": "stressed", "phase": "pre"})
    assert tempo.checkin_due(tmp_path, pre) is None
    assert tempo.cadence_min("stressed", "regular") == 15


def test_time_wire_next_to_a_checkin_rides_with_it(tmp_path):
    from ibkr_bridge import sysctl
    sysctl.set_switch(tmp_path, "rounds", False, "Owner (app)")     # the cadence without the decision rounds
    now = at(9, 40)
    tempo._save(tmp_path, {"key": tempo.session_key(now), "level": "stressed", "phase": "regular",
                           "lastCheckin": at(9, 35).isoformat()})
    assert tempo.fold_minutes(tmp_path, now) == 10                           # next look 09:50
    assert tempo.fold_minutes(tmp_path, at(9, 40) - timedelta(minutes=0)) is not None
    tempo._save(tmp_path, {"key": tempo.session_key(now), "level": "calm", "phase": "regular",
                           "lastCheckin": at(9, 46).isoformat()})
    assert tempo.fold_minutes(tmp_path, at(10, 30)) is None                  # calm: next is 12:30 -> fires alone
    assert tempo.fold_minutes(tmp_path, at(12, 20)) == 10
    night = at(23, 0)
    tempo._save(tmp_path, {"key": tempo.session_key(night), "level": "storm", "phase": "overnight"})
    assert tempo.fold_minutes(tmp_path, night) is None                       # no check-ins at night: wires fire


def test_cycle_folds_a_time_wire_and_never_skips_the_checkin_it_rides(tmp_path, monkeypatch):
    from ibkr_bridge import sysctl
    sysctl.set_switch(tmp_path, "rounds", False, "Owner (app)")     # the cadence without the decision rounds
    from types import SimpleNamespace as NS
    now = at(9, 49)
    tempo._save(tmp_path, {"key": tempo.session_key(now), "level": "stressed", "phase": "regular",
                           "lastCheckin": at(9, 35).isoformat()})
    tripwires.add(tmp_path, "time", at="09:48", why="re-check the bid", plan="raise or cancel", now=at(9, 30))
    q = {"SPY": {"last": 600.0, "prevClose": 620.0, "high": 605.0, "low": 595.0},
         "QQQ": {"last": 500.0, "prevClose": 520.0, "high": 505.0, "low": 495.0},
         "VIX": {"last": 26.0, "prevClose": 24.0}}
    monkeypatch.setattr("ibkr_bridge.stream.read", lambda s: q)
    monkeypatch.setattr("ibkr_bridge.tempo.update", lambda *a, **k: {**tempo.current(tmp_path), "level": "stressed"})
    bridge = NS(cfg=NS(state_path=str(tmp_path)), store=NS(list=lambda **k: []))
    out = tempo.cycle(bridge, None, now, log=lambda *a: None)
    assert out["fired"] == 1
    items = json.loads((tmp_path / "agentic" / "queue.json").read_text())
    wire = next(i for i in items if i["title"].startswith("Tripwire"))
    assert wire.get("defer") is True and "Held for the check-in" in wire["body"]
    # the check-in at 09:50 comes even if nothing else changed, because a held timer waits for it
    st = tempo.current(tmp_path)
    st["lastPrint"] = "same"
    tempo._save(tmp_path, st)
    monkeypatch.setattr("ibkr_bridge.tempo._fingerprint", lambda *a, **k: "same")
    out = tempo.cycle(bridge, None, at(9, 51), log=lambda *a: None)
    assert out["checkin"] and out["checkin"] != "skipped"


@pytest.mark.parametrize("model,million_in,million_cached,million_out", [
    ("claude-opus-5-6", 4.0, 0.20, 20.0), ("claude-sonnet-5-6", 2.0, 0.10, 10.0), ("claude-sonnet-5-5", 2.0, 0.10, 10.0)])
def test_a_call_costs_what_the_price_list_says(model, million_in, million_cached, million_out):
    m = 1_000_000
    assert ai.cost(model, m, 0) == pytest.approx(million_in) and ai.cost(model, 0, m) == pytest.approx(million_out)
    assert ai.cost(model, 0, 0, cache_read=m) == pytest.approx(million_cached)


def test_a_long_haiku_prompt_and_an_unknown_model_are_not_counted_too_low():
    assert ai.cost("claude-haiku-5-5", 100_000, 0) == pytest.approx(0.01)
    assert ai.cost("claude-haiku-5-5", 60_000, 1_000, cache_read=60_000) == pytest.approx(0.03 + 0.003 + 0.0025)
    assert ai.cost("claude-next", 1_000_000, 0) >= max(p[0] for p in ai.PRICES.values())


def test_the_ledger_is_locked(tmp_path):
    for _ in range(5):
        ai.record(tmp_path, "agentic", 0.1)
    u = json.loads((tmp_path / "ai" / "usage.json").read_text())
    assert round(u["usd"], 4) == 0.5 and u["jobs"]["agentic"]["calls"] == 5
    u2, due = ai.record(tmp_path, "agentic", 0.1, after=lambda u_: ["x"])
    assert due == ["x"] and round(u2["usd"], 4) == 0.6


# --- the daily cost limit: old events, repeated news and repeated alerts start no extra run
# ---------------------------
def test_old_background_events_leave_the_queue_without_a_run(tmp_path):
    agentic.enqueue(tmp_path, ev("News: Apple boosts purchase commitments"))
    q = tmp_path / "agentic" / "queue.json"
    rows = json.loads(q.read_text())
    rows[0]["at"] = (datetime.now(timezone.utc) - timedelta(hours=4)).isoformat(timespec="seconds")
    q.write_text(json.dumps(rows))
    assert agentic.ready(tmp_path)                                           # only to clear it out
    batch, dropped = agentic._take(tmp_path)
    assert batch == [] and len(dropped) == 1 and json.loads(q.read_text()) == []


def test_news_on_the_owners_book_gets_a_few_looks_a_day_not_one_per_outlet(tmp_path):
    hot = lambda t: ev(t, priority="high", body="bearish · stock · now · you hold CAT")
    now = datetime(2026, 11, 12, 14, 0, tzinfo=timezone.utc)     # fixed: 09:00 New York (no day change in +6 h)
    first = hot("News: Caterpillar cuts its guidance")
    assert not agentic.waits(tmp_path, first, now)                           # the first one wakes Claude
    agentic.note_run(tmp_path, [first], now)
    again = hot("News: Caterpillar shares fall after the cut")
    assert agentic.waits(tmp_path, again, now + timedelta(minutes=20))       # the same story 20 minutes later rides
    assert not agentic.waits(tmp_path, again, now + timedelta(minutes=95))
    for _ in range(agentic.NEWS_RUNS_DAY):
        agentic.note_run(tmp_path, [first], now)
    assert agentic.waits(tmp_path, again, now + timedelta(hours=6))          # the day's news looks are used up
    wire = ev("Tripwire: CAT below 100", priority="high")
    assert not agentic.waits(tmp_path, wire, now)                            # real triggers are never budgeted


def test_a_second_alert_on_a_name_claude_just_looked_at_rides(tmp_path):
    now = datetime(2026, 11, 12, 14, 0, tzinfo=timezone.utc)     # fixed: 09:00 New York (no day change in +6 h)
    a = dict(ev("Order problem: CAT — working BUY has no stop", kind="guard"), ticker="CAT")
    b = dict(ev("System check: CAT: working BUY 0.5 has NO stop", kind="system"), ticker="CAT")
    assert not agentic.waits(tmp_path, a, now)
    agentic.note_run(tmp_path, [a], now)
    assert agentic.waits(tmp_path, b, now + timedelta(minutes=7))            # 7 minutes later: rides with the next look
    assert not agentic.waits(tmp_path, b, now + timedelta(minutes=20))
    assert not agentic.waits(tmp_path, dict(b, priority="high"), now + timedelta(minutes=7))
    other = dict(ev("Order problem: V", kind="guard"), ticker="V")
    assert not agentic.waits(tmp_path, other, now + timedelta(minutes=7))


def test_alerts_that_say_nothing_needs_doing_ride():
    assert agentic.deferrable(ev("Guard: CAT down 5% today", kind="guard",
                                 body="Real: stop 90.00 working at IBKR for 10 of 10 shares — no close needed."))
    assert agentic.deferrable(ev("DUK -5.0% pre-market", kind="guard",
                                 body="95.00 vs the 100.00 close. Your protective stops work in extended hours too."))
    assert not agentic.deferrable(ev("UNH -10% pre-market", kind="guard", priority="high",
                                     body="Your protective stops work in extended hours too."))
    assert not agentic.deferrable(ev("Guard: UNH down 10% today", kind="guard", body="Real: NO stop."))


def test_claude_sets_at_most_three_check_again_timers_a_day(tmp_path):
    from ibkr_bridge import tripwires
    for hhmm in ("10:05", "10:30", "11:00"):
        tripwires.add(tmp_path, "time", at=hhmm, why="check again")
    with pytest.raises(ValueError, match="time tripwires already set today"):
        tripwires.add(tmp_path, "time", at="11:30", why="check again")
    tripwires.add(tmp_path, "time", at="11:30", why="own reminder", by="Owner (chat)")
    tripwires.add(tmp_path, "price", symbol="CAT", below=100, why="level")   # price wires are not capped


def _book(n=30):
    th = dict(owner="yours", why="x" * 400, horizon="swing", conviction="low", wrongIf="below 30.00",
              plan=dict(trims=[dict(at=45.0, when="below", note="plan")], exit="y" * 200),
              doNot=["average down (claude (round))"], last="z" * 150)
    pos = [dict(symbol=f"S{i}", sec_type="STK", qty=10.0, avg_cost=33.333333, market_price=40.0, expiry=None,
                strike=None, right=None, role="active", protection="stop 30.00 working at IBKR for 10 of 10 shares",
                thesis=th) for i in range(n)]
    return dict(accounts=[dict(role="active", net_liq=50000, cash=10000)], positions=pos, snapshotAgeMin=2.0,
                recentlyClosed=[dict(key="S9", closedAt="2026-11-12T10:00", why="w" * 300,
                                     outcome=dict(pnl=-12.0, how="stop"), last={})] * 8,
                workingOrders=[dict(id=f"w{i}", type="stock_buy", symbol=f"S{i}", qty=1, limit=50, stop=45, tif="GTC",
                                    strategy="ask", howSized="h" * 200) for i in range(16)],
                recentFills=[dict(time="t", symbol="S1", side="BOT", qty=1, price=50)] * 10, waitingOrders=[])


def test_the_short_book_fits_and_keeps_what_a_decision_needs():
    from ibkr_bridge import agent
    full = _book()
    assert len(json.dumps(full)) > 30000
    short = agent.slim_portfolio(full)
    text = agent._fit(short)
    assert len(text) <= agent.TOOL_RESULT_MAX and "CUT" not in text          # all 30 positions reach Claude
    assert len(short["positions"]) == 30
    p = short["positions"][0]
    assert p["avg"] == 33.33 and p["pnlPct"] == 20.0 and p["stop"] == "stop 30.00 at IBKR 10/10"
    assert p["thesis"]["wrongIf"] == "below 30.00" and p["thesis"]["doNot"]
    one = agent.slim_portfolio(full, "S3")                                   # one name in full
    assert [x["symbol"] for x in one["positions"]] == ["S3"] and len(one["positions"][0]["thesis"]["why"]) == 400


def test_a_tool_answer_that_is_cut_says_so():
    from ibkr_bridge import agent
    text = agent._fit(dict(rows=["x" * 100] * 500))
    assert len(text) <= agent.TOOL_RESULT_MAX and "CUT" in text


def test_the_short_positions_board_keeps_problems_and_wanted_changes():
    from ibkr_bridge import agent
    row = dict(symbol="XOM", qty=10.0, avg=100.0, last=105.0, pnlPct=5.0, stopAtIBKR=95.0, stopQty=10.0, stops=2,
               workingSells=0, waitingSells=0.0, owner="ask", sessionsHeld=3, room=False, thesis=dict(why="w" * 500),
               wanted=[dict(rule="stop check", stop=95.0, action="ok", why="already tighter"),
                       dict(rule="stop check", stop=98.0, action="raise", why="w" * 400)],
               problems=[dict(severity="warn", what="XOM: the stop covers more shares than you hold")])
    d = agent.slim_positions(dict(headline="h", stocks=[row] * 30, options=[], conflicts=[]))
    r = d["stocks"][0]
    assert [w["action"] for w in r["wanted"]] == ["raise"] and "thesis" not in r
    assert r["problems"][0].startswith("warn: XOM") and r["stopAtIBKR"] == 95.0
    assert len(agent._fit(d)) <= agent.TOOL_RESULT_MAX
    assert agent.slim_positions(dict(stocks=[row], options=[]), "XOM")["stocks"][0]["thesis"]
