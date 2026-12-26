"""One thesis per position, read by every role and enforced by the order check."""
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from ibkr_bridge import decisions, mind
from ibkr_bridge.models import Position
from ibkr_bridge.tests.test_accounts import ACT, PLAN, setup

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 10, 11, 0, tzinfo=ET).astimezone(timezone.utc)


def _snap(tmp_path, positions, at=None, orders=()):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        at=(at or NOW).isoformat(), all_positions=positions, open_orders=list(orders))))


def _stk(sym, qty=10, avg=100.0, px=101.0):
    return dict(symbol=sym, sec_type="STK", qty=qty, avg_cost=avg, market_price=px, account=ACT)


# ---------------------------------------------------------------- the record
def test_upsert_touch_log_and_history(tmp_path):
    r = mind.upsert(tmp_path, "cat", "swingdesk", status="open", why="above the 20-day high",
                    horizon="hold", invalidation={"below": 180.0}, conviction="HIGH", now=NOW)
    assert r["key"] == "CAT" and r["status"] == "open" and r["conviction"] == "high" and r["openedAt"]
    for i in range(15):
        mind.touch(tmp_path, "CAT", "stop_check", "stop raised", f"to {200 + i}", NOW)
    g = mind.get(tmp_path, "CAT")
    assert len(g["log"]) == mind.KEEP_LOG and g["lastTouch"]["why"] == "to 214"
    h = mind.history(tmp_path, "CAT")
    assert h[0]["action"] == "created" and h[-1]["action"] == "stop raised"
    assert mind.touch(tmp_path, "NOPE", "x", "y") is None


def test_the_owners_word_locks_fields_against_later_claude_edits(tmp_path):
    mind.upsert(tmp_path, "MSFT", "swingdesk", status="open", why="above the 20-day high", now=NOW)
    mind.upsert(tmp_path, "MSFT", "Owner (chat)", why="cloud growth, I hold this for a year",
                doNot=["hold through earnings"],
                now=NOW)
    r = mind.upsert(tmp_path, "MSFT", "claude (agentic)", why="trim it", doNot=["don't add"], conviction="low", now=NOW)
    assert r["kept"] == ["why"] and r["why"].startswith("cloud growth") and r["conviction"] == "low"
    assert [x["tag"] for x in mind.get(tmp_path, "MSFT")["doNot"]] == ["sell", "add"]  # the owner's stays, Claude's is added
    mind.upsert(tmp_path, "MSFT", "claude (agentic)", doNot=[], now=NOW)                    # Claude can't drop the owner's
    assert [x["tag"] for x in mind.get(tmp_path, "MSFT")["doNot"]] == ["sell"]
    r = mind.upsert(tmp_path, "MSFT", "Owner (chat)", why="changed my mind", now=NOW)  # the owner can change their own
    assert r["why"] == "changed my mind" and "kept" not in r


def test_claude_cannot_drop_a_do_not_owner_wrote_on_an_unlocked_path(tmp_path):
    mind.upsert(tmp_path, "KO", "claude (round)", status="open", doNot=["don't average down"], now=NOW)
    mind.upsert(tmp_path, "KO", "claude (agentic)", doNot=[], now=NOW)                      # Claude may drop its own
    assert mind.get(tmp_path, "KO")["doNot"] == []


def test_tags():
    assert mind.tag_of("don't average down") == "average_down"
    assert mind.tag_of("no new buys until earnings") == "add"
    assert mind.tag_of("hold through earnings") == "sell"
    assert mind.tag_of("sell before earnings") == "sell"
    assert mind.tag_of("watch the dollar") == "note"


def test_block_and_for_symbol(tmp_path):
    mind.upsert(tmp_path, "CAT", "claude", status="open", owner="claude", why="above the 20-day high",
                invalidation={"below": 180.0},
                doNot=["don't average down"], plan={"trims": [{"at": 240}], "exit": "out below 180"}, now=NOW)
    mind.upsert(tmp_path, "SPY 20261204 600C", "Owner (chat)", status="open", owner="yours", why="my own trade", now=NOW)
    mind.set_market(tmp_path, "claude (round)", lean="range", base="SPY 590-610: chop", bear="SPY below 590: flush",
                    now=NOW)
    b = mind.block(tmp_path, ["CAT"])
    assert "MARKET THESIS" in b and "CAT [open · claude" in b and "DO NOT: don't average down" in b
    assert "Wrong if below 180" in b and "SPY 20261204" not in b
    assert "SPY 20261204 600C" in mind.block(tmp_path)
    f = mind.for_symbol(tmp_path, "spy")
    assert f["theses"][0]["key"] == "SPY 20261204 600C" and f["theses"][0]["setByOwner"] == ["why"]
    assert mind.for_symbol(tmp_path, "AAPL") is None
    assert "lean range" in mind.market_line(tmp_path)


