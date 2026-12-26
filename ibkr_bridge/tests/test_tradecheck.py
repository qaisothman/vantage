"""Check a trade: one answer per hold time, the worst case with a gap, the owner's record, the grade, the order."""
import json
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from ibkr_bridge import ai, rules
from ibkr_bridge import tradecheck as tc
from ibkr_bridge.store import ET

MONDAY = datetime(2026, 11, 9, 10, 30, tzinfo=ET)


def sizer(state, sym, limits, stop_hint, live_cfg, conviction):
    """Risks $100 with the stop 5 under the entry; "low" halves it."""
    return dict(stop=limits[0] - 5, total=10 if conviction == "low" else 20, why="Sized by the engine")


def facts(**kw):
    return dict(dict(price=100.0, chg=0.01, bid=99.90, ask=100.10, market={"status": "GO"}, earnings=[], headlines=[],
                     technical=dict(bias="uptrend", frames=[], support=[], resistance=[dict(price=112.0)])), **kw)


def build(tmp_path, answer, horizon="swing", f=None, seen=None, **kw):
    def decide(cfg, payload):
        if seen is not None:
            seen.update(payload)
        return dict(answer)
    return tc.build(SimpleNamespace(state_path=tmp_path, live=None), "aapl", horizon, decide_fn=decide, sizer=sizer,
                    facts_fn=lambda *a: f or facts(), range_fn=lambda *a: 0.03, trades=[], **kw)


# ---------------------------------------------------------------- the plan
def test_targets_are_the_next_levels_at_least_the_risk_away_then_multiples_of_the_risk():
    assert tc.targets_for(100, 95, [dict(price=103), dict(price=108)]) == [108, 110]
    assert tc.targets_for(100, 95, []) == [110, 115]


def test_without_a_size_there_is_no_plan_to_order(tmp_path):
    p = tc.engine_plan(tmp_path, "AAPL", 100, [], sizer=lambda *a: dict(error="no account value yet"))
    assert p["stop"] is None and p["qty"] == 0 and p["sizeWhy"] == "no account value yet"
    assert tc.worst_case(p, "swing", 0.03) is None


def test_the_worst_case_adds_a_gap_for_a_night():
    plan = dict(entry=100, stop=94, qty=10)
    assert tc.worst_case(plan, "day", 0.03)["usd"] == 65            # 60 at the stop + 0.5% slippage
    assert tc.worst_case(plan, "swing", 0.03)["usd"] == 90          # 60 + one daily range
    assert tc.worst_case(plan, "swing", None)["usd"] == 80          # no price history: the default range
    assert tc.worst_case(plan, "swing", 0.03, implied=0.08, earnings_inside=True)["usd"] == 140


# ---------------------------------------------------------------- the checks
def test_the_checks_follow_the_hold_time():
    f = facts(technical={"frames": [{"tf": "D", "label": "downtrend"}, {"tf": "W", "label": "uptrend"},
                                    {"tf": "M", "label": "uptrend"}]},
              earnings=[{"date": "2026-11-12"}], business={"score": 40}, youHold=["5 shares"])
    plan = dict(entry=100, stop=94, rr=1.5, heat={"beforePct": 0.02, "afterPct": 0.13})

    def ok(horizon, now=MONDAY):
        return {c["name"]: c["ok"] for c in tc.checks(horizon, plan, f, now)}
    assert ok("day") == {"Market": True, "Stop distance": False, "Reward : risk": True, "Session": True, "Spread": True,
                         "Earnings": True, "Total risk": None, "Already held": None}
    assert ok("day", MONDAY.replace(hour=18))["Session"] is False
    assert ok("swing") == {"Market": True, "Stop distance": True, "Reward : risk": False, "Trend": False, "Earnings": False,
                           "Total risk": None, "Already held": None}
    assert ok("long") == {"Market": True, "Stop distance": True, "Trend": True, "Earnings": None, "Business": False,
                          "Total risk": None, "Already held": None}


@pytest.mark.parametrize("status,ok", [("GO", True), ("WAIT", False), ("SELLOFF", False), ("CRASH", False), (None, None)])
def test_only_go_passes_the_market_check(status, ok):
    assert tc.checks("swing", {}, facts(market={"status": status}), MONDAY)[0]["ok"] is ok


def test_days_to_the_next_report():
    rows = [{"date": "2026-11-12"}, {"date": "2026-11-10"}, {"date": "2026-11-07"}]
    assert tc.earn_days(rows, date(2026, 11, 9)) == 1 and tc.earn_days([], date(2026, 11, 9)) is None


