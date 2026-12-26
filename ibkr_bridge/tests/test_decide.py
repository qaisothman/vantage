"""The one decider (decide.py): one schema for every seat, the shadow run next to the present path, and its report."""
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from ibkr_bridge import ai, decide
from ibkr_bridge.config import Config

NOW = datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc)


def cfg_for(tmp_path, mode="shadow"):
    c = Config(state_dir=str(tmp_path))
    c.ai.decide_mode = mode
    c.ai.decide_roles = ("review", "autojudge", "desk")
    return c


def claude(answer):
    seen = []

    def post(body, key):
        seen.append(body)
        text = answer(body) if callable(answer) else answer
        return {"content": [{"type": "text", "text": text if isinstance(text, str) else json.dumps(text)}],
                "stop_reason": "end_turn", "usage": {"input_tokens": 1000, "output_tokens": 100}}
    post.seen = seen
    return post


def test_one_schema_for_every_seat(tmp_path):
    from ibkr_bridge import autojudge, desk
    cfg = cfg_for(tmp_path)
    for role, brief in (("review", ai.REVIEW_SYSTEM), ("autojudge", autojudge.SYSTEM), ("desk", desk.DESK)):
        s = decide.system(role)
        assert s.startswith(decide.CORE) and brief in s and f"YOUR SEAT NOW: {role}" in s
    with pytest.raises(ValueError):
        decide.system("chat")
    post = claude({"verdict": "fix", "confidence": 0.7, "why": "a lower bid", "adjust": {"limit": 99.0, "qty_factor": 1.0},
                   "thesisUpdate": {"invalid_below": 90.0, "note": "under the 200-day"}})
    d = decide.one(cfg, "review", "VZ", "PROPOSAL …", post=post)
    assert d["verdict"] == "fix" and d["confidence"] == 0.7 and d["adjust"] == {"limit": 99.0}
    assert d["thesisUpdate"] == {"invalid_below": 90.0, "note": "under the 200-day"} and d["usd"] > 0
    assert post.seen[0]["system"][0]["text"].startswith(decide.CORE[:80])
    many = decide.decide(cfg, "desk", "DESK", "ideas", post=claude(
        {"decisions": [{"id": "a1", "verdict": "take", "confidence": "high", "why": "best of the three"},
                       {"id": "b2", "verdict": "drop", "why": "same bet as a1"}], "summary": "took one"}))
    assert [(x["id"], x["verdict"]) for x in many["decisions"]] == [("a1", "take"), ("b2", "skip")]
    assert many["decisions"][0]["confidence"] == 0.85 and many["summary"] == "took one"


def test_unreadable_or_empty_answers_never_become_a_take():
    assert decide.clean(None)["verdict"] == "wait"
    assert decide.clean({"verdict": "maybe"})["verdict"] == "wait"
    assert decide.clean({"verdict": "fix", "why": "smaller"})["verdict"] == "wait"       # a fix needs a change
    assert decide.clean({"verdict": "ok"})["verdict"] == "take"                           # the words of the other prompts
    assert decide.clean({"verdict": "no", "why": "x"})["verdict"] == "skip"
    assert decide.clean({"verdict": "take", "confidence": 7})["confidence"] == 1.0


def test_translation_back_to_each_role():
    now_et = datetime(2026, 11, 10, 10, 0, tzinfo=decide.ET)
    take = decide.clean({"verdict": "take", "why": "fine"})
    fix = decide.clean({"verdict": "fix", "why": "lower", "adjust": {"limit": 99.0, "tif": "GTC"}})
    wait = decide.clean({"verdict": "wait", "why": "FOMC", "adjust": {"wait_until": "14:30"}})
    skip = decide.clean({"verdict": "skip", "why": "story broke", "id": "p9"})
    assert decide.to_review(take) == ("ok", {}, "fine")
    assert decide.to_review(fix) == ("fix", {"limit": 99.0, "tif": "GTC"}, "lower")
    assert decide.to_review(wait, now_et) == ("fix", {"wait_until": "2026-11-11"}, "FOMC")   # the review waits in days
    assert decide.to_review(skip)[0] == "skip"
    assert decide.to_desk(fix) == {"id": None, "why": "lower", "action": "take", "limit": 99.0, "tif": "GTC"}
    assert decide.to_desk(wait)["action"] == "wait" and decide.to_desk(wait)["until"] == "14:30"
    assert decide.to_desk(skip) == {"id": "p9", "why": "story broke", "action": "drop"}
    assert decide.to_door(take) == (True, "fine")
    assert decide.to_door(fix)[0] is False and decide.to_door(wait)[0] is False            # only a clean take places
    old = (("ok", None), ("fix", {"limit": 1}), ("fix", {"wait_until": "x"}), ("check", None), ("skip", None))
    assert [decide.from_old("review", v, a) for v, a in old] == ["take", "fix", "wait", "wait", "skip"]
    assert [decide.from_old("desk", v) for v in ("take", "wait", "drop")] == ["take", "wait", "skip"]
    assert decide.from_old("autojudge", "ok") == "take" and decide.from_old("autojudge", False) == "skip"