def test_the_owners_market_call_stands_until_the_next_close(tmp_path):
    mind.set_market(tmp_path, "Owner (chat)", lean="up from here", now=NOW)
    m = mind.set_market(tmp_path, "claude (agentic)", lean="down", now=NOW + timedelta(hours=2))
    assert m.get("kept") and mind.market(tmp_path)["lean"] == "up from here"
    mind.set_market(tmp_path, "claude (round)", lean="range", now=NOW + timedelta(hours=30))
    assert mind.market(tmp_path)["lean"] == "range"


# ---------------------------------------------------------------- birth and death
def test_born_planned_with_the_order_then_open_on_the_fill(tmp_path):
    b, real = setup(tmp_path)
    p = b.propose({**PLAN, "rationale": "a close above the 20-day high", "meta": {
        "strategy": "swingdesk", "conviction": "high"}}, now=NOW)
    assert p["status"] == "proposed"
    t = mind.get(tmp_path, "NEM")
    assert t["status"] == "planned" and t["owner"] == "swingdesk" and t["why"].startswith("a close above the 20-day")
    assert t["invalidation"] == {"below": 95.0, "basis": "entry stop"} and t["conviction"] == "high"
    assert t["plan"]["adds"][0]["at"] == 100.0 and t["orderIds"] == [p["id"]]
    mind.on_fill(tmp_path, {**p, "status": "filled"}, 99.5, NOW)
    t = mind.get(tmp_path, "NEM")
    assert t["status"] == "open" and t["openedAt"] and t["lastTouch"]["action"] == "opened"


def test_rejected_and_paper_orders_get_no_thesis(tmp_path):
    b, _ = setup(tmp_path)
    b.propose({**PLAN, "account": "paper"}, now=NOW)
    assert mind.get(tmp_path, "NEM") is None
    assert mind.on_propose(tmp_path, {"status": "rejected", "intent": PLAN}) is None


def test_sync_opens_closes_and_drops(tmp_path):
    b, _ = setup(tmp_path)
    p = b.propose(PLAN, now=NOW)
    _snap(tmp_path, [_stk("NEM", 5, 100.0, 103.0)])
    out = mind.sync(tmp_path, b.store, now=NOW)
    assert out["opened"] == ["NEM"] and mind.get(tmp_path, "NEM")["avg"] == 100.0
    (tmp_path / "journal").mkdir()
    (tmp_path / "journal" / "fills.json").write_text(json.dumps({"x": dict(
        sym="NEM", sec="STK", side="SLD", qty=5, px=94.0, book="real", ref=p["id"],
        t=(NOW + timedelta(hours=1)).isoformat())}))
    t1 = NOW + timedelta(hours=1)
    _snap(tmp_path, [], at=t1)
    assert mind.sync(tmp_path, b.store, now=t1)["closed"] == []              # gone once: wait for a second look
    t2 = t1 + timedelta(minutes=5)
    _snap(tmp_path, [], at=t2)
    assert mind.sync(tmp_path, b.store, now=t2)["closed"] == ["NEM"]
    assert mind.get(tmp_path, "NEM") is None
    c = mind.closed(tmp_path)[-1]
    assert c["outcome"]["exit"] == 94.0 and c["outcome"]["pnl"] == -30.0 and c["outcome"]["r"] == -1.2
    assert c["outcome"]["how"] == "stopped (IBKR stop)" and c["outcome"]["invalidated"] is False   # entry stop = risk
    # a planned thesis whose order died is dropped
    q = b.propose({**PLAN, "symbol": "LIN"}, now=t2)
    assert mind.get(tmp_path, "LIN")["status"] == "planned"
    b.store.set_status(q["id"], "expired", "", now=t2)
    assert mind.sync(tmp_path, b.store, now=t2)["dropped"] == ["LIN"]


def test_a_stale_or_empty_snapshot_never_closes_a_thesis(tmp_path):
    mind.upsert(tmp_path, "MSFT", "swingdesk", status="open", why="x", now=NOW)
    _snap(tmp_path, [], at=NOW - timedelta(hours=3))
    for k in range(3):
        out = mind.sync(tmp_path, None, now=NOW + timedelta(minutes=5 * k))
        assert out["closed"] == []
    assert mind.get(tmp_path, "MSFT")["status"] == "open"


