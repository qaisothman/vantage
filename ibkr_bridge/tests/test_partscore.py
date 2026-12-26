"""The week by part (partscore.py)."""
import json
from datetime import date, datetime, timezone

from ibkr_bridge import partscore as ps

MON = date(2026, 11, 16)


def F(t, sym, side, qty, px, ref=None, acct="U1", comm=1.0, sec="STK", **kw):
    return dict(book="real", t=t, acct=acct, sec=sec, sym=sym, side=side, qty=qty, px=px, ref=ref, comm=comm,
                exec=f"{sym}{t}{side}", **kw)


def owners(m):
    return lambda ref: m.get(ref, ("app", None)) if ref else ("app", None)


def trade(sym, d_in, d_out, buy, sell, ref, qty=10):
    return [F(f"{d_in}T15:00:00+00:00", sym, "BOT", qty, buy, ref=ref),
            F(f"{d_out}T15:00:00+00:00", sym, "SLD", qty, sell, ref=(ref + "s") if ref else None)]


def test_parts_week_record_and_verdict():
    fills, own = [], {}
    for i in range(12):                                     # 12 losing trades, 2 of them this week
        d_in = "2026-11-02" if i < 10 else "2026-11-17"
        d_out = "2026-11-04" if i < 10 else "2026-11-18"
        fills += trade(f"M{i}", d_in, d_out, 100, 98, f"m{i}")
        own[f"m{i}"] = own[f"m{i}s"] = ("system", "swingdesk")
    fills += trade("D", "2026-11-17", "2026-11-19", 50, 52, "d1")      # 1 trade: too early
    own["d1"] = own["d1s"] = ("system", "claude")
    fills += trade("H", "2026-11-18", "2026-11-18", 20, 21, None)       # the owner's IBKR-app trade, this week
    doc = ps.build(fills, owners(own), None, {}, date(2026, 11, 20), spy={"2026-11-13": 100.0, "2026-11-20": 102.0},
                   switches={"swingdesk": {"on": True}})
    by = {p["key"]: p for p in doc["parts"]}
    m = by["sys:swingdesk"]
    assert m["trades"] == 12 and m["wins"] == 0 and m["verdict"] == "losing"
    assert m["weekTrades"] == 2 and m["week"] == -44.0                  # 2 x (-20 - 2 fees)
    assert m["candidate"] and "the owner's decision" in m["note"]
    assert m["verdictText"] == "losing"                                 # 12 identical losses: sure, not "luck"
    assert by["sys:claude"]["verdict"] == "early" and by["sys:claude"]["week"] == 18.0
    assert by["app"]["group"] == "yours" and by["app"]["week"] == 8.0
    assert doc["market"]["spyPct"] == 0.02
    assert doc["totals"]["week"] == round(-44 + 18 + 8, 2) and doc["totals"]["trades"] == 4


def test_switched_off_part_is_not_a_candidate_and_said_so():
    fills, own = [], {}
    for i in range(10):
        fills += trade(f"P{i}", "2026-11-02", "2026-11-03", 10, 9, f"p{i}")
        own[f"p{i}"] = own[f"p{i}s"] = ("system", "claude")
    doc = ps.build(fills, owners(own), None, {}, date(2026, 11, 20),
                   switches={"claude": {"on": False, "by": "Owner (chat)"}})
    p = doc["parts"][0]
    assert p["verdict"] == "losing" and p["off"] and "switched off by Owner" in p["note"]
    title, body = ps.push_text(doc)
    assert "still on" not in body                                       # an off part is never "still on"


def test_switch_expired_switch_cut_and_no_switch_parts(tmp_path):
    fills, own = [], {}
    for strat in ("put_spread", "swingdesk", "reentry", "other"):
        for i in range(10):
            r = f"{strat}{i}"
            fills += trade(f"{strat[:3].upper()}{i}", "2026-11-02", "2026-11-03", 10, 9, r)
            own[r] = own[r + "s"] = ("system", strat)
    doc = ps.build(fills, owners(own), None, {}, date(2026, 11, 20),
                   switches={"put_spread": {"on": False, "by": "Owner (chat)"},
                             "swingdesk": {"on": False, "by": "claude (agentic)", "until": "2026-11-05T00:00:00-05:00"}},
                   cuts={"reentry": {"why": "losing"}}, now=datetime(2026, 11, 20, 22, tzinfo=timezone.utc))
    by = {p["strategy"]: p for p in doc["parts"]}
    assert by["put_spread"]["off"] and "Owner" in by["put_spread"]["note"] and not by["put_spread"]["candidate"]
    assert not by["swingdesk"]["off"] and by["swingdesk"]["candidate"]      # Claude's OFF has expired
    assert by["reentry"]["off"] and "report card" in by["reentry"]["note"]
    assert not by["other"]["candidate"] and by["other"]["note"] is None   # no switch to point at
    assert "ut spread" not in ps.push_text(doc)[1].split("still on:")[-1]