def test_thesis_update_is_applied_and_the_owners_fields_stay_theirs(tmp_path):
    from ibkr_bridge import mind
    mind.upsert(tmp_path, "CAT", "swingdesk", status="open", why="a close above the 20-day high", now=NOW)
    mind.upsert(tmp_path, "CAT", "Owner (chat)", why="orders are growing", now=NOW)
    d = decide.clean({"verdict": "take", "why": "ok", "thesisUpdate": {
        "why": "trim it", "invalid_below": 90, "do_not": ["add"]}})
    r = decide.apply_thesis(tmp_path, "CAT", "review", d)
    t = mind.get(tmp_path, "CAT")
    assert r["kept"] == ["why"] and t["why"] == "orders are growing" and t["invalidation"]["below"] == 90.0
    assert t["doNot"][0]["tag"] == "add" and t["doNot"][0]["by"] == "claude (review)"
    assert decide.apply_thesis(tmp_path, "NOPE", "review", d) is None
    assert decide.apply_thesis(tmp_path, "CAT", "review", decide.clean({"verdict": "take"})) is None


def test_desk_decisions_are_looked_at_again_only_when_something_moved(tmp_path):
    entry = dict(at="2026-11-10T10:00", px=100.0, desk=True, verdict="ok")
    it = dict(symbol="LIN")
    assert decide.moved(tmp_path, entry, it) is None                                     # no quotes, no news
    (tmp_path / "stream").mkdir()
    q = lambda px: (tmp_path / "stream" / "quotes.json").write_text(json.dumps(
        {"ts": time.time(), "quotes": {"LIN": {"last": px}}}))
    q(101.5)
    assert decide.moved(tmp_path, entry, it) is None and decide.price_now(tmp_path, it) == 101.5
    q(96.0)
    assert "price moved -4.0%" in decide.moved(tmp_path, entry, it)
    q(100.5)
    (tmp_path / "news").mkdir()
    (tmp_path / "news" / "stale.json").write_text(json.dumps({"LIN": "2026-11-10T11:30"}))
    assert "material news" in decide.moved(tmp_path, entry, it)


def test_shadow_queue_run_log_and_report(tmp_path):
    cfg = cfg_for(tmp_path)
    t0 = NOW
    decide.queue_shadow(cfg, "review", "LIN", "PROPOSAL LIN", dict(verdict="ok", usd=0.06), refs=["p1"], searches=4, now=t0)
    decide.queue_shadow(cfg, "review", "KO", "PROPOSAL KO",
                        dict(verdict="fix", adjust={"wait_until": "2026-11-12"}, usd=0.05), refs=["p2"], now=t0)
    decide.queue_shadow(cfg, "autojudge", "CAT", '{"order": 1}', dict(verdict="ok", usd=0.004), refs=["p3"], now=t0)
    decide.queue_shadow(cfg, "desk", "DESK", "3 ideas", dict(decisions={"a1": "take", "b2": "drop", "c3": "wait"}, usd=0.2),
                        now=t0)
    decide.queue_shadow(cfg, "review", "OLD", "x", dict(verdict="ok"), now=t0 - timedelta(hours=9))
    assert decide.queued(tmp_path) == 5 and decide.ready(cfg, t0)

    def answer(body):
        user = body["messages"][0]["content"]
        if "PROPOSAL LIN" in user:
            return {"verdict": "take", "confidence": 0.8, "why": "fine"}
        if "PROPOSAL KO" in user:
            return {"verdict": "take", "confidence": 0.6, "why": "no reason to wait"}          # old said wait
        if "ideas" in user:
            return {"decisions": [{"id": "a1", "verdict": "take", "why": "x"}, {"id": "b2", "verdict": "skip", "why": "y"},
                                  {"id": "c3", "verdict": "take", "why": "z"}]}                # old said wait on c3
        return {"verdict": "skip", "confidence": 0.9, "why": "numbers look wrong",
                "thesisUpdate": {"note": "check the stop"}}                                    # old said ok
    post = claude(answer)
    out = decide.run_shadow(cfg, post=post, log=lambda *_: None, now=t0 + timedelta(minutes=5))
    assert out["ran"] == 4 and out["dropped"] == 1 and out["left"] == 0 and decide.queued(tmp_path) == 0
    assert post.seen[0].get("tools")                                                           # the review's searches
    rep = decide.report(tmp_path, 7, now=t0 + timedelta(minutes=6))
    r = rep["roles"]
    assert rep["decisions"] == 6
    assert r["review"]["n"] == 2 and r["review"]["agreePct"] == 50.0 and r["review"]["noGoToGo"] == 1
    assert r["autojudge"]["agreePct"] == 0.0 and r["autojudge"]["goToNoGo"] == 1 and r["autojudge"]["thesisUpdates"] == 1
    assert r["desk"]["n"] == 3 and r["desk"]["agree"] == 2 and r["desk"]["sameWayPct"] == round(100 * 2 / 3, 1)
    assert r["review"]["usdOldPer"] == 0.055 and r["review"]["usdNewPer"] > 0
    assert {d["subject"] or d["ref"] for d in rep["disagreements"]} >= {"KO", "CAT"}
    text = decide.report_text(rep)
    assert "same verdict 50.0%" in text and "wait -> take" in text
    from ibkr_bridge.decisions import load
    roles = {x["role"] for x in load(tmp_path, "2026-01-01")}
    assert {"decide:review", "decide:autojudge", "decide:desk"} <= roles                      # graded with the rest
    assert not decide.ready(cfg, t0)                                                           # nothing queued


