"""Claude's 'ok' counts only as far as its graded record earns (trust.py)."""
import json
from datetime import date, datetime, timedelta, timezone

from ibkr_bridge import ruleset, standing, trust

DAYS = [(date(2026, 10, 1) + timedelta(days=i)) for i in range(70)]
DAYS = [d.isoformat() for d in DAYS if d.weekday() < 5]
NOW = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)


def flat(px=100.0):
    return {d: px for d in DAYS}


def moving(px, day, pct):
    """flat until `day`, then a one-step move of pct."""
    return {d: (px if d <= day else px * (1 + pct)) for d in DAYS}


BUY = dict(type="stock_buy", account="live", purpose="sleeve", symbol="X", qty=10, limit=100.0,
           meta=dict(strategy="claude"))


def intents(mapping):
    return lambda pid: mapping.get(pid)


def test_only_real_stock_buys_count_and_one_call_per_stock_day():
    rows = [dict(role="review", symbol="A", verdict="ok", at=f"{DAYS[5]}T15:00:00+00:00", refs=["p1"]),
            dict(role="desk", symbol="A", verdict="take", at=f"{DAYS[5]}T16:00:00+00:00", refs=["p1"]),  # same idea
            dict(role="review", symbol="B", verdict="ok", at=f"{DAYS[5]}T15:00:00+00:00", refs=["p2"]),   # a sell
            dict(role="review", symbol="C", verdict="skip", at=f"{DAYS[5]}T15:00:00+00:00", refs=["p3"]),
            dict(role="review", symbol="D", verdict="ok", at=f"{DAYS[5]}T15:00:00+00:00", refs=["p4"]),   # a long-term fund
            dict(role="team:quant", symbol="E", verdict="ok", at=f"{DAYS[5]}T15:00:00+00:00", refs=["p5"]),
            dict(role="decide:review", symbol="F", verdict="take", at=f"{DAYS[5]}T15:00:00+00:00", refs=["p6"]),
            dict(role="autojudge", symbol="VTI", verdict="buy", at=f"{DAYS[5]}T15:00:00+00:00", refs=["p7"]),
            dict(role="autojudge", symbol="G", verdict="buy", at=f"{DAYS[5]}T15:00:00+00:00", refs=["p8"]),
            dict(role="desk", symbol="H", verdict="take", at=f"{DAYS[5]}T15:00:00+00:00", refs=["p9"]),
            dict(role="review", symbol="A", verdict="ok", at=f"{DAYS[6]}T15:00:00+00:00", refs=["p1"])]  # GTC re-review
    its = intents({"p1": BUY, "p2": {**BUY, "type": "stock_sell"}, "p3": BUY,
                   "p4": {**BUY, "symbol": "VTI"}, "p5": BUY, "p6": BUY,
                   "p7": {**BUY, "purpose": "core"},                                       # the long-term plan
                   "p8": {**BUY, "meta": dict(strategy="ask", asked=True)},                # the owner's own ask
                   "p9": {**BUY, "meta": dict(strategy="claude", check=True)}})            # prepared in "Check a trade"
    calls = trust.buy_calls(rows, its, "2026-01-01")
    assert sorted((c["symbol"], c["side"]) for c in calls) == [("A", "long"), ("C", "avoid")]


def test_a_fix_that_waits_is_a_no_and_a_real_fix_is_a_buy():
    rv = {"p1": dict(verdict="fix", at=f"{DAYS[5]}T15:00:00+00:00", symbol="A", adjust=dict(wait_until="2026-11-30")),
          "p2": dict(verdict="fix", at=f"{DAYS[5]}T15:00:00+00:00", symbol="B", adjust=dict(limit=95.0)),
          "p3": dict(verdict="ok", at=f"{DAYS[5]}T15:00:00+00:00", symbol="C", reused=True)}
    calls = trust.buy_calls(trust.review_rows(rv), lambda pid: BUY, "2026-01-01")
    assert sorted((c["symbol"], c["side"]) for c in calls) == [("A", "avoid"), ("B", "long")]


def test_grading_and_status():
    day = DAYS[5]
    bars = {"SPY": flat(), "W": moving(100, day, 0.05), "L": moving(100, day, -0.05)}
    calls = [dict(symbol="W" if i % 3 == 0 else "L", day=day, side="long", role="review") for i in range(30)]
    g = trust.grade(calls, bars)
    s = trust.summarize(g)
    assert s["long"]["n"] == 30 and s["long"]["right"] == 10 and s["status"] == "weak"
    assert "Status WEAK" in s["line"]
    good = trust.summarize(trust.grade([{**c, "symbol": "W"} for c in calls], bars))
    assert good["status"] == "good"
    few = trust.summarize(trust.grade(calls[:10], bars))
    assert few["status"] == "unproven"
    late = trust.grade([dict(symbol="W", day=DAYS[-3], side="long", role="review")], bars)
    assert late == []                                                           # 10 sessions haven't passed


def _write(tmp_path, status, at=None, n=100, right=40):
    (tmp_path / "learned").mkdir(exist_ok=True)
    (tmp_path / "learned" / "trust.json").write_text(json.dumps(dict(
        at=(at or NOW).isoformat(), status=status, long=dict(n=n, right=right, hit=right / n),
        line="Your BUY calls on real stocks …")))