# ---------------------------------------------------------------- the owner's record
def test_the_record_is_split_by_ticker_and_hold_time():
    def trade(sym, pnl, opened, closed):
        return dict(symbol=sym, status="closed", pnl=pnl, opened=opened + "T15:00:00+00:00",
                    closed=closed + "T18:00:00+00:00")
    trades = [trade("AAPL", 50, "2026-11-02", "2026-11-02"), trade("AAPL", -80, "2026-11-02", "2026-11-05"),
              trade("KO", -20, "2026-11-03", "2026-11-03"), trade("KO", 90, "2026-06-01", "2026-11-03"),
              dict(symbol="AAPL", status="open", pnl=10, opened="2026-11-04T15:00:00+00:00")]
    r = tc.own_record(trades, "AAPL", "day")
    assert r == dict(ticker=dict(n=2, wins=1, pnl=-30), horizon=dict(n=2, wins=1, pnl=30))
    assert tc.own_record(trades, "AAPL", "long")["horizon"]["pnl"] == 90
    assert tc.record_lines(r, "day")[0] == "This ticker: 2 trades, 50% won, -30 USD"
    assert tc.record_lines(tc.own_record([], "AAPL", "day"), "day") == []


# ---------------------------------------------------------------- the grade
def test_the_grade():
    c = dict(verdict="take", horizon="swing", price=100, plan=dict(entry=100, stop=94, targets=[110]))
    up = [dict(d=str(i), h=101 + i, l=99, c=100 + i) for i in range(10)]
    down = [dict(d=str(i), h=101, l=99 - i, c=99 - i) for i in range(10)]
    assert tc.grade_one(c, up)["outcome"] == "target" and tc.grade_one(c, up)["right"] is True
    assert tc.grade_one(c, down)["outcome"] == "stop" and tc.grade_one(c, down)["right"] is False
    assert tc.grade_one(dict(c, verdict="skip"), down)["right"] is True
    assert tc.grade_one(c, up[:5]) is None                          # the hold time is not over
    both = [dict(d="0", h=120, l=90, c=110)] + up[1:]
    assert tc.grade_one(c, both)["outcome"] == "stop"               # a day that touches both counts as the stop


def test_a_wait_that_never_filled_is_right_when_the_price_did_not_rise():
    c = dict(verdict="wait", horizon="swing", price=100, plan=dict(entry=95, stop=90, targets=[110]))

    def bars(close):
        return [dict(d=str(i), h=101, l=96, c=close) for i in range(10)]
    assert tc.grade_one(c, bars(99))["right"] is True and tc.grade_one(c, bars(101))["right"] is False


def test_grading_saves_the_result_and_the_record(tmp_path):
    ck = dict(id="a", symbol="AAPL", asOf="2026-11-02T10:00:00-05:00", verdict="take", horizon="day", price=100,
              plan=dict(entry=100, stop=94, targets=[102]))
    tc.save(tmp_path, ck)
    out = tc.grade(tmp_path, bars_fn=lambda s, d: [dict(d=d, h=103, l=99, c=102)], today=date(2026, 11, 4))
    assert out["graded"] == 1 and out["record"]["line"] == "1 of 1 checks called right"
    assert tc.get(tmp_path, "a")["grade"]["outcome"] == "target"


# ---------------------------------------------------------------- the whole check
def test_claude_moves_the_entry_and_the_engine_keeps_the_stop_and_the_size(tmp_path):
    seen = {}
    rules.add(tmp_path, "Never buy before a report")
    ck = build(tmp_path, dict(verdict="take", score=80, headline="Clean break", entry={"price": 98.0}, stop=97.0,
                              targets=[108, "x", 90, 118]), seen=seen)
    p = ck["plan"]
    assert (p["entry"], p["stop"], p["qty"], p["riskUsd"]) == (98.0, 93.0, 20, 100)
    assert p["targets"] == [108, 118] and p["rr"] == 2 and p["worst"]["usd"] > p["riskUsd"]
    assert seen["horizon"]["name"] == "swing" and seen["ownersRules"] == ["Never buy before a report"]
    assert ck["rules"] == [dict(rule="Never buy before a report", ok=None, why="not checked")]
    doc = tc.save(tmp_path, ck)
    assert doc["checks"][0]["id"] == ck["id"] and doc["record"]["open"] == 1


def test_an_entry_far_from_the_price_is_not_used(tmp_path):
    assert build(tmp_path, dict(verdict="wait", score=60, entry={"price": 10}))["plan"]["entry"] == 100


def test_low_conviction_halves_the_size(tmp_path):
    assert build(tmp_path, dict(verdict="take", score=80, conviction="low"))["plan"]["qty"] == 10