def test_shadow_respects_the_day_budget_and_an_unreachable_claude(tmp_path):
    cfg = cfg_for(tmp_path)
    cfg.ai.decide_shadow_day_usd = 0.0
    decide.queue_shadow(cfg, "review", "LIN", "x", dict(verdict="ok"), now=NOW)
    assert not decide.ready(cfg, NOW)
    out = decide.run_shadow(cfg, post=claude({"verdict": "take"}), log=lambda *_: None, now=NOW)
    assert out["ran"] == 0 and out["left"] == 1 and decide.queued(tmp_path) == 1
    cfg.ai.decide_shadow_day_usd = 1.0

    def down(body, key):
        raise RuntimeError("Anthropic API 529")
    out = decide.run_shadow(cfg, post=down, log=lambda *_: None, now=NOW)
    assert out["ran"] == 0 and decide.queued(tmp_path) == 1                                    # kept for the next run


def test_modes(tmp_path):
    assert decide.mode(cfg_for(tmp_path)) == "shadow"
    live = Config(state_dir=str(tmp_path))                                   # reviews on, the rest unchanged
    assert decide.mode(live, "review") == "on"
    assert decide.mode(live, "autojudge") == "off" and decide.mode(live, "desk") == "off"
    decide.queue_shadow(live, "autojudge", "LIN", "x", dict(verdict="ok"))
    assert decide.queued(tmp_path) == 0                                      # and nothing is shadowed
    off = cfg_for(tmp_path, "off")
    decide.queue_shadow(off, "review", "LIN", "x", dict(verdict="ok"))
    assert decide.queued(tmp_path) == 0 and not decide.ready(off)
    assert decide.mode(cfg_for(tmp_path, "banana")) == "off"


def test_the_one_door_queues_in_shadow_and_decides_in_on_mode(tmp_path, monkeypatch):
    """conftest stubs autojudge.judge for every other test; here the real one runs with a fake Claude."""
    import importlib
    from ibkr_bridge import autojudge
    real = importlib.reload(autojudge).judge
    p = dict(id="p1", intent=dict(type="stock_stop", symbol="KO", qty=10, stop=90.0, limit=89.0, account="live",
                                  rationale="raise the stop", meta={"rule": "stop_check"}))
    cfg = cfg_for(tmp_path)
    ok, why, by, fresh = real(cfg, None, p, NOW, post=claude({"verdict": "ok", "why": "locks a gain"}))
    assert ok and by == "Claude" and decide.queued(tmp_path) == 1
    q = json.loads((tmp_path / "decide" / "queue.jsonl").read_text().splitlines()[0])
    assert q["role"] == "autojudge" and q["old"]["verdict"] == "ok" and '"symbol": "KO"' in q["facts"]
    crash = dict(id="p2", intent=dict(p["intent"], type="stock_sell", limit=90, meta={"rule": "crash"}))
    real(cfg, None, crash, NOW, post=claude({"verdict": "ok", "why": "x"}))
    assert decide.queued(tmp_path) == 1                                                        # never for emergencies
    on = cfg_for(tmp_path / "on", "on")
    post = claude({"verdict": "fix", "confidence": 0.6, "why": "stop too tight", "adjust": {"limit": 88}})
    ok, why, by, _ = real(on, None, dict(p, id="p3"), NOW, post=post)
    assert ok is False and why == "stop too tight" and by == "Claude"                          # only a clean take places
    assert post.seen[0]["system"][0]["text"].startswith(decide.CORE[:60])
    ok, _, _, _ = real(on, None, dict(p, id="p4", intent=dict(p["intent"], stop=90.5)), NOW,
                       post=claude({"verdict": "take", "confidence": 0.9, "why": "fine"}))
    assert ok is True
    importlib.reload(autojudge)