def _reviewed_ok(tmp_path, pid="p1"):
    (tmp_path / "ai").mkdir(exist_ok=True)
    (tmp_path / "ai" / "reviews.json").write_text(json.dumps({pid: dict(verdict="ok", at=NOW.isoformat())}))


def test_weak_record_stops_an_ok_from_sending_a_buy(tmp_path):
    _reviewed_ok(tmp_path)
    p = dict(id="p1", intent=BUY, created_at=NOW.isoformat())
    assert standing.sure_gate(tmp_path, p, NOW) is None                        # no record yet: ok stands
    _write(tmp_path, "weak")
    why = standing.sure_gate(tmp_path, p, NOW)
    assert why and "40/100" in why and "your tap" in why
    _write(tmp_path, "good")
    assert standing.sure_gate(tmp_path, p, NOW) is None
    _write(tmp_path, "weak", at=NOW - timedelta(days=5))                        # stale record: never blocks
    assert standing.sure_gate(tmp_path, p, NOW) is None


def test_what_claude_did_not_pick_passes_a_weak_record(tmp_path):
    _write(tmp_path, "weak")
    for it in ({**BUY, "meta": dict(strategy="ask", asked=True)}, {**BUY, "symbol": "VTI"}, {**BUY, "type": "stock_sell"},
               {**BUY, "account": "paper"}):
        assert trust.gate(tmp_path, it, NOW) is None, it
    assert trust.gate(tmp_path, BUY, NOW)


def test_claude_sees_its_record(tmp_path):
    _write(tmp_path, "weak", at=datetime.now(timezone.utc))                     # real clock: ruleset reads "now"
    assert "YOUR GRADED RECORD" in ruleset.text(tmp_path)


def test_update_reads_reviews_and_the_decision_log(tmp_path):
    day = DAYS[5]
    (tmp_path / "ai").mkdir()
    (tmp_path / "ai" / "reviews.json").write_text(json.dumps(
        {f"p{i}": dict(verdict="ok", at=f"{day}T15:00:00+00:00", symbol=f"S{i}") for i in range(25)}))
    bars = {"SPY": flat(), **{f"S{i}": moving(100, day, -0.03) for i in range(25)}}
    out = trust.update(tmp_path, today=date(2026, 11, 22), log=lambda *a: None,
                       fetch=lambda syms, state, today: bars, intent_of=lambda pid: {**BUY, "symbol": pid})
    assert out["doc"]["status"] == "weak" and out["doc"]["long"]["n"] == 25
    assert json.loads((tmp_path / "learned" / "trust.json").read_text())["status"] == "weak"


def test_once_weak_it_needs_a_clearly_better_record_to_lift():
    middle = dict(n=40, shrunk=0.47, edge=0.002)
    assert trust.status_of(middle) == "unproven" and trust.status_of(middle, "weak") == "weak"
    assert trust.status_of(dict(n=40, shrunk=0.52, edge=0.003), "weak") == "unproven"


def test_a_failed_download_keeps_the_record_untouched_and_it_still_goes_stale(tmp_path):
    then = datetime.now(timezone.utc) - timedelta(days=1)
    _write(tmp_path, "weak", at=then, n=100, right=40)
    day = DAYS[5]
    (tmp_path / "ai").mkdir()
    (tmp_path / "ai" / "reviews.json").write_text(json.dumps(
        {f"p{i}": dict(verdict="ok", at=f"{day}T15:00:00+00:00", symbol=f"S{i}") for i in range(25)}))
    out = trust.update(tmp_path, today=date(2026, 11, 22), log=lambda *a: None,
                       fetch=lambda syms, state, today: {}, intent_of=lambda pid: BUY)
    assert out["skipped"] == "no price data"
    kept = json.loads((tmp_path / "learned" / "trust.json").read_text())
    assert kept["status"] == "weak" and kept["at"] == then.isoformat()       # date not refreshed: goes stale


def test_claude_own_orders_with_a_ladder_tag_are_held(tmp_path):
    _write(tmp_path, "weak")
    placed = {**BUY, "meta": dict(strategy="ask", asked=True, auto=True, ladder="ask-KO-2026-11-23",
                                  claude_decided=True)}                       # what ai.place_orders makes
    assert trust.gate(tmp_path, placed, NOW)
    rows = [dict(role="autojudge", symbol="X", verdict="buy", at=f"{DAYS[5]}T15:00:00+00:00", refs=["r1"]),
            dict(role="dispatcher", symbol="Y", verdict="buy", at=f"{DAYS[5]}T15:00:00+00:00", refs=["r2"])]
    rung = {**BUY, "meta": dict(strategy="ask", ladder="ask-X-2026-11-20")}
    calls = trust.buy_calls(rows, intents({"r1": rung, "r2": placed}), "2026-01-01")
    assert [c["symbol"] for c in calls] == ["Y"]                               # the last check of a ladder: not a pick


def test_an_error_in_the_record_never_blocks(tmp_path, monkeypatch):
    _reviewed_ok(tmp_path)
    _write(tmp_path, "weak")

    def boom(*a, **k):
        raise RuntimeError("bad file")
    monkeypatch.setattr(trust, "gate", boom)
    assert standing.sure_gate(tmp_path, dict(id="p1", intent=BUY, created_at=NOW.isoformat()), NOW) is None


def test_held_buys_are_in_the_reminder_push():
    import inspect
    from ibkr_bridge import ai
    assert "_held(bridge.cfg.state_path" in inspect.getsource(ai.remind)