def test_money_matches_the_pnl_page_and_a_shared_position_is_one_trade():
    from ibkr_bridge import pnlbook
    fills = [F("2026-11-16T15:00:00+00:00", "X", "BOT", 10, 100, ref="s1"),
             F("2026-11-17T15:00:00+00:00", "X", "BOT", 5, 102, ref=None),          # the owner adds in the IBKR app
             F("2026-11-18T15:00:00+00:00", "X", "SLD", 15, 99, ref="s1x"),
             F("2026-11-09T15:00:00+00:00", "Y", "BOT", 4, 50, ref="y1"),
             F("2026-11-17T04:30:00+00:00", "Y", "SLD", 2, 55, ref="y1x"),         # Monday 23:30 New York
             F("2026-11-19T15:00:00+00:00", "Z", "BOT", 3, 10, ref="z1")]          # still open: fee only
    own = {"s1": ("system", "swingdesk"), "s1x": ("system", "swingdesk"), "y1": ("system", "claude"),
           "y1x": ("system", "claude"), "z1": ("system", "claude")}
    now = datetime(2026, 11, 20, 22, 0, tzinfo=timezone.utc)
    page = pnlbook.build(fills, owners(own), None, {}, {}, now)
    doc = ps.build(fills, owners(own), None, {}, date(2026, 11, 20), now=now)
    w, a = page["windows"]["week"], page["windows"]["all"]
    assert doc["totals"]["week"] == w["realized"] and doc["totals"]["weekFees"] == w["fees"]
    assert doc["totals"]["system"] == w["system"] and doc["totals"]["yours"] == w["yours"]
    assert round(sum(p["total"] for p in doc["parts"]), 2) == a["realized"]
    assert doc["totals"]["trades"] == w["stocks"]["n"] == 1               # X closed once, though two parts own it
    by = {p["key"]: p for p in doc["parts"]}
    assert by["sys:swingdesk"]["weekTrades"] == 1 and by["app"]["weekTrades"] == 1


def test_last_trading_day_of_week_follows_the_calendar():
    assert ps.last_trading_day_of_week(date(2026, 11, 20))              # Friday
    assert not ps.last_trading_day_of_week(date(2026, 11, 19))
    assert not ps.last_trading_day_of_week(date(2026, 11, 26))          # Thanksgiving (closed)
    assert ps.last_trading_day_of_week(date(2026, 11, 27))              # half day Friday


class Rem:
    def __init__(self, fail=False):
        self.pushes, self.docs, self.fail = [], [], fail

    def publish(self, kind, doc):
        self.docs.append(kind)

    def alert(self, title, body, **kw):
        if self.fail:
            raise RuntimeError("down")
        self.pushes.append((title, body, kw))


def _inputs(at="2026-11-20T21:58:00+00:00"):          # IBKR snapshot read just before Friday 17:00 New York
    return dict(fills=trade("H", "2026-11-18", "2026-11-18", 20, 21, None), snapshot=dict(at=at, all_positions=[]),
                quotes={}, closes={})


def test_push_once_at_the_week_end_after_the_close(tmp_path):
    fri_close = datetime(2026, 11, 20, 22, 0, tzinfo=timezone.utc)      # 17:00 New York
    fri_noon = datetime(2026, 11, 20, 17, 0, tzinfo=timezone.utc)
    thu = datetime(2026, 11, 19, 22, 0, tzinfo=timezone.utc)
    r = Rem()
    for now in (thu, fri_noon):
        ps.run(tmp_path, remote=r, now=now, inputs=_inputs(), log=lambda *a: None)
    assert r.pushes == [] and r.docs == ["weekscore", "weekscore"]
    d = ps.run(tmp_path, remote=r, now=fri_close, inputs=_inputs(), log=lambda *a: None)
    ps.run(tmp_path, remote=r, now=fri_close, inputs=_inputs(), log=lambda *a: None)
    assert d["final"] and len(r.pushes) == 1
    t, b, kw = r.pushes[0]
    assert t.startswith("Week of 16 Nov") and kw["action"] == {} and kw["route"] is False and kw["book"] == "real"
    assert json.loads((tmp_path / "weekscore" / "doc.json").read_text())["week"] == "2026-11-16"