# ---------------------------------------------------------------- the review and the desk
class _Store:
    def __init__(self, ps):
        self.ps = {p["id"]: p for p in ps}

    def list(self, statuses=None, limit=100):
        return [p for p in self.ps.values() if not statuses or p["status"] in statuses]

    def get(self, pid):
        return self.ps.get(pid)


def _order(pid, sym="CAT"):
    return dict(id=pid, status="proposed", intent=dict(type="stock_buy", symbol=sym, qty=1, limit=100.0, stop=90.0,
                                                       account="live", meta={"strategy": "swingdesk"}))


def test_review_queues_in_shadow_and_uses_the_one_decider_when_on(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from ibkr_bridge.tests.test_ai import Rem
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    cfg = cfg_for(tmp_path)
    b = NS(cfg=cfg, store=_Store([_order("a1")]))
    old = claude({"verdict": "ok", "note": "Fine as proposed."})
    out = ai.review_pending(b, Rem(), post=old)
    assert out[0]["verdict"] == "ok" and "Answer ONLY with JSON" in old.seen[0]["system"][0]["text"][:1500]
    q = json.loads((tmp_path / "decide" / "queue.jsonl").read_text().splitlines()[0])
    assert q["role"] == "review" and q["subject"] == "CAT" and q["refs"] == ["a1"] and q["old"]["verdict"] == "ok"
    assert q["searches"] == cfg.ai.review_searches and q["facts"].startswith("PROPOSAL")
    # on: the verdict comes from the one decider (wait -> a fix with a date, the words the review path acts on)
    on = cfg_for(tmp_path / "on", "on")
    rem = Rem()
    b2 = NS(cfg=on, store=_Store([_order("b1", "KO")]))
    new = claude({"verdict": "take", "confidence": 0.8, "why": "Above the 20-day high, nothing in the news."})
    out = ai.review_pending(b2, rem, post=new)
    assert out[0]["verdict"] == "ok" and rem.reviews[0][1] == "ok" and "Above the 20-day high" in rem.reviews[0][2]
    assert new.seen[0]["system"][0]["text"].startswith(decide.CORE[:60])
    assert decide.queued(tmp_path / "on") == 0                                              # no shadow of itself


def test_a_desk_decision_is_reviewed_again_only_after_it_moved(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from ibkr_bridge import desk
    from ibkr_bridge.tests.test_ai import Rem
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    cfg = cfg_for(tmp_path, "off")
    (tmp_path / "stream").mkdir()
    quote = lambda px: (tmp_path / "stream" / "quotes.json").write_text(
        json.dumps({"ts": time.time(), "quotes": {"CAT": {"last": px}}}))
    quote(100.0)
    p = _order("d1")
    old_day = datetime.now(decide.ET) - timedelta(days=1)                # decided yesterday: the old timer would re-review
    desk._mark_reviewed(tmp_path, None, [(p, "Claude's desk took it")], old_day)
    rv = json.loads((tmp_path / "ai" / "reviews.json").read_text())["d1"]
    assert rv["desk"] is True and rv["px"] == 100.0
    b = NS(cfg=cfg, store=_Store([p]))
    post = claude({"verdict": "ok", "note": "still fine"})
    assert ai.review_pending(b, Rem(), post=post) == [] and not post.seen   # nothing changed: no second opinion
    quote(96.0)                                                          # -4%: look again
    out = ai.review_pending(b, Rem(), post=post)
    assert [o["id"] for o in out] == ["d1"] and len(post.seen) == 1


def test_desk_takes_its_decisions_from_the_one_decider_when_on(tmp_path):
    from ibkr_bridge import desk
    from ibkr_bridge.tests import test_desk as td
    b = td.bridge(tmp_path)
    b.cfg = cfg_for(tmp_path, "on")
    a = td.post(b, td.buy("MSFT"), td.NOW - timedelta(seconds=60))
    d = td.post(b, td.buy("WMT"), td.NOW - timedelta(seconds=60))
    post = claude(lambda body: {"decisions": [
        {"id": a["id"], "verdict": "fix", "confidence": 0.7, "why": "best idea, a lower bid", "adjust": {"limit": 98.5}},
        {"id": d["id"], "verdict": "skip", "confidence": 0.8, "why": "same bet as what the owner holds"}],
                                "summary": "took one"})
    out = desk.run(b, None, log=lambda *x: None, now=td.NOW, post=post)
    assert [t["symbol"] for t in out["taken"]] == ["MSFT"] and out["dropped"]
    assert b.store.get(a["id"])["intent"]["limit"] == 98.5 and b.store.get(d["id"])["status"] == "rejected"
    assert "THE BOOK" in post.seen[0]["messages"][0]["content"] and "tools" not in post.seen[0]
    assert decide.queued(tmp_path) == 0