def test_without_claude_the_checks_decide(tmp_path):
    good = build(tmp_path, {"error": "down"})
    assert (good["verdict"], good["claudeError"], good["conviction"]) == ("take", "down", "low")
    today = datetime.now(ET).date().isoformat()
    bad = build(tmp_path, {"error": "down"}, f=facts(market={"status": "CRASH"}, earnings=[{"date": today}]))
    assert (bad["verdict"], bad["score"]) == ("skip", 40) and "Failed checks: Market, Earnings" in bad["headline"]
    assert build(tmp_path, {"verdict": "buy everything"})["claudeError"]


def test_the_alert_gives_the_ticker_and_the_entry(tmp_path):
    def check(alert):
        return tc.build(SimpleNamespace(state_path=tmp_path, live=None), None, "day", image=b"x", alert_fn=lambda *a: alert,
                        decide_fn=lambda *a: {"error": "down"}, facts_fn=lambda *a: facts(), range_fn=lambda *a: None,
                        sizer=sizer, trades=[])
    ck = check(dict(symbol="$ko", side="long", entry=101.0))
    assert ck["symbol"] == "KO" and ck["plan"]["entry"] == 101.0 and ck["horizonLabel"] == "Day trade"
    with pytest.raises(ValueError, match="no ticker"):
        check(dict(symbol=None))
    with pytest.raises(ValueError, match="short"):
        check(dict(symbol="KO", side="short"))


def test_an_unknown_hold_time_is_a_swing():
    assert [tc.norm_horizon(x) for x in ("day", "LONG", "minutes", None)] == ["day", "long", "swing", "swing"]


def test_the_facts_come_from_the_saved_pages(tmp_path, monkeypatch):
    level = dict(price=95.0, strength=3, sources=["50-day average", "swing low", "round number 95", "x"])
    read = dict(price=99.0, bias="uptrend", support=[dict(level, price=90.0), level], resistance=[dict(level, price=99.5)],
                timeframes={"D": dict(label="uptrend", score=40, rsi=60)})
    (tmp_path / "analysis").mkdir()
    (tmp_path / "analysis" / "doc.json").write_text(json.dumps(dict(symbols={"KO": read})))
    monkeypatch.setattr(ai, "quotes", lambda s: {"KO": dict(last=100.0, prevClose=80.0, bid=99.5, ask=100.5)})
    from ibkr_bridge import fundamentals
    monkeypatch.setattr(fundamentals, "fetch_one", lambda s: 1 / 0)
    f = tc.facts(SimpleNamespace(state_path=tmp_path, live=None), "KO", log=lambda *_: None)
    assert f["price"] == 100 and f["chg"] == 0.25 and f["bid"] == 99.5
    t = f["technical"]
    assert [x["price"] for x in t["support"]] == [99.5, 95.0, 90.0] and t["resistance"] == []     # around the live price
    assert t["support"][1]["why"] == "50-day average, swing low, round number 95" and t["frames"][0]["tf"] == "D"


# ---------------------------------------------------------------- the order
def test_the_order_waits_for_the_owner_and_names_its_check(tmp_path, monkeypatch):
    got = []
    monkeypatch.setattr(ai, "place_orders", lambda b, orders, q, s: got.extend(orders) or ["BUY 20 AAPL: waiting"])
    cfg = SimpleNamespace(state_path=tmp_path)

    def order(**answer):
        ck = build(tmp_path, answer)
        tc.save(tmp_path, ck)
        assert tc.order(cfg, object(), ck["id"]) == "BUY 20 AAPL: waiting"
        assert got[-1]["meta_extra"] == dict(check=ck["id"], horizon="swing")
        return got[-1]
    now = order(verdict="take", score=80, entry={"price": 100})
    assert now["symbol"] == "AAPL" and now["stop"] == 95 and now["tif"] == "DAY"
    assert now["limits"] == [100 * (1 + tc.NOW_BUFFER)]
    later = order(verdict="wait", score=60, entry={"price": 96}, conviction="low")
    assert later["limits"] == [96] and later["tif"] == "GTC" and later["conviction"] == "low"
    assert not any(o.get("auto") for o in got)


def test_no_order_without_a_check_or_a_stop(tmp_path):
    cfg = SimpleNamespace(state_path=tmp_path)
    with pytest.raises(ValueError, match="not found"):
        tc.order(cfg, object(), "nope")
    tc.save(tmp_path, dict(id="a", symbol="AAPL", horizon="swing", verdict="take", price=100,
                           plan=dict(entry=100, stop=None)))
    with pytest.raises(ValueError, match="no valid entry"):
        tc.order(cfg, object(), "a")
