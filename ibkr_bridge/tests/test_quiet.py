"""What rings (quiet.py): money and protection by default, known noise never, a failed send is never "already rang"."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest

from ibkr_bridge import quiet

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 30, 11, 0, tzinfo=ET)


def r(tmp, title, t=NOW, **k):
    kw = dict(body=k.pop("body", "b"), ticker=k.pop("ticker", "MSFT"), priority=k.pop("priority", "normal"),
              kind=k.pop("kind", "exits"))
    ok, row = quiet.check(tmp, title, now=t, **kw, **k)
    quiet.sent(tmp, row, ok, t)
    return ok


NOISE = [("Stop raised: MSFT 95.00", "exits"), ("Couldn't raise stop: KO", "exits"), ("Stop check: 0 to review", "exits"),
         ("Autopilot placed: CAT", "orders"), ("System check: all clear", "system"),
         ("Claude · shock protocol: holding", "orders"), ("Mid round: no change", "orders"),
         ("MSFT news -> no change, stops hold", "orders"), ("KO setup -> buy refused, skipped", "orders"),
         ("CAT stopped at 90.00 -> no buy-back", "reentry"), ("Session tempo: STORM", "market"),
         ("Check-in (tempo STORM)", "market"), ("Overnight: ES +0.4%", "brief"), ("Day close: paper −$800", "brief"),
         ("Claude: fixed HD", "review"), ("Crash fears fade", "brief")]


@pytest.mark.parametrize("title,kind", NOISE)
def test_noise_never_rings(tmp_path, title, kind):
    assert r(tmp_path, title, kind=kind, priority="high", t=NOW.replace(hour=14)) is False


STRONG = [("You are SHORT 2 CAT", "guard"), ("A holding has NO STOP at IBKR", "orders"),
          ("Stop gapped: KO — selling now", "exits"), ("MSFT: its stop fired and can't be sold", "exits"),
          ("MSFT: the stop's sale did not go through", "guard"), ("MSFT may be through its stop", "exits"),
          ("MSFT: cancel your other sell order", "exits"), ("Stop fired on MSFT — Claude says hold", "exits"),
          ("MSFT buy: check IBKR", "orders"), ("Claude stopped an automatic order: MSFT", "orders"),
          ("MSFT hit 100 — no order", "orders"), ("Couldn't: cancel MSFT", "orders"), ("Position check: KO", "exits"),
          ("Fire drill: 20/25 emergency orders pass — 5 problem(s)", "system"),
          ("Held sale of MSFT couldn't go out", "exits"),
          ("Stop size NOT fixed: GOOGL", "exits"), ("Option stop NOT set: SPY", "exits"),
          ("Stop check: 0 to review, 1 option(s) past the line — yours to decide", "exits"),
          ("Claude spend: $350 — over the line", "system"), ("Earnings tonight: MSFT", "orders"),
          ("Claude cancelled MSFT buy", "orders"), ("System check: The real account's gateway is down", "system"),
          ("Guard failing", "system"), ("Autopilot filled: MSFT @ 100.00", "orders"),
          ("Closed: SPY 30 Nov 600C +20%", "orders"),
          ("Stop filled: HD 10 @ 90.00", None), ("Buy back MSFT? back above 110", "reentry"),
          ("Needs your tap: KO", "orders")]


@pytest.mark.parametrize("title,kind", STRONG)
def test_money_and_protection_ring_at_any_priority_and_past_every_cap(tmp_path, title, kind):
    for i in range(quiet.SOFT_DAY + 3):
        r(tmp_path, f"Story {chr(97 + i)}", priority="high", kind="market")
    assert r(tmp_path, title, kind=kind) is True


def test_only_the_identical_message_within_the_hour_is_a_repeat(tmp_path):
    t = "Couldn't set exits on SPY 4 Dec 600C"
    assert r(tmp_path, t) and not r(tmp_path, t, NOW + timedelta(minutes=59)) and r(tmp_path, t, NOW + timedelta(minutes=61))
    assert r(tmp_path, t, NOW + timedelta(minutes=1), body="another reason")
    x = "Cancel the exits on SPY 600C in IBKR"
    got = [r(tmp_path, x, NOW + timedelta(minutes=i), body=f"Error 202, reqId {100 + i}") for i in range(30)]
    assert sum(got) == 6                                                     # only numbers changed: once in five minutes
    for body in ("the bid is gone", "over the day limit"):
        assert r(tmp_path, "Order did not go out: MSFT", body=body, kind="orders")
    for a, b in (("Exit SPY 4 Dec 600C? Order ready", "Exit SPY 4 Dec 610C? Order ready"),
                 ("PUT HEDGE READY: SPY 500P", "PUT HEDGE READY: SPY 490P"),
                 ("Autopilot filled: MSFT @ 100.00", "Autopilot filled: MSFT @ 101.00")):
        assert r(tmp_path, a, kind="orders") and r(tmp_path, b, kind="orders")
    assert r(tmp_path, "A holding has NO STOP at IBKR", ticker="", body="KO")
    assert r(tmp_path, "A holding has NO STOP at IBKR", ticker="", body="HD")
    for i in ("a", "b"):
        assert r(tmp_path, "Needs your tap: KO", kind="orders", must=True, action=dict(id=i))


def test_a_failed_send_is_not_remembered_as_a_ring(tmp_path, monkeypatch):
    rm, sent = remote(tmp_path, monkeypatch)
    good = rm._rpc
    monkeypatch.setattr(rm, "_rpc", lambda *a: (_ for _ in ()).throw(TimeoutError("supabase")))
    with pytest.raises(TimeoutError):
        rm.alert("You are SHORT 2 CAT", "x", "CAT", "high", "guard", book="real", route=False)
    monkeypatch.setattr(rm, "_rpc", good)
    rm.alert("You are SHORT 2 CAT", "x", "CAT", "high", "guard", book="real", route=False)
    assert not sent[0][1].get("p_silent")


def test_market_news_is_capped_and_needs_priority(tmp_path):
    assert not r(tmp_path, "MSFT probe widens", kind="market")
    got = [r(tmp_path, f"Story {chr(97 + i)}", priority="high", kind="market") for i in range(quiet.SOFT_DAY + 4)]
    assert sum(got) == quiet.SOFT_DAY
    assert not r(tmp_path, "Story a", NOW + timedelta(hours=1), priority="high", kind="market")
    assert r(tmp_path, "Story x", priority="high", kind="market", must=True)           # the caller's own word


def test_only_the_morning_brief_and_the_weekly_ring(tmp_path):
    am, pm, sat = NOW.replace(hour=7, minute=16), NOW.replace(hour=16, minute=17), datetime(2026, 12, 5, 10, 5, tzinfo=ET)
    assert r(tmp_path, "Tech leads again", am, kind="brief", ticker="NEWS")
    assert not r(tmp_path, "SPY back on its 200-day", pm, kind="brief", ticker="MAP")
    assert r(tmp_path, "Weekly: fewer trades", sat, kind="review", ticker="WEEK")


def test_an_error_rings(tmp_path, monkeypatch):
    monkeypatch.setattr(quiet, "_dir", lambda s: 1 / 0)
    ok, row = quiet.check(tmp_path, "You are SHORT 2 CAT", "", "X", kind="guard")
    assert ok and row is None
    quiet.sent(tmp_path, dict(ts=1), True)                                   # never raises


def remote(tmp_path, monkeypatch):
    from ibkr_bridge.remote import Remote
    rm = Remote("https://x", "k", "s")
    rm.state_path = tmp_path
    sent = []
    monkeypatch.setattr(rm, "_rpc", lambda fn, body: sent.append((fn, body)))
    return rm, sent


def test_remote_alert_asks_before_ringing_and_still_stores_the_row(tmp_path, monkeypatch):
    rm, sent = remote(tmp_path, monkeypatch)
    rm.alert("Session tempo: STORM", "x", "MARKET", "high", "market", book="real", route=False)
    rm.alert("You are SHORT 2 CAT", "x", "CAT", "high", "guard", book="real", route=False)
    assert [b.get("p_silent") for _, b in sent] == [True, None]
    rm.alert("Paper thing", "x", "X", book="paper", route=False)             # paper stays the database's silent default
    assert "p_silent" not in sent[2][1]
    rm.alert("Report", "x", "X", "high", "orders", book="real", push=True, route=False, hold=True)
    assert sent[3][1]["p_silent"] is True and quiet.summary(tmp_path)["held"] == 2    # held = in the day's summary
    rm.alert("Inbox only", "x", "X", "high", "orders", book="real", push=False, route=False)
    assert sent[4][1]["p_silent"] is True and quiet.summary(tmp_path)["held"] == 2    # a silent row by choice isn't counted
    rm.alert("Needs your tap: KO", "x", "KO", "high", "orders", push=True, route=False, must=True,
             action=dict(category="ORDER", id="a"))
    rm.alert("Needs your tap: KO", "x", "KO", "high", "orders", push=True, route=False, must=True,
             action=dict(category="ORDER", id="b"))
    assert not sent[5][1]["p_silent"] and not sent[6][1]["p_silent"]


def test_a_move_in_the_paper_account_does_not_ring(tmp_path):
    for book, rings in (("paper", False), ("live", True)):
        body = f"95.00 vs the 100.00 close ({book}). Your stops work"
        assert r(tmp_path, "CAT -5.0% pre-market", kind="guard", body=body) is rings


def test_a_ring_that_named_the_order_covers_the_waiting_order(tmp_path):
    """The module's own push had the order in it: "1 order to approve" a moment later would be the same news."""
    def row(pid, typ="stock_buy", status="proposed", **meta):
        return dict(id=pid, status=status, intent=dict(type=typ, account="live", symbol="MSFT", qty=2, meta=meta))
    for pid in ("w1", "stop", "sell", "hedge", "back", "paper"):
        r(tmp_path, f"MSFT hit 100 — order ready {pid}", kind="orders", action=dict(category="ORDER", id=pid))
    soon = NOW + timedelta(minutes=3)
    assert quiet.told(tmp_path, [row("w1")], soon) == {"w1": soon.timestamp()}
    assert quiet.told(tmp_path, [row("w2")], soon) == {}                                    # another order
    assert quiet.told(tmp_path, [row("w1", status="submitted")], soon) == {}
    assert quiet.told(tmp_path, [row("w1")], NOW + timedelta(seconds=quiet.TOLD_S)) == {}   # too long ago
    for p in (row("stop", "stock_stop"), row("sell", "stock_sell"), row("hedge", "option_buy", hedge=True),
              row("back", reentry=True)):
        assert quiet.told(tmp_path, [p], soon) == {}, p                                     # these always ring
    quiet.mark_orders(tmp_path, [row("w1")], set(), soon)
    assert quiet.told(tmp_path, [row("w1")], soon) == {}                                    # known already