def test_friday_push_failed_goes_out_on_monday(tmp_path):
    fri = datetime(2026, 11, 20, 22, 0, tzinfo=timezone.utc)
    mon = datetime(2026, 11, 23, 22, 0, tzinfo=timezone.utc)
    ps.run(tmp_path, remote=Rem(fail=True), now=fri, inputs=_inputs(), log=lambda *a: None)
    r = Rem()
    ps.run(tmp_path, remote=r, now=mon, inputs=_inputs(), log=lambda *a: None)    # one run per trading day
    assert len(r.pushes) == 1 and r.pushes[0][0].startswith("Week of 16 Nov")
    tue = datetime(2026, 11, 24, 22, 0, tzinfo=timezone.utc)
    ps.run(tmp_path, remote=r, now=tue, inputs=_inputs(), log=lambda *a: None)
    assert len(r.pushes) == 1                                            # never twice, mid-week never pushes


def test_failed_push_retries_and_no_push_flag(tmp_path):
    fri_close = datetime(2026, 11, 20, 22, 0, tzinfo=timezone.utc)
    bad = Rem(fail=True)
    ps.run(tmp_path, remote=bad, now=fri_close, inputs=_inputs(), log=lambda *a: None)
    assert not (tmp_path / "weekscore" / "pushed-2026-11-16.json").exists()
    good = Rem()
    ps.run(tmp_path, remote=good, now=fri_close, inputs=_inputs(), log=lambda *a: None, no_push=True)
    assert good.pushes == []
    ps.run(tmp_path, remote=good, now=fri_close, inputs=_inputs(), log=lambda *a: None)
    assert len(good.pushes) == 1


def test_claude_sees_only_judged_parts_and_only_fresh(tmp_path):
    (tmp_path / "weekscore").mkdir()
    doc = dict(at="2026-11-20T22:00:00+00:00", week="2026-11-16",
               parts=[dict(label="Swing desk plans", verdict="losing", verdictText="losing", total=-200.0, trades=12, wins=0,
                           week=-50.0, note="switch-off candidate (your call in Controls)"),
                      dict(label="Buy-backs", verdict="early", verdictText="too early", total=18.0, trades=1, wins=1,
                           week=18.0, note=None)])
    (tmp_path / "weekscore" / "doc.json").write_text(json.dumps(doc))
    b = ps.block(tmp_path, now=datetime(2026, 11, 22, tzinfo=timezone.utc))
    assert "Swing desk plans: losing" in b and "Buy-backs" not in b and "switches are the owner's" in b
    assert ps.block(tmp_path, now=datetime(2026, 12, 5, tzinfo=timezone.utc)) is None
    assert ps.block(tmp_path, now=datetime(2026, 11, 20, 22, tzinfo=timezone.utc))   # age 0 is fresh
    doc["parts"][0]["candidate"] = True
    (tmp_path / "weekscore" / "doc.json").write_text(json.dumps(doc))
    b = ps.block(tmp_path, now=datetime(2026, 11, 22, tzinfo=timezone.utc))
    assert "your call" not in b and "the owner's decision" in b


def test_judges_read_the_graders(tmp_path):
    (tmp_path / "learned").mkdir()
    (tmp_path / "learned" / "trust.json").write_text(json.dumps(dict(
        at="2026-11-20T22:00:00+00:00", status="weak", long=dict(n=50, right=20, edge=-0.02),
        avoid=dict(n=40, right=28, hit=0.7))))
    j = {x["key"]: x for x in ps.judges(tmp_path, datetime(2026, 11, 21, tzinfo=timezone.utc))}
    assert j["claude_buys"]["verdict"] == "losing" and "20/50" in j["claude_buys"]["line"]
    assert j["claude_nos"]["verdict"] == "earning"


def test_bad_inputs_never_stop_the_page(tmp_path):
    (tmp_path / "learned").mkdir()
    (tmp_path / "learned" / "trust.json").write_text(json.dumps(dict(long=[1, 2], avoid="x")))
    d = ps.run(tmp_path, now=datetime(2026, 11, 20, 22, 0, tzinfo=timezone.utc), inputs=_inputs(),
               spy={"2026-11-13": 100.0, "2026-11-19": float("nan"), "2026-11-20": 101.0}, log=lambda *a: None)
    assert d["market"]["spyPct"] == 0.01
    json.loads((tmp_path / "weekscore" / "doc.json").read_text())        # valid JSON (no NaN)


