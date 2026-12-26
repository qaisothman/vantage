"""Alerts that carry a buy plan: a fired plan makes its order once, at the right price, and reports what happened."""
import json
from datetime import datetime
from types import SimpleNamespace as NS

import pytest

from ibkr_bridge import agent, ai, alertbook, overlimit, tripwires
from ibkr_bridge.store import ET

NOW = datetime(2026, 12, 1, 10, 0, tzinfo=ET)                # Tue


def _ctx(tmp, job="ask", bridge=None):
    c = agent.Ctx(NS(state_path=tmp), bridge=bridge, question="watch it")
    c.job = job
    return c


def _book(tmp):
    return json.loads((tmp / "alerts.json").read_text())


def _alert(tmp, **kw):
    x = dict(id="a1", symbol="WMT", above=None, below=100, by="claude", by_owner=True, at=NOW.isoformat(), status="active",
             then={"action": "buy", "limits": [99.0, 95.0], "stop": 90.0}, question="q")
    x.update(kw)
    alertbook.add(tmp, x)
    return x


def _run(tmp, px, now=NOW, bridge=None, sym="WMT", sent=None):
    rm = NS(alert=lambda *a, **k: (sent if sent is not None else []).append((a, k)))
    return agent.check_alerts(tmp, rm, quote=lambda s: {sym: {"last": px}}, bridge=bridge or object(), now=now)


def _orders(monkeypatch, ids=("p1",), lines=("BUY 2 WMT @ 99.00 — waits for your tap in Orders",), seen=None):
    def fake(bridge, orders, q, state, made=None):
        (seen if seen is not None else []).append(orders[0])
        made.extend({"id": i} for i in ids)
        return list(lines)
    monkeypatch.setattr(ai, "place_orders", fake)


# ---------------------------------------------------------------- the truth in the push
def test_a_refused_order_is_never_called_ready(tmp_path, monkeypatch):
    _alert(tmp_path)
    _orders(monkeypatch, ids=(), lines=("BUY 2 WMT: refused by the risk check — market status is WAIT",))
    sent = []
    assert _run(tmp_path, 99.5, sent=sent) == 1
    (title, body, *_), kw = sent[0]
    assert title == "WMT hit 100 — no order" and "refused by the risk check" in body
    assert _book(tmp_path)[0]["planStatus"].startswith("refused: ")


def test_a_real_order_is_called_ready_and_remembered(tmp_path, monkeypatch):
    _alert(tmp_path)
    _orders(monkeypatch, ids=("p1", "p2"))
    sent = []
    _run(tmp_path, 99.5, sent=sent)
    assert sent[0][0][0].endswith("order ready to approve") and _book(tmp_path)[0]["orderIds"] == ["p1", "p2"]


def test_place_orders_reports_only_what_was_created(tmp_path):
    class B:
        keep_qty = True
        cfg = NS(live=None)

        def propose(self, it):
            ok = it["symbol"] == "KO"
            return {"id": it["symbol"], "status": "proposed" if ok else "rejected", "message": "no", "intent": it}
    made = []
    with pytest.MonkeyPatch.context() as m:
        m.setattr(ai, "quotes", lambda s: {})
        ai.place_orders(B(), [dict(action="buy", symbol=s, qty=1, limit=50, stop=45) for s in ("KO", "CAT")], "q", tmp_path,
                        made=made)
    assert [p["id"] for p in made] == ["KO"]


# ---------------------------------------------------------------- the right ticker
def test_an_alert_priced_for_another_ticker_is_refused_when_armed(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "_plan_quote", lambda s: {"SPY": 599.0, "VTI": 51.0}[s])
    c = _ctx(tmp_path)
    plan = {"action": "buy", "limits": [50, 49], "stop": 45}
    r = agent.t_set_alert(c, {"symbol": "SPY", "above": 600, "then": dict(plan)})
    assert "isn't a SPY price" in r["error"] and not (tmp_path / "alerts.json").exists()
    r = agent.t_set_alert(c, {"symbol": "SPY", "above": 600, "then": {**plan, "symbol": "vti"}})
    assert "prepare BUY VTI 50/49" in r["result"] and _book(tmp_path)[0]["then"]["symbol"] == "VTI"


def test_the_order_goes_in_the_plans_ticker_at_its_own_price(tmp_path, monkeypatch):
    seen = []
    _orders(monkeypatch, seen=seen)
    monkeypatch.setattr(agent, "_plan_quote", lambda s: 50.0 if s == "VTI" else None)
    _alert(tmp_path, symbol="SPY", below=None, above=600,
           then={"action": "buy", "symbol": "VTI", "limits": [51.0, 49.0], "stop": 45.0, "invalid_below": 44.0})
    _run(tmp_path, 601.0, sym="SPY")
    assert seen[0]["symbol"] == "VTI" and seen[0]["limits"] == [50.1, 49.0]       # capped at VTI's price, not SPY's