def test_the_owners_own_position_gets_a_thesis_and_one_question_for_claude(tmp_path):
    _snap(tmp_path, [_stk("HON", 10, 100.0, 101.0),
                     dict(symbol="SPY", sec_type="OPT", qty=1, avg_cost=5.0, market_price=2.5, expiry="20261204",
                          strike=600.0, right="C", account=ACT)])
    asked = []
    out = mind.sync(tmp_path, None, now=NOW, enqueue=asked.append)
    assert sorted(out["created"]) == ["HON", "SPY 20261204 600C"]
    t = mind.get(tmp_path, "HON")
    assert t["owner"] == "yours" and t["why"] == "unknown" and t["status"] == "open"
    assert len(asked) == 2 and asked[0]["defer"] is True and "update_thesis" in asked[0]["body"]
    mind.sync(tmp_path, None, now=NOW + timedelta(minutes=5), enqueue=asked.append)
    assert len(asked) == 2                                                   # asked once
    assert mind.missing(tmp_path) == []


# ---------------------------------------------------------------- orders that contradict the thesis
def test_a_buy_under_the_cost_is_warned_about_while_the_thesis_says_do_not_average_down(tmp_path):
    b, _ = setup(tmp_path, act_positions=[Position("CAT", "STK", 10, 110.0, 105.0)])
    _snap(tmp_path, [_stk("CAT", 10, 110.0, 105.0)])
    mind.sync(tmp_path, b.store, now=NOW)
    mind.upsert(tmp_path, "CAT", "claude (round)", doNot=["don't average down"], now=NOW)
    buy = dict(type="stock_buy", symbol="CAT", qty=5, limit=100.0, stop=95.0, account="live", purpose="sleeve",
               rationale="add", meta={"strategy": "swingdesk"})
    p = b.propose(buy, now=NOW)                    # the do-not is a warning on it, the owner's tap decides
    assert p["status"] == "proposed" and p["intent"]["meta"]["tap_only"]
    assert any("thesis: CAT says do not average down" in w for w in p["intent"]["meta"]["warnings"])
    assert mind.conflict(tmp_path, {**buy, "limit": 120.0}, NOW) is None  # above the cost: an add, not averaging down
    assert mind.conflict(tmp_path, {**buy, "meta": {**buy["meta"], "asked": True}}, NOW) is None       # the owner's word
    put = dict(type="option_buy", symbol="CAT", qty=1, limit=2.0, expiry="20261218", strike=100.0, right="P",
               account="live", purpose="sleeve", meta={"strategy": "ask"})
    assert mind.conflict(tmp_path, put, NOW) is None                                     # a put isn't an add


def test_thesis_violation_is_soft_the_owners_tap_still_sends_it(tmp_path):
    from ibkr_bridge import overlimit
    assert overlimit.is_soft("thesis: CAT says do not add")
    b, _ = setup(tmp_path, act_positions=[Position("NEM", "STK", 5, 104.0, 101.0)])
    p = b.propose({**PLAN, "qty": 2}, now=NOW)                                       # waiting before the do-not existed
    assert p["status"] == "proposed"
    mind.upsert(tmp_path, "NEM", "claude (round)", status="open", avg=104.0, doNot=["don't add"], now=NOW)
    with pytest.raises(ValueError, match="only the owner"):                       # nothing automatic sends it
        b.approve(p["id"], lambda *_: True, now=NOW, by="standing approval (claude)")
    r = b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")             # the owner's tap decides past the do-not
    assert r["status"] == "submitted" and b.store.events_for(p["id"], "override")
    q = b.propose({**PLAN, "qty": 2, "meta": {**PLAN["meta"], "asked": True}}, now=NOW)
    assert q["status"] == "proposed"