def order(pid="a1", status="proposed", now=NOW, hours=5.0, typ="stock_stop", msg=None, **meta):
    return dict(id=pid, created_at=now.isoformat(), updated_at=now.isoformat(), status=status, message=msg,
                expires_at=(now + timedelta(hours=hours)).isoformat(),
                intent=dict(type=typ, account="live", symbol="GOOG", qty=10, stop=90.0, limit=89.0,
                            purpose="sleeve", meta=dict(strategy="protect", **meta)))


def bridge(tmp_path, rows, exits=True, no=()):
    st = {p["id"]: p for p in rows}
    store = NS(list=lambda statuses=None, limit=0: [p for p in st.values() if not statuses or p["status"] in statuses],
               get=lambda i: st.get(i), events_for=lambda i, k=None: [1] if (i in no and k == "claude_no") else [])
    cfg = NS(state_path=tmp_path, standing=NS(exits=exits, ladders=False, claude=False, day_usd=5000))
    return NS(cfg=cfg, store=store)


@pytest.mark.parametrize("kw,bkw,quiet_", [
    ({}, {}, True), ({}, dict(exits=False), False), (dict(needs_tap=True), {}, False), (dict(over_limit=["x"]), {}, False),
    (dict(hours=0.2), {}, False), ({}, dict(no=("a1",)), False), (dict(typ="stock_buy", reentry=True), {}, False),
    (dict(typ="option_roll"), {}, False)])