def test_invalidation_is_the_plans_ticker_too(tmp_path, monkeypatch):
    seen = []
    _orders(monkeypatch, seen=seen)
    monkeypatch.setattr(agent, "_plan_quote", lambda s: 43.0)
    _alert(tmp_path, symbol="SPY", below=None, above=600,
           then={"action": "buy", "symbol": "VTI", "limits": [50.0], "stop": 45.0, "invalid_below": 44.0})
    _run(tmp_path, 601.0, sym="SPY")
    assert not seen and "already under the 44 invalidation" in _book(tmp_path)[0]["planStatus"]
    assert _book(tmp_path)[0]["status"] == "fired"                                  # over, not retried


def test_a_wrong_price_found_at_firing_makes_no_order(tmp_path, monkeypatch):
    seen = []
    _orders(monkeypatch, seen=seen)
    _alert(tmp_path, then={"action": "buy", "limits": [10.0], "stop": 9.0})       # e.g. a 10:1 split since
    _run(tmp_path, 99.0)
    assert not seen and _book(tmp_path)[0]["planStatus"].startswith("not prepared: 10 isn't a WMT price")


def test_a_sale_is_never_blocked_by_the_price_check(tmp_path, monkeypatch):
    seen = []
    _orders(monkeypatch, seen=seen)
    _alert(tmp_path, then={"action": "sell", "qty": 10, "limit": 80.0})            # gapped far through the plan
    _run(tmp_path, 40.0)
    assert seen and seen[0]["limit"] == 80.0


# ---------------------------------------------------------------- one set of orders
class Store:
    """The proposals table, as far as alerts need it."""

    def __init__(self):
        self.rows = []

    def list(self, statuses=None, limit=0):
        return [r for r in self.rows if statuses is None or r["status"] in statuses]


class Bridge:
    """Proposes into a Store through the real ai.place_orders; `die` = raise on the n-th propose."""
    cfg = NS(live=None)

    def __init__(self, refuse=False, die=None, exc=RuntimeError):
        self.store, self.keep_qty, self.refuse, self.die, self.exc, self.n = Store(), True, refuse, die, exc, 0

    def propose(self, it):
        self.n += 1
        if self.die == self.n:
            raise self.exc("IBKR didn't answer")
        p = {"id": f"p{self.n}", "status": "rejected" if self.refuse else "proposed", "message": "no room",
             "violations": ["no room"] if self.refuse else [], "intent": it}
        self.store.rows.append(p)
        return p


PLAN = {"action": "buy", "limits": [99.0, 95.0], "stop": 90.0, "qty": 1}


@pytest.fixture
def real(monkeypatch):
    monkeypatch.setattr(ai, "quotes", lambda s: {})
    monkeypatch.setattr(ai, "_goes", lambda b, p: "waits for your tap in Orders")


def test_only_claudes_own_plan_is_marked_auto(tmp_path, real):
    for by_owner in (True, False):
        b = Bridge()
        (tmp_path / "alerts.json").unlink(missing_ok=True)
        _alert(tmp_path, by_owner=by_owner, then=dict(PLAN))
        _run(tmp_path, 99.0, bridge=b)
        assert len(b.store.rows) == 2
        assert all((r["intent"]["meta"].get("auto") or False) is (not by_owner) for r in b.store.rows)


def test_it_fires_once(tmp_path, real):
    b = Bridge(refuse=True)
    _alert(tmp_path, then=dict(PLAN))
    assert _run(tmp_path, 99.0, bridge=b) == 1 and _book(tmp_path)[0]["status"] == "fired"
    assert _run(tmp_path, 99.0, bridge=b) == 0 and _run(tmp_path, 99.0, now=NOW.replace(day=2), bridge=b) == 0


def test_a_rung_that_fails_after_the_first_exists_is_not_called_no_order(tmp_path, real):
    b, sent = Bridge(die=2), []
    _alert(tmp_path, then=dict(PLAN))
    _run(tmp_path, 99.0, bridge=b, sent=sent)
    x = _book(tmp_path)[0]
    assert sent[0][0][0].endswith("order ready to approve") and "the rest failed" in sent[0][0][1]
    assert x["status"] == "fired" and x["orderIds"] == ["p1"]


@pytest.mark.parametrize("die, made", [(1, 0), (2, 1)])
def test_a_killed_run_is_finished_by_the_next_without_doubles(tmp_path, real, die, made):
    b = Bridge(die=die, exc=KeyboardInterrupt)
    _alert(tmp_path, then=dict(PLAN))
    with pytest.raises(KeyboardInterrupt):
        _run(tmp_path, 99.0, bridge=b)
    assert _book(tmp_path)[0]["status"] == "firing" and len(b.store.rows) == made
    b.die = None
    assert _run(tmp_path, 99.0, bridge=b) == (0 if made else 1)
    assert len(b.store.rows) == (1 if made else 2) and _book(tmp_path)[0]["status"] == "fired"
    if made:
        assert _book(tmp_path)[0]["planStatus"].startswith("interrupted: 1 of 2 order(s) were prepared")