def test_opinion_and_plan_sells_wait_on_a_hold_through_thesis(tmp_path):
    """A P2 / P3 sell on a position whose thesis says hold through is refused until its invalidation is hit;
    emergencies (P1) and the owner's word (P0) always act."""
    b, _ = setup(tmp_path, act_positions=[Position("MSFT", "STK", 10, 100.0, 105.0)])
    mind.upsert(tmp_path, "MSFT", "Owner (chat)", status="open", why="cloud growth", last=105.0,
                invalidation={"below": 90.0}, doNot=["hold through earnings"], now=NOW)
    sell = lambda rule, **m: dict(type="stock_sell", symbol="MSFT", qty=10, limit=104.0, account="live",
                                  purpose="sleeve", meta={"rule": rule, **m})
    for rule in ("guard", "overnight_trim", "plan_wrong", "plan_desk"):
        p = b.propose(sell(rule), now=NOW)
        assert p["status"] == "rejected" and "thesis: MSFT is held through" in p["message"], rule
    assert "below 90" in b.propose(sell(None, claude_decided=True), now=NOW)["message"]
    assert b.propose(sell("crash"), now=NOW)["status"] == "proposed"                 # emergency
    b.store.set_status(b.store.list(statuses=("proposed",))[0]["id"], "rejected", "test", now=NOW)
    assert b.propose(sell("sell_now"), now=NOW)["status"] == "proposed"              # the owner's word
    b.store.set_status(b.store.list(statuses=("proposed",))[0]["id"], "rejected", "test", now=NOW)
    stop = dict(type="stock_stop", symbol="MSFT", qty=10, stop=91.0, limit=90.0, account="live", purpose="sleeve",
                meta={"strategy": "protect"})
    assert mind.conflict(tmp_path, stop, NOW) is None                                # stops are never blocked
    # once the line that makes the thesis wrong is hit, the plan's sell goes through
    assert mind.conflict(tmp_path, {**sell("plan_wrong"), "limit": 89.0}, NOW) is not None   # last known 105
    mind.upsert(tmp_path, "MSFT", "system", last=89.0, now=NOW)
    assert mind.conflict(tmp_path, {**sell("plan_wrong"), "limit": 89.0}, NOW) is None


def test_no_new_opening_on_a_name_closed_as_invalidated(tmp_path):
    b, _ = setup(tmp_path)
    mind.upsert(tmp_path, "NEM", "swingdesk", status="open", why="above the 20-day high", avg=100.0, qty=5,
                invalidation={"below": 95.0, "basis": "claude (round)"}, now=NOW)
    done = mind.close(tmp_path, "NEM", {"exit": 94.0, "how": "sold by plan_wrong"}, now=NOW)
    assert done["outcome"]["invalidated"] is True
    p = b.propose(PLAN, now=NOW + timedelta(days=1))   # a warning on it, the owner's tap decides
    assert p["status"] == "proposed" and any("closed as invalidated" in w for w in p["intent"]["meta"]["warnings"])
    assert "thesis:" not in (b.propose({**PLAN, "meta": {"strategy": "ask", "asked": True}},
                                       now=NOW + timedelta(days=1))["message"] or "")
    assert mind.conflict(tmp_path, PLAN, NOW + timedelta(days=mind.REOPEN_DAYS + 1)) is None


def test_chat_can_answer_why_it_was_sold(tmp_path):
    """"Why did the system sell X?" — the answer is the last touch + the history, not a guess."""
    b, _ = setup(tmp_path, act_positions=[Position("HON", "STK", 10, 100.0, 90.0)])
    _snap(tmp_path, [_stk("HON", 10, 100.0, 90.0)])
    mind.sync(tmp_path, b.store, now=NOW)
    s = b.propose(dict(type="stock_sell", symbol="HON", qty=10, limit=89.0, account="live", purpose="sleeve",
                       rationale="CRASH: QQQ -5.0% on the day",
                       meta={"rule": "crash", "level": "crash"}), now=NOW)
    assert s["status"] == "proposed"
    mind.on_fill(tmp_path, {**s, "status": "filled"}, 89.0, NOW)
    b.store.set_status(s["id"], "filled", "", now=NOW)
    lt = mind.get(tmp_path, "HON")["lastTouch"]
    assert lt["role"] == "crash" and lt["action"] == "sold" and "CRASH: QQQ -5.0%" in lt["why"]
    for k in (1, 2):
        t = NOW + timedelta(minutes=5 * k)
        _snap(tmp_path, [], at=t)
        mind.sync(tmp_path, b.store, now=t)
    f = mind.for_symbol(tmp_path, "HON", now=NOW + timedelta(minutes=10))   # its own clock, not today
    c = f["recentlyClosed"][0]
    assert c["outcome"]["how"] == "sold by crash" and c["status"] == "closed"
    acts = [h["action"] for h in mind.history(tmp_path, "HON")]
    assert acts[0] == "created" and "sold" in acts and acts[-1] == "closed"


