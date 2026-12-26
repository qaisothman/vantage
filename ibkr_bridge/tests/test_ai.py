"""Claude on the server: API call + cost cap, JSON parsing, proposal reviews, triage, brief."""
import json
from types import SimpleNamespace

import pytest

from ibkr_bridge import ai
from ibkr_bridge.config import AIConfig


def cfg(tmp_path, **kw):
    # these tests pin the separate review path (its own answer format); the single decider's path is in
    # test_decide.py
    kw.setdefault("decide_mode", "off")
    return SimpleNamespace(ai=AIConfig(**kw), state_path=tmp_path)


def fake(text, inp=1000, out=200, searches=0, stop="end_turn"):
    def post(body, key):
        post.bodies.append(body)
        return {"content": [{"type": "text", "text": text,
                             "citations": [{"url": "https://reuters.com/x", "title": "Reuters"}]}],
                "usage": {"input_tokens": inp, "output_tokens": out, "server_tool_use": {"web_search_requests": searches}},
                "stop_reason": stop}
    post.bodies = []
    return post


def test_cost_and_spend_alerts_never_stop(tmp_path, monkeypatch):
    """The monthly line alerts; nothing stops or skips for cost."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    c = cfg(tmp_path, monthly_usd=0.05, day_alert_usd=0.04)
    sent = []
    monkeypatch.setattr("ibkr_bridge.remote.load_remote",
                        lambda cfg_: SimpleNamespace(alert=lambda *a, **k: sent.append(a)))
    r = ai.call(c, "review", "claude-sonnet-5-6", "sys", "hi", searches=2, post=fake("ok", 10000, 1000, 2))
    assert r["usd"] == pytest.approx(10000 * 2 / 1e6 + 1000 * 10 / 1e6 + 0.02)
    assert ai.usage(tmp_path)["usd"] == pytest.approx(r["usd"])
    assert any("over the $0 monthly line" in a[0] for a in sent) and any("today" in a[0] for a in sent)
    n = len(sent)
    r2 = ai.call(c, "review", "claude-sonnet-5-6", "sys", "hi", post=fake("still runs"))   # over the line: still runs
    assert r2["text"] == "still runs" and ai.can_run(c)
    assert len(sent) == n                                     # same lines: no repeat push


def test_budget_alert_lines():
    u = {"usd": 85.0, "jobs": {"review": {"usd": 60}}, "calls": 900, "days": {"2026-11-06": 10}}
    a = ai.budget_alerts(u, 100, 25, "2026-11-06")
    assert len(a) == 1 and "85%" in a[0][0]
    assert ai.budget_alerts(u, 100, 25, "2026-11-06") == []
    u["usd"] = 160.0
    a = ai.budget_alerts(u, 100, 25, "2026-11-06")
    assert len(a) == 1 and "over the $100" in a[0][0]           # 100% and +$50 crossed at once -> one push
    u["usd"], u["days"]["2026-11-06"] = 210.0, 50.0
    a = ai.budget_alerts(u, 100, 25, "2026-11-06")
    assert len(a) == 2 and "today: $50" in a[1][0]


def test_no_key_is_off(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(ai.AIOff):
        ai.call(cfg(tmp_path), "x", "claude-haiku-5-5", "s", "u")
    assert not ai.can_run(cfg(tmp_path))


def test_parse_json_fenced():
    assert ai.parse_json('Here:\n```json\n{"verdict": "ok"}\n```') == {"verdict": "ok"}
    assert ai.parse_json('[{"i": 0, "material": true}]')[0]["material"] is True


class Store:
    def __init__(self, ps):
        self.ps = ps

    def list(self, statuses=None, limit=100):
        return [p for p in self.ps if not statuses or p["status"] in statuses]


class Rem:
    def __init__(self):
        self.reviews, self.alerts, self.docs, self.notes = [], [], {}, []

    def review_save(self, pid, v, note):
        self.reviews.append((pid, v, note))

    def alert(self, *a, **kw):
        self.alerts.append(a)

    def publish(self, k, d):
        self.docs[k] = d

    def intel_recent(self):
        return []

    def intel_add(self, n):
        self.notes.append(n)


def test_review_live_only_once_and_push_on_skip(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    ps = [dict(id="a1", status="proposed", intent=dict(type="stock_buy", symbol="CAT", qty=1, limit=100.0, account="live")),
          dict(id="p1", status="proposed", intent=dict(type="stock_buy", symbol="CAT", qty=1, limit=100.0, account="paper"))]
    bridge = SimpleNamespace(cfg=cfg(tmp_path), store=Store(ps))
    rem = Rem()
    post = fake(json.dumps({"verdict": "skip", "note": "Reports tomorrow; implied move 10%.", "risk": "gap",
                            "sizing": "smaller"}))
    out = ai.review_pending(bridge, rem, post=post)
    assert [o["id"] for o in out] == ["a1"] and rem.reviews[0][1] == "skip"
    assert "Size: smaller" in rem.reviews[0][2] and rem.alerts and rem.alerts[0][0].startswith("Claude: skipped CAT")
    assert ai.review_pending(bridge, rem, post=post) == []          # never twice


def test_review_failure_stops_after_two(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    ps = [dict(id="a1", status="proposed", intent=dict(type="stock_buy", symbol="CAT", qty=1, limit=100.0, account="live"))]
    bridge = SimpleNamespace(cfg=cfg(tmp_path), store=Store(ps))
    for _ in range(2):
        ai.review_pending(bridge, Rem(), post=fake("not json"))
    assert "a1" in json.loads((tmp_path / "ai" / "reviews.json").read_text())


def test_triage_maps_indexes(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    items = [{"title": "Caterpillar raises guidance", "tickers": ["CAT"]},
             {"title": "5 stocks to buy now", "tickers": ["CAT"]}]
    v = ai.triage(cfg(tmp_path), items, post=fake('[{"i":0,"material":true,"direction":"bullish","why":"guidance up"},'
                                                  '{"i":1,"material":false}]'))
    assert v[0]["material"] and not v[1]["material"]


def test_brief_publishes_news_and_notes(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    doc = {"date": "2026-10-23", "headline": "Tech slides on rate fears", "mood": "risk-off", "sections": [],
           "forYourPositions": [{"symbol": "GOOGL", "action": "hold"}],
           "notes": [{"kind": "company", "title": "GOOGL capex up", "direction": "bearish", "tickers": ["GOOGL"]}]}
    rem = Rem()
    d = ai.brief(cfg(tmp_path), rem, "am", post=fake(json.dumps(doc), searches=10))
    assert rem.docs["news"]["headline"] == d["headline"] and "notes" not in rem.docs["news"]
    assert rem.notes[0]["title"] == "GOOGL capex up" and rem.alerts


def test_ladder_is_one_review_and_reused(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    mk = lambda i, n: dict(id=i, status="proposed", intent=dict(
        type="stock_buy", symbol="HD", qty=1, limit=100.0 - n, account="live",
        meta={"strategy": "ask", "ladder": "ask-HD"}))
    store = Store([mk("s1", 1), mk("s2", 2), mk("s3", 3)])
    bridge = SimpleNamespace(cfg=cfg(tmp_path), store=store)
    rem = Rem()
    post = fake(json.dumps({"verdict": "check", "note": "a report is near"}))
    out = ai.review_pending(bridge, rem, post=post)
    assert len(post.bodies) == 1 and len(out) == 3 and len(rem.reviews) == 3 and len(rem.alerts) == 1
    store.ps = [mk("t1", 1), mk("t2", 2)]                       # re-proposed next morning
    out = ai.review_pending(bridge, rem, post=post)
    assert len(post.bodies) == 1 and [o["verdict"] for o in out] == ["check", "check"] and len(rem.alerts) == 1


def test_pm_brief_only_when_needed(tmp_path):
    from datetime import date
    c = cfg(tmp_path)
    assert c.ai.pm_brief == "auto"                                       # only on days that need it
    assert ai.pm_brief_needed(c, date(2026, 10, 22)) is None
    c.ai.pm_brief = "always"
    assert ai.pm_brief_needed(c, date(2026, 10, 22)) == "always"
    assert ai.pm_brief_needed(c, date(2026, 10, 25)) is None            # Sunday
    c.ai.pm_brief = "auto"
    (tmp_path / "events").mkdir()
    (tmp_path / "events" / "doc.json").write_text(json.dumps({"macro": [
        {"date": "2026-10-22", "kind": "fomc", "title": "Fed decision", "impact": "high"}]}))
    assert ai.pm_brief_needed(c, date(2026, 10, 22)) == "Fed decision today"
    import shutil; shutil.rmtree(tmp_path / "events")
    (tmp_path / "events").mkdir()
    (tmp_path / "events" / "doc.json").write_text(json.dumps({"earnings": [
        {"symbol": "KO", "date": "2026-10-22", "when": "after close"}]}))
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({"all_positions": [
        {"symbol": "KO", "qty": 3, "sec_type": "STK", "avg_cost": 100}]}))
    assert ai.pm_brief_needed(c, date(2026, 10, 22)) == "KO reports"


def test_parse_salvages_cut_list():
    t = '```json\n[\n{"symbol":"A","date":"2026-11-01"},\n{"symbol":"B","date":"2026-11-02"},\n{"symbol":"C","da'
    assert [x["symbol"] for x in ai.parse_json(t, list)] == ["A", "B"]


def test_repair_cut_off_object():
    t = '```json\n{"headline": "x", "ideas": [{"symbol": "A", "why": "ok"}, {"symbol": "B", "why": "cut he'
    d = ai.parse_json(t, dict)
    assert d["headline"] == "x" and [i["symbol"] for i in d["ideas"]] == ["A"]


def _write(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj))


def test_every_prompt_gets_the_market_and_the_account(tmp_path):
    _write(tmp_path / "pulse" / "regime.json", {"state": "WAIT", "why": "VIX 30"})
    _write(tmp_path / "analysis" / "doc.json", {"market": {"notes": ["SPY: uptrend on the daily chart"]}})
    _write(tmp_path / "ibkr_live_snapshot.json", {"account": {"net_liq": 50_000, "cash": 20_000}})
    m = ai.market(tmp_path)
    assert (m["status"], m["why"], m["index"]) == ("WAIT", "VIX 30", ["SPY: uptrend on the daily chart"])
    assert m["realAccount"] == {"netLiq": 50_000, "cash": 20_000}


def test_the_chart_read_of_a_stock_has_no_sentiment(tmp_path):
    _write(tmp_path / "analysis" / "doc.json", {"symbols": {"CAT": {
        "price": 100, "bias": "range", "lines": ["Daily: downtrend", "Sentiment: greed (90/100)"],
        "sentiment": {"gauge": 90, "label": "greed"}}}})
    t = ai.symbol_context(tmp_path, "CAT")["technical"]
    assert "sentiment" not in t and t["lines"] == ["Daily: downtrend"]


class Bridge:
    """Takes every order."""

    def __init__(self):
        self.made = []

    def propose(self, it, now=None):
        self.made.append(it)
        return {"id": str(len(self.made)), "status": "proposed", "intent": it}


def test_prepared_orders_become_proposals_that_wait_for_the_tap(tmp_path):
    b = Bridge()
    lines = ai.place_orders(b, [dict(action="buy", symbol="KO", qty=2, limit=100, stop=90, tif="GTC", why="over its high"),
                                dict(action="buy", symbol="CAT", qty=1, limit=100)], "Set the orders", tmp_path)
    it = b.made[0]
    assert len(b.made) == 1 and it["type"] == "stock_buy" and it["account"] == "live" and it["tif"] == "GTC"
    assert it["stop"] == 90 and it["meta"]["strategy"] == "ask" and it["meta"]["asked"]
    assert "for your tap" in lines[0] and lines[1] == "CAT: skipped (a buy needs a stop)"


def test_a_buy_back_from_the_crash_plan_keeps_its_own_strategy(tmp_path):
    b = Bridge()
    ai.place_orders(b, [dict(action="buy", symbol="KO", qty=2, limit=100, stop=90, strategy="reentry",
                             meta_extra=dict(crash_buyback=True))], "Crash plan", tmp_path)
    m = b.made[0]["meta"]
    assert m["strategy"] == "reentry" and m["crash_buyback"] and not m["asked"]


# ------------------------------------------------------------- an outage is not an answer
CREDIT = ('Anthropic API 400: {"type":"error","error":{"type":"invalid_request_error",'
          '"message":"Your credit balance is too low to')


def _live(pid="a1", **kw):
    return dict(id=pid, status="proposed", intent=dict(type="stock_buy", symbol="CAT", qty=1, limit=100.0, account="live",
                                                      meta=kw.pop("meta", {})), **kw)


def _down(body, key):
    raise RuntimeError(CREDIT)


def test_a_review_that_failed_in_an_outage_is_asked_again(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    ps = [_live(), dict(_live("a2"), intent=dict(_live()["intent"], symbol="KO"))]
    bridge = SimpleNamespace(cfg=cfg(tmp_path), store=Store(ps))
    calls = []
    for _ in range(4):
        ai.review_pending(bridge, Rem(), post=lambda b, k: calls.append(1) or _down(b, k))
    assert len(calls) == 4                                                     # one failing call a pass, not one per order
    assert not (tmp_path / "ai" / "reviews.json").exists() and not (tmp_path / "ai" / "review_fail.json").exists()
    post = fake(json.dumps({"verdict": "ok", "note": "fine"}))
    assert len(ai.review_pending(bridge, Rem(), post=post)) == 2


def test_reviews_lost_in_an_outage_are_asked_again(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    (tmp_path / "ai").mkdir()
    (tmp_path / "ai" / "reviews.json").write_text(json.dumps({
        "a1": dict(at="2026-11-27T16:11-05:00", verdict=None, note="review failed: " + CREDIT, symbol="CAT"),
        "a2": dict(at="2026-11-27T16:11-05:00", verdict=None, note="review failed: not json", symbol="KO")}))
    (tmp_path / "ai" / "review_fail.json").write_text(json.dumps({"CAT": 7, "KO": 2}))
    ps = [_live(), dict(_live("a2"), intent=dict(_live()["intent"], symbol="KO"))]
    bridge = SimpleNamespace(cfg=cfg(tmp_path), store=Store(ps))
    out = ai.review_pending(bridge, Rem(), post=fake(json.dumps({"verdict": "ok", "note": "fine"})))
    assert [o["id"] for o in out] == ["a1"]                                    # the other one was really answered
    assert json.loads((tmp_path / "ai" / "review_fail.json").read_text()) == {"KO": 2}     # answered: from zero again


def test_who_still_needs_a_review(tmp_path):
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    iso = lambda h: (now + timedelta(hours=h)).isoformat()
    w = lambda p, done=None: bool(ai.review_todo(tmp_path, Store([p]), done or {}, now))
    assert w(_live(expires_at=iso(2))) and w(_live())
    assert not w(_live(expires_at=iso(-1)))                                     # expired, only not swept yet
    assert not w(_live(meta={"desk_pending": True})) and not w(_live(meta={"needs_tap": True}))
    assert not w(dict(_live(), intent=dict(_live()["intent"], account="paper")))
    fresh = datetime.now(ai.ET).isoformat(timespec="minutes")
    assert not w(_live(), {"a1": dict(verdict="ok", at=fresh)})
    assert not w(_live(), {"a1": dict(verdict=None, note="review failed: x")})
    assert w(_live(), {"a1": dict(verdict=None, note="review failed: " + CREDIT)})
    assert w(_live(), {"a1": dict(verdict=None, note="review failed: " + LIMIT[:120])})
    assert not w(_live(), {"a1": dict(verdict="skip", note="review failed: " + CREDIT, at=fresh)})


LIMIT = ('Anthropic API 400: {"type":"error","error":{"type":"invalid_request_error","message":"You have reached your '
         'specified API usage limits."}}')


def _at(monkeypatch, *a):
    from datetime import datetime as real

    class D(real):
        @classmethod
        def now(cls, tz=None):
            return cls(*a, tzinfo=ai.ET).astimezone(tz or ai.ET)
    monkeypatch.setattr(ai, "datetime", D)


@pytest.mark.parametrize("when,at,again", [((2026, 11, 30, 9, 24), "2026-11-29T18:00-05:00", False),
                                           ((2026, 11, 30, 9, 26), "2026-11-29T18:00-05:00", True),
                                           ((2026, 11, 30, 11, 0), "2026-11-30T10:00-05:00", False),
                                           ((2026, 11, 30, 15, 0), "2026-11-30T10:00-05:00", True),
                                           ((2026, 11, 28, 12, 0), "2026-11-27T10:00-05:00", False),     # Saturday
                                           ((2026, 12, 25, 12, 0), "2026-12-24T10:00-05:00", False)])    # Christmas
def test_a_fresh_look_starts_a_run_by_itself(tmp_path, monkeypatch, when, at, again):
    _at(monkeypatch, *when)
    monkeypatch.setattr("ibkr_bridge.newsmind.stale_since", lambda *a, **k: None)
    todo = lambda p, **k: ai.review_todo(tmp_path, Store([p]), {"a1": dict(verdict="ok", at=at, **k)})
    assert bool(todo(_live())) is again
    if again:
        assert not todo(_live(), fixed=True)
        assert not todo(_live(meta={"needs_tap": True})) and not todo(_live(meta={"desk_pending": True}))
        assert not todo(_live(expires_at="2026-11-20T21:00:00+00:00"))          # expired: never looked at again either


def test_material_news_and_a_desk_orders_move_start_a_run(tmp_path, monkeypatch):
    _at(monkeypatch, 2026, 11, 30, 11, 0)
    done = {"a1": dict(verdict="ok", at="2026-11-30T10:05-05:00")}
    news = [None]
    monkeypatch.setattr("ibkr_bridge.newsmind.stale_since", lambda *a, **k: news[0])
    assert not ai.review_todo(tmp_path, Store([_live()]), done)
    news[0] = "2026-11-30T10:58-05:00"
    assert ai.review_todo(tmp_path, Store([_live()]), done)
    done["a1"]["desk"] = True
    for moved in (False, True):
        monkeypatch.setattr("ibkr_bridge.decide.moved", lambda *a, m=moved: m)
        assert bool(ai.review_todo(tmp_path, Store([_live()]), done)) is moved


def test_an_expired_order_is_never_made_alive_again(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    (tmp_path / "ai").mkdir()
    (tmp_path / "ai" / "reviews.json").write_text(json.dumps({"a1": dict(verdict="ok", at="2026-11-20T10:00-05:00")}))
    bridge = SimpleNamespace(cfg=cfg(tmp_path), store=Store([_live(expires_at="2026-11-21T00:00:00+00:00")]))
    assert ai.review_pending(bridge, Rem(), post=lambda *a: 1 / 0) == []


@pytest.mark.parametrize("exc", [TimeoutError("timed out"), OSError("disk"), RuntimeError("the read timed out"),
                                 ValueError("no JSON in Claude's answer: in connection with the merger")])
def test_a_slow_or_unreadable_answer_counts_and_never_blocks_the_others(tmp_path, monkeypatch, exc):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    ps = [_live(), dict(_live("a2"), intent=dict(_live()["intent"], symbol="KO"))]
    bridge = SimpleNamespace(cfg=cfg(tmp_path), store=Store(ps))
    calls = []

    def post(body, key):
        calls.append("KO" if "ABOUT KO" in str(body["messages"]) else "CAT")
        if calls[-1] == "CAT":
            raise type(exc)(*exc.args)                                           # (a kept traceback would keep the lock)
        return fake(json.dumps({"verdict": "ok", "note": "fine"}))(body, key)
    for _ in range(5):
        ai.review_pending(bridge, Rem(), post=post)
    done = json.loads((tmp_path / "ai" / "reviews.json").read_text())
    assert done["a2"]["verdict"] == "ok" and done["a1"]["verdict"] is None and calls.count("CAT") == 2


@pytest.mark.parametrize("exc", [RuntimeError("Anthropic API 529: overloaded"), RuntimeError("Anthropic API 429: slow down"),
                                 ConnectionRefusedError("refused"), RuntimeError(CREDIT), RuntimeError(LIMIT)])
def test_what_counts_as_an_outage(exc):
    assert ai.no_answer(exc)


def test_a_bad_request_is_an_answer():
    import urllib.error
    assert not ai.no_answer(RuntimeError("Anthropic API 400: messages.4: user messages must have non-empty content"))
    assert ai.no_answer(urllib.error.URLError("timed out")) and ai.no_answer(urllib.error.URLError("refused"))
    assert ai.no_answer(ai.AIOff("key refused"))
    assert not ai.no_answer(ValueError("no JSON in Claude's answer: Anthropic API 529 was mentioned"))
    assert not ai.no_answer(TimeoutError("Anthropic API 529"))


def test_an_older_ok_places_nothing_while_its_fresh_look_cannot_be_made(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    _at(monkeypatch, 2026, 11, 30, 15, 0)
    monkeypatch.setattr("ibkr_bridge.newsmind.stale_since", lambda *a, **k: None)
    (tmp_path / "ai").mkdir()
    rv = tmp_path / "ai" / "reviews.json"
    rv.write_text(json.dumps({"a1": dict(verdict="ok", at="2026-11-30T10:00-05:00", symbol="CAT")}))
    bridge = SimpleNamespace(cfg=cfg(tmp_path), store=Store([_live()]))
    ai.review_pending(bridge, Rem(), post=_down)
    assert json.loads(rv.read_text())["a1"]["verdict"] is None
    assert ai.review_todo(tmp_path, bridge.store, json.loads(rv.read_text()))   # asked again when it is back
    rem = Rem()
    ai.review_pending(bridge, rem, post=fake(json.dumps({"verdict": "ok", "note": "fine"})))
    assert json.loads(rv.read_text())["a1"]["verdict"] == "ok"
    assert not [a for a in rem.alerts if "re-checked" in str(a)]                # its first answer, not a re-check


def test_the_one_decider_path_treats_an_outage_the_same(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    bridge = SimpleNamespace(cfg=cfg(tmp_path, decide_mode="on"), store=Store([_live()]))
    for _ in range(3):
        ai.review_pending(bridge, Rem(), post=_down)
    assert not (tmp_path / "ai" / "reviews.json").exists()


def test_the_watcher_asks_the_same_list():
    import inspect
    from ibkr_bridge import jobs
    assert "not resting(self.state) and review_todo(" in inspect.getsource(jobs)


def test_after_its_own_outage_the_next_automatic_review_rests(tmp_path):
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)
    (tmp_path / "ai").mkdir()
    assert not ai.resting(tmp_path, now)
    for m, n, yes in ((1, 1, True), (2, 1, True), (4, 1, False), (4, 2, True), (14, 2, True), (14, 9, True), (16, 9, False),
                      (-5, 2, False), (2, None, True)):
        (tmp_path / "ai" / "review_out.json").write_text(json.dumps(dict(at=(now - timedelta(minutes=m)).isoformat(), n=n)))
        assert ai.resting(tmp_path, now) is yes, (m, n)
    (tmp_path / "ai" / "review_out.json").write_text("{}")
    assert not ai.resting(tmp_path, now)


def test_an_outage_after_a_paid_half_rests_too(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    ai._health_note(tmp_path, True, "anthropic")                                # every other call works
    bridge = SimpleNamespace(cfg=cfg(tmp_path), store=Store([_live()]))
    ai.review_pending(bridge, Rem(), post=_down)
    assert ai.resting(tmp_path)


def _due(tmp_path, monkeypatch, *ids):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    _at(monkeypatch, 2026, 11, 30, 15, 0)
    monkeypatch.setattr("ibkr_bridge.newsmind.stale_since", lambda *a, **k: None)
    (tmp_path / "ai").mkdir()
    rv = tmp_path / "ai" / "reviews.json"
    rv.write_text(json.dumps({i: dict(verdict="ok", at="2026-11-30T10:00-05:00", symbol=s, strategy="stock_buy")
                              for i, s in ids}))
    ps = [dict(_live(i), intent=dict(_live()["intent"], symbol=s)) for i, s in ids]
    return SimpleNamespace(cfg=cfg(tmp_path), store=Store(ps)), rv


@pytest.mark.parametrize("exc", [ConnectionRefusedError(111, "Connection refused"), "url", "dns", "off",
                                 RuntimeError(CREDIT)])
def test_one_network_blip_never_leaves_an_order_without_a_review(tmp_path, monkeypatch, exc):
    import urllib.error
    bridge, rv = _due(tmp_path, monkeypatch, ("a1", "CAT"), ("a2", "KO"))
    e = {"url": urllib.error.URLError("timed out"), "dns": urllib.error.URLError(OSError(-3, "name resolution")),
         "off": ai.AIOff("key refused (401)")}.get(exc, exc) if isinstance(exc, str) else exc

    def post(body, key):
        raise type(e)(*e.args)
    try:
        ai.review_pending(bridge, Rem(), post=post)
    except ai.AIOff:
        pass
    done = json.loads(rv.read_text())
    assert all(v["verdict"] is None and ai.unanswered(v) for v in done.values())
    assert len(ai.review_todo(tmp_path, bridge.store, done)) == 2
    out = ai.review_pending(bridge, Rem(), post=fake(json.dumps({"verdict": "ok", "note": "fine"})))
    assert len(out) == 2 and not any(ai.unanswered(v) for v in json.loads(rv.read_text()).values())


def test_an_answer_from_this_run_is_never_wiped_by_the_next_symbols_outage(tmp_path, monkeypatch):
    bridge, rv = _due(tmp_path, monkeypatch, ("a1", "CAT"), ("a2", "KO"))

    def post(body, key):
        if "ABOUT KO" in str(body["messages"]):
            raise RuntimeError(CREDIT)
        return fake(json.dumps({"verdict": "ok", "note": "fresh"}))(body, key)
    ai.review_pending(bridge, Rem(), post=post)
    done = json.loads(rv.read_text())
    assert done["a1"]["verdict"] == "ok" and "fresh" in done["a1"]["note"] and done["a2"]["verdict"] is None


def test_a_fresh_look_is_never_answered_by_the_old_verdict(tmp_path, monkeypatch):
    bridge, rv = _due(tmp_path, monkeypatch, ("a1", "CAT"))
    rv.write_text(json.dumps({"a1": dict(verdict="ok", at="2026-11-30T14:10-05:00", symbol="CAT", strategy="stock_buy",
                                         desk=True, px=100)}))
    monkeypatch.setattr("ibkr_bridge.decide.moved", lambda *a: True)
    calls = []

    def post(body, key):
        calls.append(1)
        return fake(json.dumps({"verdict": "check", "note": "the news changes it"}))(body, key)
    out = ai.review_pending(bridge, Rem(), post=post)
    assert len(calls) == 1 and out[0]["verdict"] == "check"
    # a NEW order on the same name may still reuse a fresh answer
    bridge.store.ps.append(_live("a9"))
    ai.review_pending(bridge, Rem(), post=post)
    assert len(calls) == 1 and json.loads(rv.read_text())["a9"]["reused"]


@pytest.mark.parametrize("at,again", [("10:20", False), ("10:10", True)])
def test_a_name_in_the_news_all_day_is_not_looked_at_for_every_story(tmp_path, monkeypatch, at, again):
    _at(monkeypatch, 2026, 11, 30, 11, 0)
    monkeypatch.setattr("ibkr_bridge.newsmind.stale_since", lambda *a, **k: "2026-11-30T10:59-05:00")
    assert bool(ai.review_todo(tmp_path, Store([_live()]), {"a1": dict(verdict="ok", at=f"2026-11-30T{at}-05:00")})) is again


def test_outages_in_a_row_are_counted_and_an_answer_ends_them(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    bridge = SimpleNamespace(cfg=cfg(tmp_path), store=Store([_live()]))
    f = tmp_path / "ai" / "review_out.json"
    for n in (1, 2, 3):
        ai.review_pending(bridge, Rem(), post=_down)
        assert json.loads(f.read_text())["n"] == n
    ai.review_pending(bridge, Rem(), post=fake(json.dumps({"verdict": "ok", "note": "fine"})))
    assert not f.exists()


def test_after_an_outage_a_siblings_old_verdict_is_still_no_answer(tmp_path, monkeypatch):
    bridge, rv = _due(tmp_path, monkeypatch, ("a1", "CAT"), ("a2", "CAT"))
    rv.write_text(json.dumps({"a1": dict(verdict=None, unreached=True, note="review failed: x", symbol="CAT",
                                         strategy="stock_buy",
                                         at="2026-11-30T14:40-05:00"),
                              "a2": dict(verdict="skip", at="2026-11-30T14:30-05:00", symbol="CAT", strategy="stock_buy",
                                         note="old")}))
    calls = []

    def post(body, key):
        calls.append(1)
        return fake(json.dumps({"verdict": "ok", "note": "fresh"}))(body, key)
    ai.review_pending(bridge, Rem(), post=post)
    assert calls and json.loads(rv.read_text())["a1"]["verdict"] == "ok"


def test_an_order_given_up_in_this_run_is_not_brought_back(tmp_path, monkeypatch):
    bridge, rv = _due(tmp_path, monkeypatch, ("a1", "CAT"), ("a2", "KO"))
    (tmp_path / "ai" / "review_fail.json").write_text(json.dumps({"CAT": 1}))

    def post(body, key):
        raise RuntimeError(CREDIT) if "ABOUT KO" in str(body["messages"]) else TimeoutError("slow")
    ai.review_pending(bridge, Rem(), post=post)
    done = json.loads(rv.read_text())
    assert not ai.unanswered(done["a1"]) and ai.unanswered(done["a2"])