def test_the_owner_is_told_about_an_interrupted_plan(tmp_path, real):
    b, sent = Bridge(die=2, exc=KeyboardInterrupt), []
    _alert(tmp_path, then=dict(PLAN))
    with pytest.raises(KeyboardInterrupt):
        _run(tmp_path, 99.0, bridge=b, sent=sent)
    assert not sent
    b.die = None
    _run(tmp_path, 99.0, bridge=b, sent=sent)
    assert sent[0][0][0] == "WMT alert was interrupted" and "1 of 2" in sent[0][0][1] and sent[0][1]["must"]
    _run(tmp_path, 99.0, bridge=b, sent=sent)
    assert len(sent) == 1


def test_an_order_rejected_before_the_recovery_is_not_made_again(tmp_path, real, monkeypatch):
    b = Bridge()
    _alert(tmp_path, then={"action": "sell", "qty": 2, "limit": 98.0}, by_owner=False)
    up = alertbook.update
    monkeypatch.setattr(alertbook, "update", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    _run(tmp_path, 99.0, bridge=b)
    monkeypatch.setattr(alertbook, "update", up)
    b.store.rows[0]["status"] = "rejected"
    assert _run(tmp_path, 99.0, bridge=b) == 0 and len(b.store.rows) == 1


def test_three_dead_runs_give_up_and_say_so(tmp_path, real):
    sent = []
    _alert(tmp_path, then=dict(PLAN))
    for _ in range(3):
        with pytest.raises(KeyboardInterrupt):
            _run(tmp_path, 99.0, bridge=Bridge(die=1, exc=KeyboardInterrupt))
    b = Bridge()
    assert _run(tmp_path, 99.0, bridge=b, sent=sent) == 0 and not b.store.rows
    assert "3 runs died" in sent[0][0][1] and _book(tmp_path)[0]["status"] == "fired"


def test_unreadable_orders_are_not_no_orders(tmp_path, real):
    b = Bridge()
    _alert(tmp_path, status="firing", then=dict(PLAN))
    good, b.store.list = b.store.list, lambda **k: (_ for _ in ()).throw(__import__("sqlite3").OperationalError("locked"))
    assert _run(tmp_path, 99.0, bridge=b) == 0 and _book(tmp_path)[0]["status"] == "firing" and not b.store.rows
    b.store.list = good
    assert _run(tmp_path, 99.0, bridge=b) == 1


def test_an_interrupted_alert_can_be_removed(tmp_path, real):
    _alert(tmp_path, status="firing", then=dict(PLAN))
    assert "result" in agent.t_remove_alert(_ctx(tmp_path), {"id": "a1"})
    assert _run(tmp_path, 99.0, bridge=Bridge()) == 0 and _book(tmp_path)[0]["status"] == "removed"


def test_an_alert_removed_while_its_order_is_made_stays_removed(tmp_path, monkeypatch):
    _alert(tmp_path)

    def slow(*a, made=None, **k):
        assert "result" in agent.t_remove_alert(_ctx(tmp_path), {"id": "a1"})
        return []
    monkeypatch.setattr(ai, "place_orders", slow)
    _run(tmp_path, 99.0)
    assert _book(tmp_path)[0]["status"] == "removed"


def test_a_sale_goes_out_even_when_the_file_cannot_be_written(tmp_path, real, monkeypatch):
    b = Bridge()
    _alert(tmp_path, by_owner=False, then={"action": "sell", "qty": 2, "limit": 98.0})
    monkeypatch.setattr(alertbook, "save", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    for _ in range(2):
        _run(tmp_path, 99.0, bridge=b)
    assert len(b.store.rows) == 1
    b2 = Bridge()
    monkeypatch.undo()
    monkeypatch.setattr(ai, "quotes", lambda s: {})
    (tmp_path / "alerts.json").unlink()
    _alert(tmp_path, then=dict(PLAN))
    monkeypatch.setattr(alertbook, "save", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    _run(tmp_path, 99.0, bridge=b2)
    assert not b2.store.rows                                       # a buy waits until it can be marked


# ---------------------------------------------------------------- the file
def test_an_alert_set_while_the_prices_are_read_is_kept(tmp_path):
    _alert(tmp_path, below=100)

    def slow(syms):
        alertbook.add(tmp_path, dict(id="new", symbol="MSFT", below=200, status="active"))
        return {"WMT": {"last": 99.0}}
    agent.check_alerts(tmp_path, NS(alert=lambda *a, **k: None), quote=slow, bridge=None, now=NOW)
    assert {x["id"] for x in _book(tmp_path)} == {"a1", "new"}


def test_an_alert_removed_while_the_prices_are_read_does_not_fire(tmp_path, monkeypatch):
    seen, sent = [], []
    _orders(monkeypatch, seen=seen)
    _alert(tmp_path)

    def slow(syms):
        assert "result" in agent.t_remove_alert(_ctx(tmp_path), {"id": "a1"})
        return {"WMT": {"last": 99.0}}
    assert agent.check_alerts(tmp_path, NS(alert=lambda *a, **k: sent.append(a)), quote=slow, bridge=object(), now=NOW) == 0
    assert not seen and not sent and _book(tmp_path)[0]["status"] == "removed"


def test_active_alerts_are_never_dropped(tmp_path):
    alertbook.save(tmp_path, [dict(id="old", symbol="XOM", status="active"), dict(id="w", symbol="CAT", status="firing")]
                   + [dict(id=str(i), status="fired") for i in range(400)])
    al = _book(tmp_path)
    assert {"old", "w"} <= {x["id"] for x in al} and len(al) == 202 and al[-1]["id"] == "399"


def test_an_unreadable_file_is_not_overwritten(tmp_path):
    (tmp_path / "alerts.json").write_text("{broken")
    with pytest.raises(Exception):
        alertbook.add(tmp_path, dict(id="x", status="active"))
    assert (tmp_path / "alerts.json").read_text() == "{broken"


def test_the_crash_plan_writes_into_the_same_book(tmp_path):
    from ibkr_bridge import crashmind
    _alert(tmp_path, id="mine")
    crashmind._alert(tmp_path, "CAT", below=100, then={"action": "buy", "limits": [100], "crash_buyback": True})
    assert [(x["symbol"], x["status"]) for x in _book(tmp_path)] == [("WMT", "active"), ("CAT", "active")]


# ---------------------------------------------------------------- resting bids instead of alerts
def test_a_buy_below_the_market_from_the_owners_chat_goes_to_a_resting_order(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "_plan_quote", lambda s: 102.0)
    plan = {"action": "buy", "limits": [99, 95], "stop": 90}
    r = agent.t_set_alert(_ctx(tmp_path), {"symbol": "WMT", "below": 100, "then": dict(plan)})
    assert "propose_order" in r["error"] and not (tmp_path / "alerts.json").exists()
    ok = lambda job="ask", **kw: "result" in agent.t_set_alert(
        _ctx(tmp_path, job), {"symbol": "WMT", "then": dict(plan), **kw})
    assert ok(below=100, then={**plan, "wait_why": "the owner asked for an alert"})
    assert ok(above=110, then={**plan, "limits": [111]})                          # a buy above the market can't rest
    assert ok("agentic", below=100)                                               # Claude's own plan: unchanged
    assert ok(below=105, then={**plan, "limits": [103]})                            # a bid over the market isn't resting
    monkeypatch.setattr(agent, "_plan_quote", lambda s: None)
    assert ok(below=100)                                                          # no price: nothing is refused


def test_the_owner_is_told_the_market_status_does_not_block_their_plan(tmp_path):
    r = agent.t_set_alert(_ctx(tmp_path), {"symbol": "WMT", "above": 110, "then": {"action": "buy", "limits": [110]}})
    assert "does NOT block it" in r["result"]
    r = agent.t_set_alert(_ctx(tmp_path, "agentic"), {"symbol": "WMT", "above": 110, "then": {
        "action": "buy", "limits": [110]}})
    assert "does NOT block" not in r["result"]


def test_editing_an_alert_checks_its_prices(tmp_path, monkeypatch):
    _alert(tmp_path)
    assert "isn't a WMT price" in agent.t_edit_alert(_ctx(tmp_path), {"id": "a1", "then": {"limits": [10]}})["error"]
    assert "result" in agent.t_edit_alert(_ctx(tmp_path), {"id": "a1", "below": 97, "then": {"limits": [96]}})
    x = _book(tmp_path)[0]
    assert x["below"] == 97 and x["then"]["limits"] == [96] and x["then"]["stop"] == 90.0 and x["by_owner"] is True
    assert "result" in agent.t_edit_alert(_ctx(tmp_path), {"id": "a1", "below": 50, "then": {"limits": [49], "stop": 45}})


def test_claude_editing_the_owners_alert_makes_it_claudes(tmp_path):
    _alert(tmp_path)
    agent.t_edit_alert(_ctx(tmp_path, "agentic"), {"id": "a1", "below": 97})
    assert _book(tmp_path)[0]["by_owner"] is False


# ---------------------------------------------------------------- the owner's buys stay theirs
def test_background_claude_cannot_withdraw_a_buy_the_owner_asked_for(tmp_path):
    def ctx(job, **meta):
        p = {"id": "p", "status": "proposed", "intent": {"type": "stock_buy", "symbol": "WMT", "account": "live",
                                                          "meta": meta}}
        out = []
        return _ctx(tmp_path, job, NS(store=NS(get=lambda i: p, set_status=lambda *a: out.append(a)))), out
    for job, meta, gone in (("agentic", {"asked": True}, False), ("desk", {"asked": True}, False),
                            ("ask", {"asked": True}, True), ("agentic", {"asked": True, "auto": True}, True),
                            ("agentic", {"check": "c1"}, False), ("agentic", {"strategy": "swingdesk"}, True)):
        c, out = ctx(job, **meta)
        r = agent.t_withdraw_order(c, {"id": "p", "why": "x"})
        assert bool(out) is gone and ("error" in r) is not gone, (job, meta)


def test_background_claude_may_still_withdraw_a_sale_or_stop_the_owner_asked_for(tmp_path):
    for t in ("stock_stop", "stock_sell"):
        p = {"id": "p", "status": "proposed", "intent": {"type": t, "symbol": "WMT", "account": "live",
                                                          "meta": {"asked": True}}}
        c = _ctx(tmp_path, "agentic", NS(store=NS(get=lambda i: p, set_status=lambda *a: None)))
        assert "result" in agent.t_withdraw_order(c, {"id": "p", "why": "x", "reason": "other"})
    p = {"id": "p", "status": "proposed", "intent": {"type": "option_buy", "symbol": "SPY", "account": "live",
                                                      "meta": {"asked": True, "claude_decided": True}}}
    c = _ctx(tmp_path, "agentic", NS(store=NS(get=lambda i: p, set_status=lambda *a: None)))
    assert "result" in agent.t_withdraw_order(c, {"id": "p", "why": "x"})      # Claude decided this one itself
    for t in ("option_buy", "debit_spread_open", "put_spread_open", "csp_open"):
        p = {"id": "p", "status": "proposed", "intent": {"type": t, "symbol": "WMT", "account": "live",
                                                          "meta": {"asked": True}}}
        c = _ctx(tmp_path, "agentic", NS(store=NS(get=lambda i: p, set_status=lambda *a: None)))
        assert "error" in agent.t_withdraw_order(c, {"id": "p", "why": "x"})


def test_the_owners_own_ask_is_never_one_over_limit_idea_too_many(monkeypatch):
    monkeypatch.setattr(overlimit, "today_symbols", lambda s, n: {f"S{i}" for i in range(6)})
    monkeypatch.setattr(overlimit, "hard_caps", lambda *a: [])
    v = ["too much of one bet: XOM moves with CVX (that bet would be 40% of the account)"]
    it = dict(type="stock_buy", symbol="XOM", account="live", purpose="sleeve", rationale="")
    assert overlimit.apply({**it, "meta": {"asked": True}}, v, None, None, NOW)[1] == []
    assert overlimit.apply({**it, "meta": {"asked": True, "auto": True}}, v, None, None, NOW)[1]


# ---------------------------------------------------------------- tripwires use the same plan
class _Rem:
    def __init__(self):
        self.sent = []

    def alert(self, title, body, *a, **k):
        self.sent.append((title, k.get("push")))


def _wire(tmp_path, monkeypatch, then, by="claude", px=601.0, ids=(), lines=("x: refused by the risk check — y",)):
    _orders(monkeypatch, ids=ids, lines=lines)
    tripwires.add(tmp_path, "price", "SPY", above=600, why="w", plan="p", then=then, by=by, now=NOW)
    f = tripwires.check(tmp_path, {"SPY": {"last": px}}, None, NOW)
    r = _Rem()
    return tripwires.act(object(), r, tmp_path, f[0], {"SPY": {"last": px}}), r.sent


def test_a_wires_refused_plan_is_not_announced_as_ready(tmp_path, monkeypatch):
    buy = {"action": "buy", "limits": [599.0], "stop": 580.0}
    ok, sent = _wire(tmp_path, monkeypatch, dict(buy))
    assert ok and sent == [("SPY hit 600 — no order", False)]


def test_a_wires_refused_sale_and_the_owners_own_wire_ring(tmp_path, monkeypatch):
    _, sent = _wire(tmp_path, monkeypatch, {"action": "sell", "qty": 2, "limit": 599.0})
    assert sent == [("SPY hit 600 — no order", True)]
    (tmp_path / "tripwires.json").unlink()
    _, sent = _wire(tmp_path, monkeypatch, {"action": "buy", "limits": [599.0], "stop": 580.0}, by="Owner (chat)")
    assert sent == [("SPY hit 600 — no order", True)]


def test_a_wire_priced_for_another_ticker_wakes_claude(tmp_path, monkeypatch):
    ok, sent = _wire(tmp_path, monkeypatch, {"action": "buy", "limits": [50.0], "stop": 45.0})
    assert ok is False and not sent


def test_a_wire_keeps_the_plans_ticker(tmp_path):
    t = tripwires.add(tmp_path, "price", "SPY", above=600, why="w", plan="p", now=NOW,
                      then={"action": "buy", "symbol": "VTI", "limits": [50.0], "stop": 45.0})
    assert t["then"]["symbol"] == "VTI"


def test_an_alert_below_the_market_on_one_ticker_buying_another_is_allowed(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "_plan_quote", lambda s: {"SPY": 600.0, "VTI": 50.0}[s])
    r = agent.t_set_alert(_ctx(tmp_path), {"symbol": "SPY", "below": 590, "then": {
        "action": "buy", "symbol": "VTI", "limits": [49.0], "stop": 45.0}})
    assert "result" in r


def test_two_writers_lose_nothing(tmp_path):
    import threading
    def write(k):
        for i in range(25):
            alertbook.add(tmp_path, dict(id=f"{k}-{i}", status="active"))
    ts = [threading.Thread(target=write, args=(k,)) for k in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(_book(tmp_path)) == 100


def test_update_leaves_an_alert_that_changed_meanwhile(tmp_path):
    _alert(tmp_path, status="removed")
    assert alertbook.update(tmp_path, "a1", only_status="active", status="fired") is False
    assert _book(tmp_path)[0]["status"] == "removed"


def test_an_invalidation_of_the_alerts_ticker_is_caught_when_armed(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "_plan_quote", lambda s: 49.5)
    r = agent.t_set_alert(_ctx(tmp_path), {"symbol": "SPY", "above": 600, "then": {
        "action": "buy", "symbol": "VTI", "limits": [50.0], "stop": 45.0, "invalid_below": 590}})
    assert "590 is not under the VTI bids" in r["error"]
    for sym, ref, bid, inv in (("VTI", 50, 600, 49), ("NEM", 20, 100, 19)):      # and the other way round
        monkeypatch.setattr(agent, "_plan_quote", lambda s: bid)
        assert "error" in agent.t_set_alert(_ctx(tmp_path), {"symbol": sym, "below": ref, "then": {
            "action": "buy", "symbol": "SPY", "limits": [bid], "invalid_below": inv}})


def test_either_level_may_price_the_plan_and_wide_stops_are_fine(tmp_path):
    ok = lambda then, **kw: "result" in agent.t_set_alert(_ctx(tmp_path), {"symbol": "CAT", "then": then, **kw})
    assert ok({"action": "buy", "limits": [500], "stop": 450}, above=900, below=500)
    assert ok({"action": "buy", "limits": [10], "stop": 6, "invalid_below": 5.5}, above=10)
    assert not ok({"action": "buy", "limits": [10], "stop": 4.9}, above=10)
    assert not ok({"action": "buy", "limits": [100], "stop": 101}, above=100)
    assert not ok({"action": "buy", "limits": [60]}, above=100) and ok({"action": "buy", "limits": [66]}, above=100)
    assert not ok({"action": "buy", "limits": [140]}, above=100) and not ok({"action": "buy", "limit": 140}, above=100)


def test_two_wires_at_the_same_level_are_two_wires(tmp_path):
    add = lambda then: tripwires.add(tmp_path, "price", "CAT", below=100, why="w", plan="p", now=NOW, then=then)
    a, b = add({"action": "buy", "limits": [100]}), add({"action": "sell", "qty": 2, "limit": 99})
    assert a["id"] != b["id"]


def test_a_sale_is_armed_however_far_and_only_in_its_own_ticker(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "_plan_quote", lambda s: 100.0)
    c = _ctx(tmp_path)
    assert "result" in agent.t_set_alert(c, {"symbol": "CAT", "below": 60, "then": {
        "action": "sell", "qty": 3, "limit": 20}})
    assert "error" in agent.t_set_alert(c, {"symbol": "SPY", "below": 590, "then": {
        "action": "sell", "symbol": "VTI", "qty": 3, "limit": 50}})
    assert "result" in agent.t_set_alert(c, {"symbol": "CAT", "below": 60, "then": {
        "action": "buy", "limits": [59.5], "stop": 55, "wait_why": "asked for"}})                    # far below: fine
    assert alertbook.order_symbol({"symbol": "VTI", "then": {"action": "sell", "symbol": "BND"}}) == "VTI"
    with pytest.raises(ValueError):
        tripwires.clean_then({"action": "sell", "symbol": "BND", "qty": 1, "limit": 5}, "price")
    with pytest.raises(ValueError):
        tripwires.clean_then({"action": "buy", "symbol": "V T", "limits": [5]}, "price")


def test_a_sale_needs_no_quote(tmp_path, monkeypatch):
    seen = []
    _orders(monkeypatch, seen=seen)
    monkeypatch.setattr(agent, "_plan_quote", lambda s: None)
    _alert(tmp_path, then={"action": "sell", "symbol": "BND", "qty": 3, "limit": 98.0})
    _run(tmp_path, 99.0)
    assert seen and seen[0]["symbol"] == "WMT"


def test_no_price_for_the_other_ticker_means_no_buy(tmp_path, monkeypatch):
    seen = []
    _orders(monkeypatch, seen=seen)
    _alert(tmp_path, then={**PLAN, "symbol": "VTI"})
    _run(tmp_path, 99.0)
    assert not seen and "no live price for VTI" in _book(tmp_path)[0]["planStatus"]


def test_a_crash_buy_back_keeps_its_own_prices(tmp_path, monkeypatch):
    seen = []
    _orders(monkeypatch, seen=seen)
    _alert(tmp_path, by="crash", by_owner=False, below=None, above=100.0,
           then={"action": "buy", "limits": [100.0], "keep_qty": 2, "stop": 90.0, "crash_buyback": True})
    _run(tmp_path, 160.0, bridge=NS(store=Store(), keep_qty=False))
    assert seen and seen[0]["qty"] == 2


@pytest.mark.parametrize("k, v", [("below", 101.0), ("above", 120.0), ("then", {"action": "sell", "qty": 1, "limit": 1}),
                                  ("by_owner", False), ("note", "new")])
def test_an_alert_changed_while_the_prices_are_read_waits_for_the_next_pass(tmp_path, monkeypatch, k, v):
    seen = []
    _orders(monkeypatch, seen=seen)
    _alert(tmp_path)

    def slow(syms):
        alertbook.update(tmp_path, "a1", **{k: v})
        return {"WMT": {"last": 99.0}}
    assert agent.check_alerts(tmp_path, None, quote=slow, bridge=object(), now=NOW) == 0 and not seen


def test_one_bad_row_never_stops_the_others(tmp_path, monkeypatch):
    seen = []
    _orders(monkeypatch, seen=seen)
    alertbook.save(tmp_path, [{"status": "active"}, {"symbol": "AAA", "status": "active", "below": "x"}])
    _alert(tmp_path, by_owner=False)
    p = tmp_path / "alerts.json"
    p.write_text(json.dumps([7] + json.loads(p.read_text())))
    rm = lambda s: {"WMT": {"last": 99.0}, "AAA": {"last": 1.0}}
    assert agent.check_alerts(tmp_path, None, quote=rm, bridge=object(), now=NOW) == 1 and len(seen) == 1


def test_an_expired_alert_does_not_fire_and_rows_get_ids(tmp_path, monkeypatch):
    _orders(monkeypatch)
    _alert(tmp_path, id=None, expires="2026-12-01T09:00-05:00")
    al = _book(tmp_path)
    al[0].pop("id")
    (tmp_path / "alerts.json").write_text(json.dumps(al))
    assert _run(tmp_path, 99.0) == 0
    assert _book(tmp_path)[0]["status"] == "expired" and len(_book(tmp_path)[0]["id"]) == 10


def test_every_alert_gets_a_price(tmp_path, monkeypatch):
    """ai.quotes reads at most 12 names that aren't streamed, in alphabetical order."""
    for i in range(30):
        alertbook.add(tmp_path, dict(id=f"i{i}", symbol=f"S{i:02d}", below=10, status="active"))
    asked = []

    def q(syms):
        asked.append(len(syms))
        return {s: {"last": 9.0} for s in syms[:12]}
    assert agent.check_alerts(tmp_path, None, quote=q, now=NOW) == 30 and max(asked) <= 12


def test_an_unreadable_file_is_said_once_and_raises_nowhere(tmp_path):
    from ibkr_bridge import crashmind
    (tmp_path / "alerts.json").write_text("{broken")
    sent = []
    rm = NS(alert=lambda *a, **k: sent.append(a[0]))
    for _ in range(2):
        assert agent.check_alerts(tmp_path, rm, quote=lambda s: {}, now=NOW) == 0
    bad = NS(alert=lambda *a, **k: (_ for _ in ()).throw(OSError("supabase")))
    assert agent.check_alerts(tmp_path / "x", bad, quote=lambda s: {}, now=NOW) == 0
    assert sent == ["Price alerts can't be read"]
    assert crashmind._alert(tmp_path, "CAT", below=100) is False
    (tmp_path / "alerts.json").write_text('{"a": 1}')
    with pytest.raises(ValueError):
        alertbook.load(tmp_path)


def test_a_stuck_lock_does_not_hang(tmp_path, monkeypatch):
    import fcntl
    monkeypatch.setattr(alertbook, "LOCK_WAIT_S", 0.1)
    _alert(tmp_path)
    with open(tmp_path / "alerts.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        with pytest.raises(TimeoutError):
            alertbook.add(tmp_path, dict(id="x"))
        assert _run(tmp_path, 99.0) == 0


def test_a_wire_is_handled_once_its_order_exists_even_if_the_push_fails(tmp_path, real):
    tripwires.add(tmp_path, "price", "WMT", below=100, why="w", plan="p", then=dict(PLAN), now=NOW)
    f = tripwires.check(tmp_path, {"WMT": {"last": 99.0}}, None, NOW)
    b = Bridge(die=2)
    rem = NS(alert=lambda *a, **k: (_ for _ in ()).throw(OSError("supabase")))
    assert tripwires.act(b, rem, tmp_path, f[0], {"WMT": {"last": 99.0}}) is True and len(b.store.rows) == 1
    b.die = None
    assert tripwires.act(b, rem, tmp_path, f[0], {"WMT": {"last": 99.0}}) is True and len(b.store.rows) == 1


def test_the_owners_wire_with_a_bad_price_rings(tmp_path, monkeypatch):
    ok, sent = _wire(tmp_path, monkeypatch, {"action": "buy", "limits": [50.0], "stop": 45.0}, by="Owner (chat)")
    assert ok and sent == [("SPY hit 600 — no order", True)]


def test_alert_names_are_streamed(tmp_path):
    from ibkr_bridge import stream
    _alert(tmp_path)
    _alert(tmp_path, id="a2", symbol="ZZZ", status="fired")
    s = stream.symbols(tmp_path)
    _alert(tmp_path, id="a3", symbol="SPY", then={"action": "buy", "symbol": "NEM", "limits": [9]})
    s = stream.symbols(tmp_path)
    assert "WMT" in s and "NEM" in s and "ZZZ" not in s


def test_the_crash_plan_goes_on_when_its_alert_cannot_be_saved(tmp_path, monkeypatch):
    from ibkr_bridge import crashmind
    monkeypatch.setattr(alertbook, "add", lambda *a: (_ for _ in ()).throw(ValueError("broken")))
    b = Bridge()
    held = [dict(symbol=s, qty=10, avg=100.0) for s in ("CAT", "AAPL")]
    d = {"positions": [dict(symbol="CAT", action="trim", sell_now=3, then_sell=[{"below": 80, "qty": 2}], why="w",
                            buy_back=[{"qty": 2, "when": "above", "level": 95}]),
                       dict(symbol="AAPL", action="sell", why="w")]}
    made, lines = crashmind.execute(b, tmp_path, d, held, {"CAT": {"last": 90.0}, "AAPL": {"last": 90.0}}, "regular",
                                    NS(slip=.01, ext_slip=.015, night_slip=.03), "crash", "SPY -3%")
    assert [p["intent"]["symbol"] for p in made] == ["CAT", "AAPL"] and sum("NOT ARMED" in x for x in lines) == 2


def test_a_firing_alert_cannot_be_called_removed(tmp_path, monkeypatch):
    import fcntl
    _alert(tmp_path, status="firing")
    (tmp_path / "locks").mkdir()
    for kw in ({"id": "a1"}, {"symbol": "WMT", "all": True}):
        with open(tmp_path / "locks" / "alerts_run.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            assert "firing right now" in agent.t_remove_alert(_ctx(tmp_path), kw)["error"]
    assert _book(tmp_path)[0]["status"] == "firing"
    assert "result" in agent.t_remove_alert(_ctx(tmp_path), {"symbol": "WMT", "all": True})


def test_an_unwritable_file_never_holds_a_sale_back(tmp_path, real, monkeypatch):
    b = Bridge()
    _alert(tmp_path, id="old", expires="2026-11-01")                    # this row wants a write of its own
    _alert(tmp_path, by_owner=False, then={"action": "sell", "qty": 2, "limit": 98.0})
    monkeypatch.setattr(alertbook, "save", lambda *a: (_ for _ in ()).throw(OSError("read-only")))
    _run(tmp_path, 99.0, bridge=b)
    assert len(b.store.rows) == 1


def test_a_failed_price_read_stops_only_its_own_names(tmp_path, monkeypatch):
    for i in range(11):
        alertbook.add(tmp_path, dict(id=f"i{i}", symbol=f"S{i:02d}", below=10, status="active"))
    sent = []

    def q(syms):
        if "S00" in syms:
            raise ConnectionError("yahoo down")
        return {s: {"last": 9.0} for s in syms}
    assert agent.check_alerts(tmp_path, NS(alert=lambda *a, **k: sent.append(a[0])), quote=q, now=NOW) == 1
    assert sent == ["S10 hit 10"]


def test_a_plain_alert_is_sent_once(tmp_path):
    _alert(tmp_path, then=None, by_owner=False)
    rm = NS(alert=lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        agent.check_alerts(tmp_path, rm, quote=lambda s: {"WMT": {"last": 99.0}}, bridge=NS(store=Store()), now=NOW)
    assert _run(tmp_path, 99.0, bridge=NS(store=Store())) == 0      # a second event could start a second position


def test_a_sale_that_failed_before_any_order_is_made_again(tmp_path, real):
    b, sent = Bridge(die=1), []
    _alert(tmp_path, by_owner=False, then={"action": "sell", "qty": 2, "limit": 98.0})
    _run(tmp_path, 99.0, bridge=b, sent=sent)
    assert "trying again" in sent[0][0][1] and _book(tmp_path)[0]["status"] == "firing"
    b.die = None
    assert _run(tmp_path, 99.0, bridge=b, sent=sent) == 1 and len(b.store.rows) == 1
    for buy in (dict(PLAN),):
        (tmp_path / "alerts.json").unlink()
        _alert(tmp_path, then=buy)
        _run(tmp_path, 99.0, bridge=Bridge(die=1))
        assert _book(tmp_path)[0]["status"] == "fired"
    (tmp_path / "alerts.json").unlink()
    _alert(tmp_path, by_owner=False, then={"action": "sell", "qty": 2, "limit": 98.0}, runs=2)
    _run(tmp_path, 99.0, bridge=Bridge(die=1), sent=sent)
    assert _book(tmp_path)[0]["status"] == "fired" and "trying again" not in sent[-1][0][1]


def test_a_gap_does_not_turn_the_owners_bid_into_another_tickers_price(tmp_path, monkeypatch):
    seen = []
    _orders(monkeypatch, seen=seen)
    _alert(tmp_path, then={"action": "buy", "limits": [98.0], "stop": 60.0})
    _run(tmp_path, 70.0)
    assert seen[0]["limits"] == [70.14]                       # 70 + 0.2%


def test_a_sale_that_exists_is_not_tried_again(tmp_path, monkeypatch):
    def fake(bridge, orders, q, state, made=None):
        made.append({"id": "p1"})
        raise RuntimeError("after the order")
    monkeypatch.setattr(ai, "place_orders", fake)
    _alert(tmp_path, by_owner=False, then={"action": "sell", "qty": 2, "limit": 98.0})
    _run(tmp_path, 99.0)
    assert _book(tmp_path)[0]["status"] == "fired" and _book(tmp_path)[0]["orderIds"] == ["p1"]