# ---------------------------------------------------------------- staleness
def test_broken_and_untouched_theses_wake_claude_once(tmp_path):
    mind.upsert(tmp_path, "XOM", "swingdesk", status="open", why="above the 20-day high", last=95.0,
                invalidation={"below": 100, "basis": "claude (round)"}, now=NOW)
    mind.upsert(tmp_path, "KO", "claude", status="open", why="staples", last=100.0, invalidation={"below": 90.0},
                now=NOW - timedelta(days=30))
    mind.upsert(tmp_path, "PLD", "claude", status="open", why="warehouses", last=100.0, now=NOW)
    import time as _t                                     # a broken line is judged on the live stream price only
    (tmp_path / "stream").mkdir()
    (tmp_path / "stream" / "quotes.json").write_text(json.dumps(
        {"ts": _t.time(), "quotes": {"XOM": {"last": 95.0}, "KO": {"last": 100.0}, "PLD": {"last": 100.0}}}))
    kinds = {s["key"]: s["kind"] for s in mind.stale(tmp_path, NOW)}
    assert kinds == {"XOM": "invalidation", "KO": "untouched"}
    ev = []
    assert len(mind.watch(tmp_path, ev.append, NOW)) == 2
    by = {e["ticker"]: e for e in ev}
    assert by["XOM"]["defer"] is False and by["XOM"]["title"].startswith("Thesis broken: XOM below 100")
    assert by["KO"]["defer"] is True
    assert mind.watch(tmp_path, ev.append, NOW + timedelta(minutes=10)) == []        # once
    assert [e["ticker"] for e in ev[2:]] == []
    assert len(mind.watch(tmp_path, ev.append, NOW + timedelta(days=1))) == 1        # still broken next day


def test_backfill_and_doc(tmp_path):
    b, _ = setup(tmp_path)
    b.propose(PLAN, now=NOW)
    mind.drop(tmp_path, "NEM", "test")
    _snap(tmp_path, [_stk("MSFT", 10, 100.0, 105.0)])
    decisions.record(tmp_path, "review", "MSFT", "hold", "earnings keep growing", now=NOW - timedelta(days=1))
    out = mind.backfill(tmp_path, b.store, now=NOW)
    assert out["theses"] == 2 and mind.get(tmp_path, "NEM")["status"] == "planned"
    assert mind.get(tmp_path, "MSFT")["why"].endswith("earnings keep growing")
    d = mind.doc(tmp_path)
    assert [t["key"] for t in d["theses"]] == ["NEM", "MSFT"] and d["missing"] == []


# ---------------------------------------------------------------- writers, tools, health
def test_agent_tools_update_and_explain(tmp_path):
    from types import SimpleNamespace as NS
    from ibkr_bridge import agent, changes
    c = agent.Ctx(NS(state_path=tmp_path))
    mind.upsert(tmp_path, "MSFT", "swingdesk", status="open", why="above the 20-day high", now=NOW)
    assert "error" in agent.execute(c, "update_thesis", {"symbol": "AAPL", "why": "x"})
    r = agent.execute(c, "update_thesis", {"symbol": "MSFT", "why": "cloud growth — my long-term hold", "owner_word": True,
                                           "do_not": [{"tag": "sell", "text": "hold through earnings"}],
                                           "invalid_below": 90})
    assert r["waits"] and mind.get(tmp_path, "MSFT")["why"] == "above the 20-day high"      # counts after the owner's tap
    changes.answer(tmp_path, changes.waiting(tmp_path)[0]["id"], True)
    assert mind._brief(mind.get(tmp_path, "MSFT"))["setByOwner"] == ["invalidation", "why"]
    c.job = "agentic"  # the dispatcher can't overwrite the owner's fields
    r = agent.execute(c, "update_thesis", {"symbol": "MSFT", "why": "trim it", "do_not": [],
                                           "trims": [{"at": 120, "qty": 1}],
                                           "note": "resistance at 120"})
    assert r["kept"] == ["why"] and r["thesis"]["why"].startswith("cloud growth")
    assert r["thesis"]["plan"]["trims"] == [{"at": 120.0, "qty": 1}]
    g = agent.execute(c, "get_thesis", {"symbol": "MSFT"})
    assert g["theses"][0]["doNot"] == ["hold through earnings (Owner (app))"]
    assert [h["action"] for h in g["history"]] == ["created", "thesis updated", "thesis updated"]
    m = agent.execute(c, "update_thesis", {"symbol": "MARKET", "lean": "range", "bear": "SPY below 590"})
    assert m["market"]["lean"] == "range" and "MARKET THESIS" in mind.block(tmp_path, [])
    allt = agent.execute(c, "get_thesis", {})
    assert [t["key"] for t in allt["theses"]] == ["MSFT"] and allt["market"]["lean"] == "range"
    names = {t["name"] for t in agent.tools_for("agentic")}
    assert {"get_thesis", "update_thesis"} <= names                           # the dispatcher and the desk have them