def test_only_an_order_that_goes_out_by_itself_is_quiet(tmp_path, monkeypatch, kw, bkw, quiet_):
    from ibkr_bridge import remote as rm_
    rm, sent = remote(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)
    rm_.push(bridge(tmp_path, [order(now=now, **kw)], **bkw), rm, now)
    assert sent[0][1]["p_rows"][0].get("quiet", False) is quiet_
    assert json.loads((tmp_path / "quiet" / "orders.json").read_text())["a1"]["rang"] is (not quiet_)


def test_a_paper_order_or_an_unreadable_rule_is_never_quiet(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    p = order(now=now)
    p["intent"]["account"] = "paper"
    assert not quiet.auto_placed(bridge(tmp_path, [p]).cfg, bridge(tmp_path, [p]).store, p, now)
    from ibkr_bridge import standing
    monkeypatch.setattr(standing, "check", lambda *a: 1 / 0)
    q = order(now=now)
    assert not quiet.auto_placed(bridge(tmp_path, [q]).cfg, bridge(tmp_path, [q]).store, q, now)


def test_an_order_that_already_rang_is_not_made_quiet_later(tmp_path, monkeypatch):
    from ibkr_bridge import remote as rm_
    rm, sent = remote(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)
    rm_.push(bridge(tmp_path, [order(now=now)], exits=False), rm, now)       # rang
    rm_.push(bridge(tmp_path, [order(now=now)]), rm, now)                    # now the rule covers it
    assert "quiet" not in sent[1][1]["p_rows"][0]


def test_a_problem_while_marking_makes_every_order_ring(tmp_path, monkeypatch):
    from ibkr_bridge import remote as rm_
    rm, sent = remote(tmp_path, monkeypatch)
    monkeypatch.setattr(quiet, "mark_orders", lambda *a: 1 / 0)
    now = datetime.now(timezone.utc)
    rm_.push(bridge(tmp_path, [order(now=now)]), rm, now)
    assert "quiet" not in sent[0][1]["p_rows"][0]


def mark(tmp_path, *ids, at=NOW):
    quiet.mark_orders(tmp_path, [dict(id=i, status="proposed", intent=dict(account="live")) for i in ids], set(ids), at)


def test_if_it_still_waits_it_rings_once(tmp_path, monkeypatch):
    rm, sent = remote(tmp_path, monkeypatch)
    b = bridge(tmp_path, [order()])
    mark(tmp_path, "a1")
    mark(tmp_path, "a1", at=NOW + timedelta(seconds=170))                    # marked again by the next sync: the clock stays
    assert quiet.late_taps(b, rm, NOW + timedelta(seconds=quiet.LATE_S - 5)) == []
    assert quiet.late_taps(b, rm, NOW + timedelta(seconds=quiet.LATE_S + 5)) == ["a1"]
    body = sent[0][1]
    assert body["p_title"] == "Needs your tap: GOOG" and not body.get("p_silent") and body["p_action"]["id"] == "a1"
    assert quiet.late_taps(b, rm, NOW + timedelta(minutes=30)) == []


def test_two_orders_on_one_symbol_both_ring(tmp_path, monkeypatch):
    rm, sent = remote(tmp_path, monkeypatch)
    mark(tmp_path, "a1", "a2")
    quiet.late_taps(bridge(tmp_path, [order("a1"), order("a2")]), rm, NOW + timedelta(minutes=5))
    assert [b.get("p_silent") for _, b in sent] == [False, False]


def test_a_failed_ring_is_tried_again(tmp_path, monkeypatch):
    rm, sent = remote(tmp_path, monkeypatch)
    good = rm._rpc
    mark(tmp_path, "a1")
    monkeypatch.setattr(rm, "_rpc", lambda *a: (_ for _ in ()).throw(TimeoutError()))
    assert quiet.late_taps(bridge(tmp_path, [order()]), rm, NOW + timedelta(minutes=5), log=lambda *a: None) == []
    monkeypatch.setattr(rm, "_rpc", good)
    assert quiet.late_taps(bridge(tmp_path, [order()]), rm, NOW + timedelta(minutes=6)) == ["a1"]
    assert not sent[0][1]["p_silent"]


@pytest.mark.parametrize("status,typ,msg,hours,rings", [
    ("submitted", "stock_stop", None, 5, False), ("filled", "stock_stop", None, 5, False),
    ("cancelled", "stock_stop", None, 5, False),
    ("error", "stock_stop", "IBKR 201", 5, True), ("error", "stock_buy", "IBKR 201", 5, True),
    ("rejected", "stock_stop", "failed re-check at approval: 0 held", 5, True),
    ("rejected", "stock_stop", "failed re-check at approval: couldn't read KO's resting stops at IBKR", 5, True),
    ("rejected", "stock_sell", "failed re-check at approval: cleared, duplicate, one exit, by the owner", 5, True),
    ("rejected", "stock_sell", "rejected in the app", 5, False), ("rejected", "option_buy", "failed re-check", 5, False),
    ("rejected", "stock_sell", "failed re-check", 5, True),
    ("rejected", "stock_sell", "withdrawn by Claude for the owner: x", 5, False),
    ("rejected", "stock_sell", "replaced by a higher exit", 5, False),
    ("rejected", "stock_buy", "failed re-check", 5, False), ("expired", "stock_sell", "not approved", 5, True),
    ("proposed", "stock_sell", None, 0.01, True), ("proposed", "stock_buy", None, 0.01, False),
    ("expired", "stock_buy", "x", 5, False)])
def test_how_a_quiet_order_ended(tmp_path, monkeypatch, status, typ, msg, hours, rings):
    rm, sent = remote(tmp_path, monkeypatch)
    mark(tmp_path, "a1")
    got = quiet.late_taps(bridge(tmp_path, [order("a1", status, typ=typ, msg=msg, hours=hours)]), rm,
                          NOW + timedelta(minutes=5))
    assert (got == ["a1"]) is rings
    if rings:
        assert sent[0][1]["p_title"] == "Order did not go out: GOOG"
        assert ("check its stop" in sent[0][1]["p_body"]) == (typ != "stock_buy")
    assert quiet.late_taps(bridge(tmp_path, [order("a1", status, typ=typ)]), rm, NOW + timedelta(minutes=9)) == []


def test_a_hedge_that_did_not_go_out_rings_a_call_does_not(tmp_path, monkeypatch):
    rm, sent = remote(tmp_path, monkeypatch)
    mark(tmp_path, "h", "c")
    b = bridge(tmp_path, [order("h", "rejected", typ="option_buy", msg="failed re-check", hedge=True),
                          order("c", "rejected", typ="option_buy", msg="failed re-check")])
    assert quiet.late_taps(b, rm, NOW + timedelta(minutes=5)) == ["h"]


def test_a_refusal_after_the_tap_was_asked_for_rings(tmp_path, monkeypatch):
    rm, sent = remote(tmp_path, monkeypatch)
    mark(tmp_path, "a1")
    p = order()
    b = bridge(tmp_path, [p])
    assert quiet.late_taps(b, rm, NOW + timedelta(minutes=5)) == ["a1"]
    assert quiet.late_taps(b, rm, NOW + timedelta(minutes=6)) == []
    p.update(status="error", message="IBKR 201")
    assert quiet.late_taps(b, rm, NOW + timedelta(minutes=9)) == ["a1"]
    assert sent[-1][1]["p_title"] == "Order did not go out: GOOG"
    assert quiet.late_taps(b, rm, NOW + timedelta(minutes=12)) == []


def test_an_order_that_rang_at_once_still_reports_a_refusal(tmp_path, monkeypatch):
    rm, sent = remote(tmp_path, monkeypatch)
    quiet.mark_orders(tmp_path, [dict(id="a1", status="proposed", intent=dict(account="live"))], set(), NOW)
    assert quiet.late_taps(bridge(tmp_path, [order()]), rm, NOW + timedelta(minutes=9)) == []
    assert quiet.late_taps(bridge(tmp_path, [order("a1", "error", msg="no")]), rm, NOW + timedelta(minutes=9)) == ["a1"]


def test_two_refused_orders_of_one_symbol_both_reach_the_owner(tmp_path, monkeypatch):
    """Two options on SPY can be refused a minute apart: an earlier push about the symbol proves nothing about THIS order."""
    rm, sent = remote(tmp_path, monkeypatch)
    mark(tmp_path, "a1", "a2")
    ok, row = quiet.check(tmp_path, "Waiting for your tap: GOOG (Claude is unreachable)", "x", "GOOG", "high", "orders",
                          now=NOW)
    quiet.sent(tmp_path, row, ok, NOW)
    assert quiet.late_taps(bridge(tmp_path, [order("a1"), order("a2")], no=("a1", "a2")), rm,
                           NOW + timedelta(minutes=5)) == ["a1", "a2"]
    assert [b.get("p_silent") for _, b in sent] == [False, False]


@pytest.mark.parametrize("typ,msg,rings", [("stock_stop", "failed re-check at approval: couldn't read the stops", True),
                                           ("stock_buy", "failed re-check", False),
                                           ("stock_stop", "withdrawn by Claude", False)])
def test_an_exit_that_rang_at_once_and_was_refused_rings_again(tmp_path, monkeypatch, typ, msg, rings):
    rm, sent = remote(tmp_path, monkeypatch)
    quiet.mark_orders(tmp_path, [dict(id="a1", status="proposed", intent=dict(account="live"))], set(), NOW)
    got = quiet.late_taps(bridge(tmp_path, [order("a1", "rejected", typ=typ, msg=msg)]), rm, NOW + timedelta(minutes=1))
    assert (got == ["a1"]) is rings


def test_one_broken_order_does_not_stop_the_others(tmp_path, monkeypatch):
    rm, sent = remote(tmp_path, monkeypatch)
    mark(tmp_path, "bad", "a1")
    bad = dict(order("bad"), expires_at="garbage")
    assert quiet.late_taps(bridge(tmp_path, [bad, order()]), rm, NOW + timedelta(minutes=5), log=lambda *a: None) == ["a1"]


def test_a_disk_that_cannot_be_written_rings_once_not_forever(tmp_path, monkeypatch):
    rm, sent = remote(tmp_path, monkeypatch)
    mark(tmp_path, "full1")
    monkeypatch.setattr(quiet, "_save", lambda *a: (_ for _ in ()).throw(OSError("no space")))
    for i in range(5):
        quiet.late_taps(bridge(tmp_path, [order("full1")]), rm, NOW + timedelta(minutes=5 + i), log=lambda *a: None)
    assert len(sent) == 1
    from pathlib import Path
    (tmp_path / "brief.json").write_text(json.dumps(dict(date="2026-11-30", headline="h", lines=[])))
    real = Path.write_text

    def full(p, *a, **k):
        if p.name.startswith("digest"):
            raise OSError("no space")
        return real(p, *a, **k)
    monkeypatch.setattr(Path, "write_text", full)
    for i in range(5):
        try:
            quiet.maybe_digest(bridge(tmp_path, []), rm, NOW.replace(hour=16, minute=36 + i), log=lambda *a: None)
        except OSError:
            pass
    assert len(sent) == 2


@pytest.mark.parametrize("why", ["buyback", "rule_says_no"])
def test_a_buy_the_rules_may_not_send_is_never_quiet(tmp_path, monkeypatch, why):
    from ibkr_bridge import standing
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(standing, "check", lambda *a: ("claude", "waits" if why == "rule_says_no" else None))
    p = order(now=now, typ="stock_buy", **(dict(reentry=True) if why == "buyback" else {}))
    b = bridge(tmp_path, [p])
    assert not quiet.auto_placed(b.cfg, b.store, p, now)
    q = order(now=now, typ="stock_buy", **({} if why == "buyback" else {}))
    if why == "buyback":
        assert quiet.auto_placed(b.cfg, b.store, q, now)
        assert not quiet.auto_placed(b.cfg, b.store, dict(q, intent=dict(q["intent"], meta=dict(over_limit=["x"]))), now)


def test_a_paper_push_by_default_is_not_judged(tmp_path, monkeypatch):
    rm, sent = remote(tmp_path, monkeypatch)
    rm.alert("Paper fill", "x", "KO", "high", "orders", book="paper", route=False)
    assert not list((tmp_path / "quiet").glob("20*.json")) if (tmp_path / "quiet").exists() else True


def test_must_is_stronger_than_hold(tmp_path, monkeypatch):
    rm, sent = remote(tmp_path, monkeypatch)
    rm.alert("x", "y", "KO", "high", "orders", push=True, route=False, must=True, hold=True)
    assert not sent[0][1]["p_silent"]


def test_an_approved_order_gets_ten_minutes_then_rings(tmp_path, monkeypatch):
    rm, sent = remote(tmp_path, monkeypatch)
    mark(tmp_path, "a1")
    b = bridge(tmp_path, [order("a1", "approved")])
    assert quiet.late_taps(b, rm, NOW + timedelta(minutes=5)) == []
    assert quiet.late_taps(b, rm, NOW + timedelta(minutes=11)) == ["a1"]
    assert sent[0][1]["p_title"] == "Check GOOG in IBKR"


def test_one_process_at_a_time_rings_late_orders(tmp_path, monkeypatch):
    import fcntl
    rm, sent = remote(tmp_path, monkeypatch)
    mark(tmp_path, "a1")
    with open(tmp_path / "quiet" / "late.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        assert quiet.late_taps(bridge(tmp_path, [order()]), rm, NOW + timedelta(minutes=5)) == []


def test_the_days_summary(tmp_path, monkeypatch):
    for a, b in ((95, 96), (90, 91)):
        r(tmp_path, f"Stop raised: MSFT {b}", body=f"MSFT stop {a} -> {b} (10 sh)")
    for i in range(5):
        r(tmp_path, f"Autopilot placed: KO {i}", ticker="KO", kind="orders")
    r(tmp_path, "You are SHORT 2 CAT", ticker="CAT")
    s = quiet.summary(tmp_path, NOW)
    assert s["rang"] == 1 and s["held"] == 7
    assert "Stops raised: MSFT 90 → 96" in s["lines"] and "Orders placed: 5 (KO)" in s["lines"]
    rm, sent = remote(tmp_path, monkeypatch)
    (tmp_path / "brief.json").write_text(json.dumps(dict(date="2026-11-30", headline="Day close: live −$100",
                                                             lines=["x"])))
    b, go = bridge(tmp_path, []), lambda h, m, d=30: quiet.maybe_digest(b, rm, NOW.replace(day=d, hour=h, minute=m),
                                                                        log=lambda *a: None)
    assert not go(11, 0) and not go(16, 34)
    good = rm._rpc
    monkeypatch.setattr(rm, "_rpc", lambda *a: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(TimeoutError):
        go(16, 36)
    monkeypatch.setattr(rm, "_rpc", good)
    assert go(16, 40) and not go(17, 0) and not go(21, 0)                    # tried again, then once a day
    quiet._SENT.clear()                                 # another process / a restart: the file remembers
    assert not go(17, 30) and not go(20, 30)
    assert not sent[0][1].get("p_silent") and "Day close: live −$100" in sent[0][1]["p_body"]
    assert not quiet.maybe_digest(b, rm, datetime(2026, 11, 28, 16, 40, tzinfo=ET), log=lambda *a: None)


def test_the_summary_covers_the_evening_and_the_weekend(tmp_path, monkeypatch):
    rm, sent = remote(tmp_path, monkeypatch)
    b = bridge(tmp_path, [])
    fri = datetime(2026, 11, 20, 16, 40, tzinfo=ET)
    r(tmp_path, "Stop raised: HD 1", fri - timedelta(hours=3), body="HD stop 1 -> 2")
    assert quiet.maybe_digest(b, rm, fri, log=lambda *a: None)
    r(tmp_path, "Claude: skipped CVX", fri + timedelta(hours=4), kind="review")
    r(tmp_path, "Claude: skipped KO", fri + timedelta(days=1), kind="review", ticker="KO")
    s = quiet.summary(tmp_path, fri + timedelta(days=3))
    assert s["held"] == 2 and not any("HD" in x for x in s["lines"])


def test_half_days_and_holidays():
    assert quiet.close_at(datetime(2026, 11, 27, 10, 0, tzinfo=ET)).hour == 13
    assert quiet.close_at(datetime(2026, 11, 26, 10, 0, tzinfo=ET)) is None


def test_the_half_day_summary_comes_after_the_day_close_brief(tmp_path, monkeypatch):
    rm, sent = remote(tmp_path, monkeypatch)
    half = datetime(2026, 11, 27, 13, 40, tzinfo=ET)
    r(tmp_path, "Stop raised: HD 2", half, body="HD stop 1 -> 2")
    b = bridge(tmp_path, [])
    assert not quiet.maybe_digest(b, rm, half, log=lambda *a: None)
    assert quiet.maybe_digest(b, rm, half.replace(hour=16, minute=36), log=lambda *a: None)


def test_the_week_in_one_line(tmp_path):
    (tmp_path / "journal").mkdir()
    (tmp_path / "journal" / "fills.json").write_text(json.dumps({
        "a": dict(book="real", t="2026-11-30T15:00:00+00:00", comm=-1.0),
        "b": dict(book="real", t="2026-12-01T15:00:00+00:00", comm=-2.0),
        "c": dict(book="paper", t="2026-12-01T15:00:00+00:00", comm=-9.0),          # paper: not counted
        "d": dict(book="real", t="2026-11-27T15:00:00+00:00", comm=-5.0)}))         # last week: not counted
    b, wed = bridge(tmp_path, []), datetime(2026, 12, 2, 16, 40, tzinfo=ET)
    b.cfg.live = NS(max_new_week=3)
    b._live_new_week = lambda now: 2
    assert quiet.week_line(b, wed) == "This week: 2 of 3 new system positions; 2 real fills, $3.00 in fees"
    b._live_new_week = lambda now: (_ for _ in ()).throw(RuntimeError())
    assert quiet.week_line(b, wed) is None                                          # never raises


def test_the_evening_summary_carries_the_week(tmp_path, monkeypatch):
    rm, sent = remote(tmp_path, monkeypatch)
    b = bridge(tmp_path, [])
    b.cfg.live = NS(max_new_week=3)
    b._live_new_week = lambda now: 1
    assert quiet.maybe_digest(b, rm, datetime(2026, 12, 2, 16, 40, tzinfo=ET), log=lambda *a: None)
    assert "This week: 1 of 3 new system positions" in sent[0][1]["p_body"]