def test_nothing_after_the_day_counted():
    fills = trade("A", "2026-11-17", "2026-11-19", 10, 12, "a1")
    own = {"a1": ("system", "swingdesk"), "a1s": ("system", "swingdesk")}
    doc = ps.build(fills, owners(own), None, {}, date(2026, 11, 18))
    p = doc["parts"][0]
    assert p["total"] == -1.0 and p["trades"] == 0                         # only the buy's fee by then


def _opt_inputs(snapshot_at):
    fills = [F("2026-11-17T15:00:00+00:00", "SPY", "BOT", 2, 1.5, ref=None, sec="OPT", exp="20261120", k=700,
               right="C", mult=100)]
    return dict(fills=fills, snapshot=dict(at=snapshot_at, all_positions=[]), quotes={}, closes={})


def test_an_option_expiring_on_friday_is_in_fridays_push(tmp_path):
    fri = datetime(2026, 11, 20, 22, 0, tzinfo=timezone.utc)                 # 17:00 New York, after the close
    r = Rem()
    d = ps.run(tmp_path, remote=r, now=fri, inputs=_opt_inputs("2026-11-20T21:58:00+00:00"), log=lambda *a: None)
    assert d["totals"]["week"] == -301.0 and len(r.pushes) == 1             # $300 premium + $1 fee
    rb = Rem()
    stale = ps.run(tmp_path / "b", remote=rb, now=fri, inputs=_opt_inputs("2026-11-20T15:00:00+00:00"),
                   log=lambda *a: None)
    assert stale["totals"]["week"] == -1.0 and rb.pushes == []             # stale snapshot: Friday's push waits
    mon = datetime(2026, 11, 23, 22, 0, tzinfo=timezone.utc)
    (tmp_path / "c").mkdir()
    ps.run(tmp_path / "c", remote=Rem(fail=True), now=fri, inputs=_opt_inputs("2026-11-20T15:00:00+00:00"),
           log=lambda *a: None)
    late = Rem()
    ps.run(tmp_path / "c", remote=late, now=mon, inputs=_opt_inputs("2026-11-23T21:58:00+00:00"), log=lambda *a: None)
    assert "−$301" in late.pushes[0][0]                                     # the late push has the expiry


def test_a_hand_run_never_makes_a_week_owed(tmp_path):
    sat = datetime(2026, 11, 21, 15, 0, tzinfo=timezone.utc)
    ps.run(tmp_path, remote=Rem(), now=sat, inputs=_inputs(), log=lambda *a: None, no_push=True)
    fri = datetime(2026, 11, 20, 22, 0, tzinfo=timezone.utc)
    ps.run(tmp_path, remote=Rem(), now=fri, inputs=_inputs(), log=lambda *a: None, no_push=True)   # CLI on Friday
    r = Rem()
    ps.run(tmp_path, remote=r, now=datetime(2026, 11, 23, 22, 0, tzinfo=timezone.utc), inputs=_inputs(),
           log=lambda *a: None)
    assert r.pushes == []


def test_a_losing_hedge_is_never_a_switch_off_candidate():
    fills, own = [], {}
    for i in range(10):
        fills += trade(f"H{i}", "2026-11-02", "2026-11-03", 10, 8, f"h{i}")
        own[f"h{i}"] = own[f"h{i}s"] = ("system", "hedge")
    p = ps.build(fills, owners(own), None, {}, date(2026, 11, 20))["parts"][0]
    assert p["verdict"] == "losing" and not p["candidate"] and p["note"] is None


def test_a_week_whose_friday_run_never_happened_goes_out_on_monday(tmp_path):
    wed = datetime(2026, 11, 18, 22, 0, tzinfo=timezone.utc)
    ps.run(tmp_path, remote=Rem(), now=wed, inputs=_inputs(), log=lambda *a: None)
    r = Rem()
    ps.run(tmp_path, remote=r, now=datetime(2026, 11, 23, 22, 0, tzinfo=timezone.utc), inputs=_inputs(),
           log=lambda *a: None)
    assert len(r.pushes) == 1 and r.pushes[0][0].startswith("Week of 16 Nov")