def test_readers_carry_the_thesis(tmp_path):
    from ibkr_bridge import ai, autojudge, desk, positions, ruleset
    _snap(tmp_path, [_stk("CAT", 10, 110.0, 105.0)])
    mind.sync(tmp_path, None, now=NOW)
    mind.upsert(tmp_path, "CAT", "claude (round)", why="above the 20-day high", doNot=["don't average down"], now=NOW)
    mind.set_market(tmp_path, "claude (round)", lean="range", now=NOW)
    assert ai.symbol_context(tmp_path, "CAT")["thesis"]["theses"][0]["why"] == "above the 20-day high"
    row = positions.build(tmp_path, None, now=NOW)["stocks"][0]
    assert row["thesis"]["doNot"] == ["don't average down (claude (round))"]
    p = {"id": "x1", "intent": dict(type="stock_buy", symbol="CAT", qty=1, limit=100.0, stop=90.0, account="live")}
    assert desk.describe_idea(p, tmp_path)["thesis"][0]["key"] == "CAT"
    assert "thesis" not in desk.describe_idea(p)
    assert autojudge.context(tmp_path, None, p)["thesis"]["theses"][0]["owner"] == "yours"
    assert "MARKET THESIS" in ruleset.text(tmp_path)


def test_system_check_flags_a_holding_with_no_thesis(tmp_path):
    from ibkr_bridge import jobhealth
    _snap(tmp_path, [_stk("KO", 10, 100.0, 101.0)])
    assert "no thesis for KO" in jobhealth.mind_check(tmp_path)
    mind.sync(tmp_path, None, now=NOW)
    assert jobhealth.mind_check(tmp_path) is None


def test_closed_theses_reach_case_memory(tmp_path):
    mind.upsert(tmp_path, "NEM", "swingdesk", status="open", why="above the 20-day high", now=NOW - timedelta(days=6))
    mind.close(tmp_path, "NEM", {"exit": 95.0, "how": "stopped (IBKR stop)", "r": -1.0}, now=NOW)
    n = mind.case_notes(tmp_path)["NEM"][0]
    assert n["why"] == "above the 20-day high" and n["how"] == "stopped (IBKR stop)" and n["opened"] <= n["closed"]


def test_the_theses_are_in_the_backup():
    from ibkr_bridge import offbox
    assert offbox.MEMORY_DIRS["mind"] == ("theses.json", "history.jsonl")


# ---------------------------------------------------------------- was the line right?
def _bars(closes, highs=None):
    import pandas as pd
    idx = pd.bdate_range("2026-11-11", periods=len(closes))
    return pd.DataFrame({"Close": closes, "High": highs or [c + 0.5 for c in closes], "Low": [c - 0.5 for c in closes]},
                        index=idx)


def _closed(tmp_path, sym, owner, exit_, line, basis, pnl, r=None, conviction="normal", avg=100.0):
    mind.upsert(tmp_path, sym, owner, status="open", owner=owner, why=f"{owner} idea", avg=avg, qty=10,
                conviction=conviction, invalidation={"below": line, "basis": basis}, now=NOW - timedelta(days=3))
    return mind.close(tmp_path, sym, {"exit": exit_, "pnl": pnl, "r": r, "how": "stopped (IBKR stop)"}, now=NOW)


def test_was_the_exit_line_right():
    rec = dict(key="KO", avg=100.0, invalidation={"below": 90.0, "basis": "claude (round)"}, outcome={"exit": 90.0})
    fell = mind.grade_line(rec, _bars([89, 88, 87, 86, 85, 85, 84, 84, 83, 83]))
    assert fell["grade"] == "right" and fell["basis"] == "claude (round)" and fell["after"] < 0
    back = mind.grade_line(rec, _bars([90, 91, 92, 93, 94, 94, 94, 95, 95, 95]))
    assert back["grade"] == "tooTight" and back["after"] > 0.05
    cost = mind.grade_line(rec, _bars([90] * 10, highs=[90.5, 100.0] + [90.5] * 8))        # traded back to the owner's cost
    assert cost["grade"] == "tooTight"
    assert mind.grade_line(rec, _bars([90.0] * 10))["grade"] == "flat"
    assert mind.grade_line(rec, _bars([89, 88, 87])) is None                               # horizon not over yet
    assert mind.grade_line(dict(rec, outcome={"exit": 104.0}), _bars([90] * 10)) is None   # didn't end at the line
    assert mind.grade_line(dict(rec, key="KO 20261204 90C"), _bars([90] * 10)) is None     # options: no price line
    assert mind.grade_line(dict(rec, invalidation={"or": "story broke"}), _bars([90] * 10)) is None


def test_nightly_update_grades_lines_and_types_and_reaches_the_prompts(tmp_path):
    from ibkr_bridge import calib, ruleset
    falls, backs = [89, 88, 87, 86, 85, 85, 84, 84, 83, 83], [90, 91, 92, 93, 94, 94, 94, 95, 95, 95]
    pan = {}
    for i in range(5):  # five swingdesk trades stopped at the bought-with stop: 4 came back
        s = f"P{i}"
        _closed(tmp_path, s, "swingdesk", 90.0, 90.0, "entry stop", -100.0, r=-1.0, conviction="high")
        pan[s] = _bars(falls if i == 0 else backs)
    for i in range(5):                                         # five claude holds that worked (not ended at a line)
        _closed(tmp_path, f"A{i}", "claude", 112.0, 90.0, "claude (round)", 120.0, r=1.2)
        pan[f"A{i}"] = _bars(falls)
    _closed(tmp_path, "NEW", "swingdesk", 90.0, 90.0, "entry stop", -100.0, r=-1.0)
    pan["NEW"] = _bars([89, 88])                               # too recent to grade
    out = mind.update(tmp_path, pan=pan, today="2026-11-30", log=lambda *_: None)
    assert out["closed"] == 11 and out["graded"] == 5
    d = out["doc"]
    assert d["lines"]["entry stop"] == dict(n=5, right=1, tooTight=4, flat=0, avgAfter=d["lines"]["entry stop"]["avgAfter"])
    assert d["types"]["owner"]["swingdesk"]["n"] == 6 and d["types"]["owner"]["swingdesk"]["wins"] == 0
    assert d["types"]["owner"]["claude"] == dict(n=5, wins=5, pnl=600.0, invalidated=0, avgR=1.2)
    assert d["types"]["conviction"]["high"]["avgR"] == -1.0
    assert mind.update(tmp_path, pan=pan, log=lambda *_: None)["graded"] == 0               # graded once
    assert mind.closed(tmp_path)[0]["outcome"]["line"]["grade"] == "right"
    b = calib.thesis_block(tmp_path)
    assert "by owner: swingdesk: 0/6 won, avg -1.00R" in b and "claude: 5/5 won" in b
    assert "exit lines set by 'entry stop': 1/5 right (it kept falling), 4/5 too tight (it came back)" in b
    assert "WHAT CLOSED THESES SAY" in ruleset.text(tmp_path)
    assert json.loads((tmp_path / "learned" / "theses.json").read_text())["closed"] == 11


def test_nothing_is_said_before_there_is_enough(tmp_path):
    from ibkr_bridge import calib
    _closed(tmp_path, "KO", "swingdesk", 90.0, 90.0, "entry stop", -100.0)
    mind.update(tmp_path, pan={}, log=lambda *_: None)
    assert calib.thesis_block(tmp_path) is None                # one closed thesis is not a swingdesk
    assert calib.thesis_block(tmp_path / "empty") is None


def test_option_theses_are_graded_on_the_underlying(tmp_path):
    call = dict(key="AAPL 20261204 100C", outcome={"exit": 2.0, "pnl": -200.0})
    assert mind.grade_line(call, _bars([99, 98, 97, 96, 95, 94, 93, 92, 91, 90]), under=100.0)["grade"] == "right"
    late = mind.grade_line(call, _bars([101, 102, 103, 104, 105, 106, 107, 108, 109, 110]), under=100.0)
    assert late["grade"] == "tooTight" and late["basis"] == "option exit" and late["underlying"] == 100.0
    put = dict(key="MSFT 20261204 100P", outcome={"exit": 2.0, "pnl": -200.0})
    assert mind.grade_line(put, _bars([99, 98, 97, 96, 95, 94, 93, 92, 91, 90]),
                           under=100.0)["grade"] == "tooTight"
    assert mind.grade_line(dict(call, outcome={"exit": 9.0, "pnl": 500.0}), _bars([95] * 10), under=100.0) is None  # a win
    assert mind.grade_line(call, _bars([95] * 10)) is None                                 # no underlying price


def test_bars_are_fetched_for_names_that_left_the_universe(tmp_path, monkeypatch):
    _closed(tmp_path, "DUK", "swingdesk", 90.0, 90.0, "entry stop", -100.0, avg=100.0)
    asked = []
    import pandas as pd

    def fetch(symbols):
        asked.append(list(symbols))
        idx = pd.bdate_range(NOW.date() + timedelta(days=1), periods=12)
        return {"DUK": pd.DataFrame({"Close": [85.0] * 12, "High": [86.0] * 12, "Low": [84.0] * 12}, index=idx)}
    monkeypatch.setattr(mind, "_fetch_bars", fetch)
    out = mind.update(tmp_path, pan={"SPY": _bars([1] * 3)}, log=lambda *_: None)
    assert asked == [["DUK"]] and out["graded"] == 1
    assert mind.closed(tmp_path)[0]["outcome"]["line"]["grade"] == "right"
    mind.update(tmp_path, pan={}, log=lambda *_: None)
    assert asked == [["DUK"]]                                                               # graded once, not asked again


def test_thesis_broken_only_on_a_live_price(tmp_path):
    """With the gateway logged out the stored price is the average cost: it must not raise 'thesis broken'."""
    import time as _t
    mind.upsert(tmp_path, "CVX", "x", status="open", owner="yours", why="my view", invalidation={"below": 100.0},
                now=NOW)
    with mind._locked(tmp_path):
        d = mind._read(tmp_path); d["theses"]["CVX"]["last"] = 90.0; mind._write(tmp_path, d)   # avg cost
    assert [s for s in mind.stale(tmp_path, NOW) if s["kind"] == "invalidation"] == []
    (tmp_path / "stream").mkdir()
    (tmp_path / "stream" / "quotes.json").write_text(json.dumps({"ts": _t.time(), "quotes": {"CVX": {"last": 99.0}}}))
    got = [s for s in mind.stale(tmp_path, NOW) if s["kind"] == "invalidation"]
    assert got and got[0]["last"] == 99.0


def test_thesis_check_uses_ibkrs_market_price_not_the_cost(tmp_path):
    from datetime import datetime as _d, timezone as _z
    mind.upsert(tmp_path, "CVX", "x", status="open", owner="yours", why="my view", invalidation={"below": 100.0},
                now=NOW)
    snap = lambda px: (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({"at": _d.now(_z.utc).isoformat(),
        "all_positions": [dict(symbol="CVX", sec_type="STK", qty=10, avg_cost=90.0, market_price=px)]}))
    snap(90.0)                                  # gateway out: IBKR's "price" is the cost -> no alarm
    assert [s for s in mind.stale(tmp_path, NOW) if s["kind"] == "invalidation"] == []
    snap(99.0)                                   # a real market price under the line -> alarm
    assert [s["last"] for s in mind.stale(tmp_path, NOW) if s["kind"] == "invalidation"] == [99.0]


def test_stream_tick_times_are_new_york_time(tmp_path):
    """The stream writes tickAt / at in New York time without a zone; read as UTC, a fresh tick looks 5 hours old."""
    import time as _t
    from datetime import datetime as _d
    mind.upsert(tmp_path, "CVX", "x", status="open", owner="yours", why="my view", invalidation={"below": 100.0}, now=NOW)
    ny = _d.now(ET).strftime("%Y-%m-%d %H:%M:%S")
    (tmp_path / "stream").mkdir()
    (tmp_path / "stream" / "quotes.json").write_text(json.dumps(
        {"ts": _t.time(), "quotes": {"CVX": {"last": 99.0, "at": ny, "tickAt": ny}}}))
    assert [s["last"] for s in mind.stale(tmp_path, NOW) if s["kind"] == "invalidation"] == [99.0]
    old = (_d.now(ET) - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")     # a dead line: not a live price
    (tmp_path / "stream" / "quotes.json").write_text(json.dumps(
        {"ts": _t.time(), "quotes": {"CVX": {"last": 99.0, "at": ny, "tickAt": old}}}))
    assert [s for s in mind.stale(tmp_path, NOW) if s["kind"] == "invalidation"] == []
