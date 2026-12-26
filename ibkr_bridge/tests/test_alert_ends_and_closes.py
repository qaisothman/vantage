"""Every alert ends, "closes above / below" alerts are judged on the closing price, and Claude's own tripwires
never ring on their own.
"""
import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace as NS

from ibkr_bridge import agent, agentic, alertbook, tripwires
from ibkr_bridge.store import ET


def _ctx(tmp_path, job="ask"):
    c = agent.Ctx(NS(state_path=tmp_path), question="set it")
    c.job = job
    return c


def _al(tmp_path):
    return json.loads((tmp_path / "alerts.json").read_text())


def _backdate(tmp_path, at="2026-12-01T10:00-05:00"):
    """Alerts made with set_alert carry today's time; the close tests replay older sessions."""
    with alertbook.locked(tmp_path):
        al = alertbook.load(tmp_path)
        for x in al:
            x["at"] = at
        alertbook.save(tmp_path, al)


class Rm:
    def __init__(self):
        self.sent = []

    def alert(self, title, body, *a, **k):
        self.sent.append(dict(title=title, body=body, **k))


# ---------------------------------------------------------------- end dates
def test_every_new_alert_gets_an_end(tmp_path):
    agent.t_set_alert(_ctx(tmp_path), {"symbol": "NEE", "above": 100})                 # the owner's (chat): 30 days
    agent.t_set_alert(_ctx(tmp_path, job="agentic"), {"symbol": "CAT", "below": 200})    # Claude's own: 14 days
    agent.t_set_alert(_ctx(tmp_path), {"symbol": "MSFT", "above": 250, "days": 3})
    agent.t_set_alert(_ctx(tmp_path), {"symbol": "JNJ", "above": 200, "days": 500})     # capped at 90
    now = datetime.now(ET)
    ends = {x["symbol"]: datetime.fromisoformat(x["expires"]) for x in _al(tmp_path)}
    for sym, days in (("NEE", 30), ("CAT", 14), ("MSFT", 3), ("JNJ", 90)):
        assert (ends[sym].date() - now.date()).days == days, sym          # calendar days (DST may shift the hour)


def test_old_alerts_without_an_end_expire_and_it_shows_in_the_inbox(tmp_path):
    alertbook.add(tmp_path,
                  dict(id="own", symbol="PLD", above=50, by="claude", by_owner=False, status="active",
                       at="2026-11-10T08:57-05:00"),
                  dict(id="mine", symbol="NEE", above=100, by="claude", by_owner=True, status="active",
                       at="2026-12-01T07:16-05:00"),
                  dict(id="nodate", symbol="XYZ", above=10, by="claude", status="active"),
                  dict(id="spy", symbol="SPY", below=590, by="claude", status="active",
                       at="2026-12-10T16:16-05:00", expires="2026-12-14T16:16-05:00"))
    rm = Rm()
    now = datetime(2026, 12, 15, 11, 0, tzinfo=ET)
    agent.check_alerts(tmp_path, rm, quote=lambda syms: {}, bridge=None, now=now)
    st = {x["id"]: (x["status"], x.get("expires")) for x in _al(tmp_path)}
    assert st["own"][0] == "expired" and st["own"][1].startswith("2026-11-24")        # Claude's own: set date + 14 days
    assert st["mine"][0] == "active"  # the owner's: 30 days, not reached yet
    assert st["nodate"][0] == "active" and st["nodate"][1]                               # gets an end from now
    assert st["spy"][0] == "expired"
    notes = [m for m in rm.sent if m["title"].startswith("Alert")]
    assert len(notes) == 1 and "PLD" in notes[0]["title"] and "SPY" in notes[0]["title"]
    assert notes[0]["push"] is False                                                      # inbox only


def test_edit_alert_days_moves_the_end(tmp_path):
    agent.t_set_alert(_ctx(tmp_path), {"symbol": "NEE", "above": 100, "days": 2})
    aid = _al(tmp_path)[0]["id"]
    agent.t_edit_alert(_ctx(tmp_path), {"id": aid, "days": 20})
    end = datetime.fromisoformat(_al(tmp_path)[0]["expires"])
    assert abs(end.astimezone(timezone.utc) - datetime.now(timezone.utc) - timedelta(days=20)) < timedelta(minutes=2)


# ---------------------------------------------------------------- close alerts
FRI = datetime(2026, 12, 11, 16, 20, tzinfo=ET)          # Friday: the last session of its week


def test_close_window():
    assert agent.close_window(datetime(2026, 12, 11, 15, 59, tzinfo=ET)) is None         # before the close
    assert agent.close_window(datetime(2026, 12, 11, 16, 5, tzinfo=ET)) is None          # the close not settled yet
    assert agent.close_window(FRI) == (date(2026, 12, 11), True)
    assert agent.close_window(datetime(2026, 12, 10, 16, 20, tzinfo=ET)) == (date(2026, 12, 10), False)
    assert agent.close_window(datetime(2026, 12, 12, 16, 20, tzinfo=ET)) is None         # Saturday
    assert agent.close_window(datetime(2026, 11, 27, 13, 15, tzinfo=ET)) == (date(2026, 11, 27), True)  # half day


def test_a_close_alert_ignores_intraday_prints(tmp_path):
    agent.t_set_alert(_ctx(tmp_path), {"symbol": "AMT", "above": 100, "on": "close", "period": "week"})
    x = _al(tmp_path)[0]
    assert x["on"] == "close" and x["period"] == "week"
    rm = Rm()
    n = agent.check_alerts(tmp_path, rm, quote=lambda syms: {"AMT": {"last": 100.5}}, bridge=None,
                           now=datetime(2026, 12, 11, 13, 11, tzinfo=ET))
    # an intraday print above the level: no ring
    assert n == 0 and not rm.sent and _al(tmp_path)[0]["status"] == "active"


def test_a_weekly_close_alert_waits_for_the_week_and_fires_on_the_close(tmp_path):
    agent.t_set_alert(_ctx(tmp_path), {"symbol": "AMT", "above": 100, "on": "close", "period": "week"})
    _backdate(tmp_path)
    rm = Rm()
    asked = []
    closes = lambda syms, d: (asked.append((tuple(syms), d)), {"AMT": 102.0})[1]
    # Thursday after the close: not the week's last session -> not judged
    agent.check_close_alerts(tmp_path, rm, now=datetime(2026, 12, 10, 16, 20, tzinfo=ET), closes=closes)
    assert not asked and _al(tmp_path)[0]["status"] == "active"
    n = agent.check_close_alerts(tmp_path, rm, now=FRI, closes=closes)
    assert n == 1 and _al(tmp_path)[0]["status"] == "fired" and _al(tmp_path)[0]["price"] == 102.0
    assert rm.sent and rm.sent[0]["title"] == "AMT week closed above 100"


def test_a_daily_close_alert_not_reached_is_checked_once_per_day(tmp_path):
    agent.t_set_alert(_ctx(tmp_path), {"symbol": "NEE", "below": 85, "on": "close"})
    _backdate(tmp_path)
    rm, asked = Rm(), []
    closes = lambda syms, d: (asked.append(d), {"NEE": 88.0})[1]
    t = datetime(2026, 12, 10, 16, 20, tzinfo=ET)
    assert agent.check_close_alerts(tmp_path, rm, now=t, closes=closes) == 0
    x = _al(tmp_path)[0]
    assert x["status"] == "active" and x["closeChecked"] == "2026-12-10" and x["lastClose"] == 88.0
    agent.check_close_alerts(tmp_path, rm, now=t + timedelta(minutes=10), closes=closes)
    assert len(asked) == 1                                                                # once a day
    # a missing close is tried again later (not marked checked)
    agent.check_close_alerts(tmp_path, rm, now=datetime(2026, 12, 11, 16, 20, tzinfo=ET), closes=lambda s, d: {})
    assert _al(tmp_path)[0].get("closeChecked") == "2026-12-10"
    n = agent.check_close_alerts(tmp_path, rm, now=datetime(2026, 12, 11, 16, 30, tzinfo=ET),
                                 closes=lambda s, d: {"NEE": 84.0})
    assert n == 1 and rm.sent[0]["title"] == "NEE closed below 85"


def test_a_close_alert_with_a_plan_prepares_its_order(tmp_path, monkeypatch):
    import ibkr_bridge.ai as ai_
    calls = []
    monkeypatch.setattr(ai_, "place_orders", lambda bridge, orders, q, state, made=None:
                        (made.append({"id": "p1"}), calls.append(orders[0])) and ["PREPARED"])
    monkeypatch.setattr(agent, "_rests_now", lambda *a: True)          # even a bid under the market: a close alert
    r = agent.t_set_alert(_ctx(tmp_path), {"symbol": "NEE", "below": 90, "on": "close", "then": {
        "action": "buy", "limits": [89.5], "stop": 84}})                 # is the confirmation itself
    assert "error" not in r, r
    agent.t_set_alert(_ctx(tmp_path), {"symbol": "NEE", "above": 95, "on": "close", "then": {
        "action": "buy", "limits": [95.5], "stop": 88}})
    with alertbook.locked(tmp_path):
        al = alertbook.load(tmp_path)
        al = [x for x in al if x.get("above")]
        alertbook.save(tmp_path, al)
    _backdate(tmp_path)
    rm = Rm()
    n = agent.check_close_alerts(tmp_path, rm, bridge=object(), now=datetime(2026, 12, 10, 16, 20, tzinfo=ET),
                                 closes=lambda s, d: {"NEE": 96.0})
    assert n == 1 and calls and calls[0]["limits"] == [95.5]
    assert rm.sent[0]["title"].startswith("NEE closed above 95 — order ready")


# ---------------------------------------------------------------- Claude's own tripwires
def _wire(by):
    t = dict(id="w1", kind="price", symbol="SPY", below=600, by=by, why="re-check risk", plan="re-check",
             set="2026-12-15T13:32:20+00:00", firedText="SPY 599.00 <= 600")
    return tripwires.to_event(t)


def test_claudes_own_wire_never_rings_by_itself():
    own, by_owner = _wire("claude (round)"), _wire("Owner (chat)")
    assert agentic.own_wire(own) and not agentic.own_wire(by_owner)
    item = dict(priority="high", title="SPY under 600 — stops checked")
    assert not agentic.rings([own], [], [], item)                    # nothing done, nothing for the owner
    assert agentic.rings([by_owner], [], [], item)                        # the owner's wire still rings
    assert agentic.rings([own], [{"id": "p"}], [], item)             # an order made -> rings
    assert agentic.rings([own], [], [], dict(item, needs_owner=True))  # Claude says the owner is needed -> rings


def test_when_claude_cant_look_the_owners_wire_rings_and_claudes_goes_to_the_inbox():
    rm = Rm()
    agentic._plain(rm, [_wire("claude"), _wire("Owner (chat)")], "today's Claude budget is used")
    assert rm.sent[0]["push"] is False and not rm.sent[0]["must"]
    assert rm.sent[1]["push"] is True and rm.sent[1]["must"]


def test_an_empty_tool_turn_ends_the_run_instead_of_breaking_it(tmp_path, monkeypatch):
    """A turn that stops for a tool and names none of ours has no result to send back, and an empty message is refused."""
    from ibkr_bridge import ai
    from ibkr_bridge.config import Config
    cfg = Config(state_dir=str(tmp_path))
    cfg.ai.enabled = True
    monkeypatch.setattr(ai, "api_key", lambda cfg: "k", raising=False)
    monkeypatch.setattr(ai, "spend", lambda *a, **k: None)
    sent = []

    def post(body, key):
        sent.append(json.loads(json.dumps(body["messages"])))
        return {"stop_reason": "tool_use", "usage": {},
                "content": [{"type": "text", "text": "Looked: nothing to do."},
                            {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "x"}}]}
    out = agent.run(cfg, "check", post=post, job="agentic", log=lambda m: None)
    assert out["answer"].startswith("Looked") and len(sent) == 1
    assert all(m["content"] for m in sent[-1])


def test_a_close_alert_set_after_the_bell_waits_for_the_next_close(tmp_path):
    alertbook.add(tmp_path, dict(id="n", symbol="NEE", below=85, on="close", period="day", by="claude", by_owner=True,
                                 status="active", at="2026-12-10T17:00-05:00"))
    rm = Rm()
    asked = []
    closes = lambda s, d: (asked.append(d), {"NEE": 84.0})[1]
    assert agent.check_close_alerts(tmp_path, rm, now=datetime(2026, 12, 10, 17, 5, tzinfo=ET), closes=closes) == 0
    assert not asked and _al(tmp_path)[0]["status"] == "active"
    assert agent.check_close_alerts(tmp_path, rm, now=datetime(2026, 12, 11, 16, 20, tzinfo=ET), closes=closes) == 1


def test_missing_closes_are_given_up_after_a_few_tries(tmp_path):
    agent.t_set_alert(_ctx(tmp_path), {"symbol": "ZZZ", "below": 5, "on": "close"})
    agent.t_set_alert(_ctx(tmp_path), {"symbol": "NEE", "below": 50, "on": "close"})
    _backdate(tmp_path)
    t = datetime(2026, 12, 10, 16, 20, tzinfo=ET)
    for i in range(agent.CLOSE_TRIES):                  # the read works (NEE has a close), ZZZ never comes back
        agent.check_close_alerts(tmp_path, Rm(), now=t + timedelta(minutes=5 * i), closes=lambda s, d: {"NEE": 88.0})
    x = next(a for a in _al(tmp_path) if a["symbol"] == "ZZZ")
    assert x["closeChecked"] == "2026-12-10" and x["status"] == "active"


def test_an_empty_read_for_every_name_is_a_failed_read(tmp_path):
    """yfinance logs 'Failed download' and returns an empty frame instead of raising: that counts as a failed read."""
    agent.t_set_alert(_ctx(tmp_path), {"symbol": "NEE", "below": 85, "on": "close"})
    _backdate(tmp_path)
    t = datetime(2026, 12, 10, 16, 20, tzinfo=ET)
    for i in range(agent.CLOSE_TRIES + 2):
        agent.check_close_alerts(tmp_path, Rm(), now=t + timedelta(minutes=5 * i), closes=lambda s, d: {})
    x = _al(tmp_path)[0]
    assert not x.get("closeTries") and not x.get("closeChecked")


def test_a_slow_closing_price_never_holds_the_loop(tmp_path, monkeypatch):
    import time as _t
    monkeypatch.setattr(agent, "CLOSE_TIMEOUT_S", 0.2)
    agent.t_set_alert(_ctx(tmp_path), {"symbol": "NEE", "below": 85, "on": "close"})
    _backdate(tmp_path)
    t0 = _t.monotonic()
    agent.check_close_alerts(tmp_path, Rm(), now=datetime(2026, 12, 10, 16, 20, tzinfo=ET),
                             closes=lambda s, d: (_t.sleep(2), {"NEE": 80.0})[1])
    assert _t.monotonic() - t0 < 1.5 and _al(tmp_path)[0]["status"] == "active"


def test_an_alert_edited_meanwhile_is_not_marked_checked(tmp_path):
    agent.t_set_alert(_ctx(tmp_path), {"symbol": "NEE", "below": 85, "on": "close"})
    _backdate(tmp_path)
    x = dict(_al(tmp_path)[0])
    agent.t_edit_alert(_ctx(tmp_path), {"id": x["id"], "below": 90})
    assert agent._update_same(tmp_path, x, closeChecked="2026-12-10") is False
    assert "closeChecked" not in _al(tmp_path)[0]


def test_a_sale_plan_alert_never_ends_by_itself(tmp_path):
    agent.t_set_alert(_ctx(tmp_path, job="agentic"), {"symbol": "NEE", "below": 80, "then": {
        "action": "sell", "qty": 5, "limit": 79.5}})
    x = _al(tmp_path)[0]
    assert "expires" not in x
    agent.check_alerts(tmp_path, Rm(), quote=lambda syms: {}, now=datetime.now(ET) + timedelta(days=60))
    assert _al(tmp_path)[0]["status"] == "active" and "expires" not in _al(tmp_path)[0]


def test_an_ended_below_alert_on_a_holding_rings(tmp_path):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(
        {"all_positions": [dict(symbol="LIN", sec_type="STK", qty=0.5)]}))
    alertbook.add(tmp_path, dict(id="a", symbol="LIN", below=100, by="claude", by_owner=False, status="active",
                                 at="2026-12-04T00:01-05:00", note="the exit line"),
                  dict(id="b", symbol="PLD", above=50, by="claude", by_owner=False, status="active",
                       at="2026-11-10T08:57-05:00"))
    rm = Rm()
    agent.check_alerts(tmp_path, rm, quote=lambda syms: {}, now=datetime(2026, 12, 19, 10, 0, tzinfo=ET))
    rung = [m for m in rm.sent if m.get("must")]
    assert len(rung) == 1 and "LIN" in rung[0]["title"] and "still hold" in rung[0]["body"]
    assert [m for m in rm.sent if "PLD" in m["title"] and m["push"] is False]


def test_an_end_stored_in_utc_ends_on_time():
    assert alertbook.ended("2026-12-15T15:00:00+00:00", datetime(2026, 12, 15, 10, 1, tzinfo=ET))
    assert not alertbook.ended("2026-12-15T15:00:00+00:00", datetime(2026, 12, 15, 9, 59, tzinfo=ET))
    assert alertbook.end_of(dict(at="2026-12-01T15:00:00+00:00")).startswith("2026-12-15T10:00")


def test_a_wire_whose_sale_failed_still_rings_when_claude_cant_look():
    t = dict(id="w", kind="price", symbol="NEE", below=80, by="claude", then={"action": "sell", "qty": 5, "limit": 79},
             set="2026-12-15T13:32:20+00:00", firedText="NEE 79.50 <= 80")
    ev = tripwires.to_event(t)
    assert ev["sale"] and not agentic.own_wire(ev)
    rm = Rm()
    agentic._plain(rm, [ev], "Claude couldn't look")
    assert rm.sent[0]["push"] is True and rm.sent[0]["must"]


def test_a_firing_close_alert_is_recovered_in_the_close_window(tmp_path):
    alertbook.add(tmp_path, dict(id="f", symbol="NEE", below=85, on="close", by="claude", by_owner=True, status="firing",
                                 at="2026-12-09T10:00-05:00", then={"action": "sell", "qty": 5, "limit": 84}, runs=1))
    store = NS(list=lambda limit=5000: [])
    agent.check_close_alerts(tmp_path, Rm(), bridge=NS(store=store), now=datetime(2026, 12, 10, 16, 20, tzinfo=ET),
                             closes=lambda s, d: {"NEE": 86.0})
    assert _al(tmp_path)[0]["status"] == "active"                 # nothing was made: armed again for the next close


def test_a_failed_close_read_is_not_a_miss(tmp_path):
    agent.t_set_alert(_ctx(tmp_path), {"symbol": "NEE", "below": 85, "on": "close"})
    _backdate(tmp_path)

    def down(s, d):
        raise ConnectionError("yahoo down")
    t = datetime(2026, 12, 10, 16, 20, tzinfo=ET)
    for i in range(agent.CLOSE_TRIES + 2):
        agent.check_close_alerts(tmp_path, Rm(), now=t + timedelta(minutes=5 * i), closes=down)
    x = _al(tmp_path)[0]
    assert not x.get("closeTries") and not x.get("closeChecked")


def test_a_sale_close_alert_given_up_rings(tmp_path):
    agent.t_set_alert(_ctx(tmp_path), {"symbol": "NEE", "below": 85, "on": "close", "then": {
        "action": "sell", "qty": 5, "limit": 84}})
    agent.t_set_alert(_ctx(tmp_path), {"symbol": "MSFT", "below": 50, "on": "close"})
    _backdate(tmp_path)
    rm = Rm()
    t = datetime(2026, 12, 10, 16, 20, tzinfo=ET)
    for i in range(agent.CLOSE_TRIES):
        agent.check_close_alerts(tmp_path, rm, now=t + timedelta(minutes=5 * i), closes=lambda s, d: {"MSFT": 200.0})
    rung = [m for m in rm.sent if m.get("must")]
    assert len(rung) == 1 and "SALE plan" in rung[0]["body"]


def test_a_sale_alert_ends_once_the_holding_is_gone(tmp_path):
    agent.t_set_alert(_ctx(tmp_path, job="agentic"), {"symbol": "NEE", "below": 80, "then": {
        "action": "sell", "qty": 5, "limit": 79.5}})
    t0 = datetime.now(ET)

    def snap(at, qty):
        (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(
            {"at": at.isoformat(), "all_positions": [dict(symbol="NEE", sec_type="STK", qty=qty)] if qty else []}))
    snap(t0, 5)
    agent.check_alerts(tmp_path, Rm(), quote=lambda s: {}, now=t0)
    assert _al(tmp_path)[0]["status"] == "active" and "unheldSince" not in _al(tmp_path)[0]
    snap(t0 - timedelta(hours=2), 0)                              # stale snapshot: unknown, never "gone"
    agent.check_alerts(tmp_path, Rm(), quote=lambda s: {}, now=t0)
    assert "unheldSince" not in _al(tmp_path)[0]
    snap(t0, 0)
    agent.check_alerts(tmp_path, Rm(), quote=lambda s: {}, now=t0)
    assert _al(tmp_path)[0]["status"] == "active"                 # seen once
    agent.check_alerts(tmp_path, Rm(), quote=lambda s: {}, now=t0 + timedelta(minutes=15))
    assert _al(tmp_path)[0]["status"] == "active"                 # the SAME snapshot again never ends it
    snap(t0 + timedelta(minutes=5), 0)
    agent.check_alerts(tmp_path, Rm(), quote=lambda s: {}, now=t0 + timedelta(minutes=5))
    assert _al(tmp_path)[0]["status"] == "active"                 # 5 minutes later: not yet
    rm = Rm()
    snap(t0 + timedelta(minutes=11), 0)
    agent.check_alerts(tmp_path, rm, quote=lambda s: {}, now=t0 + timedelta(minutes=11))
    x = _al(tmp_path)[0]
    assert x["status"] == "expired" and x["endedWhy"] == "the holding is gone"
    assert rm.sent and rm.sent[0]["push"] is False


def test_an_ended_buy_plan_on_a_holding_does_not_ring(tmp_path):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(
        {"all_positions": [dict(symbol="NEE", sec_type="STK", qty=5)]}))
    alertbook.add(tmp_path, dict(id="a", symbol="NEE", below=80, by="claude", by_owner=False, status="active",
                                 at="2026-11-20T10:00-05:00", then={"action": "buy", "limits": [79.5], "stop": 74}))
    rm = Rm()
    agent.check_alerts(tmp_path, rm, quote=lambda s: {}, now=datetime(2026, 12, 15, 10, 0, tzinfo=ET))
    assert not [m for m in rm.sent if m.get("must")] and _al(tmp_path)[0]["status"] == "expired"


def test_a_level_edited_after_the_bell_waits_for_the_next_close(tmp_path):
    alertbook.add(tmp_path, dict(id="n", symbol="NEE", below=85, on="close", period="day", by="claude", by_owner=True,
                                 status="active", at="2026-12-01T10:00-05:00", edited="2026-12-10T17:00-05:00"))
    asked = []
    agent.check_close_alerts(tmp_path, Rm(), now=datetime(2026, 12, 10, 17, 5, tzinfo=ET),
                             closes=lambda s, d: (asked.append(d), {"NEE": 84.0})[1])
    assert not asked


def test_a_recovered_close_alert_that_gave_up_rings(tmp_path):
    alertbook.add(tmp_path, dict(id="f", symbol="NEE", below=85, on="close", by="claude", by_owner=True, status="firing",
                                 at="2026-12-09T10:00-05:00", then={"action": "sell", "qty": 5, "limit": 84},
                                 runs=alertbook.MAX_RUNS))
    rm = Rm()
    agent.check_close_alerts(tmp_path, rm, bridge=NS(store=NS(list=lambda limit=5000: [])),
                             now=datetime(2026, 12, 10, 16, 20, tzinfo=ET), closes=lambda s, d: {})
    assert _al(tmp_path)[0]["status"] == "fired"
    assert [m for m in rm.sent if "interrupted" in m["title"] and m.get("must")]


def test_a_sale_plan_set_before_its_buy_fills_waits_for_the_shares(tmp_path):
    agent.t_set_alert(_ctx(tmp_path), {"symbol": "NEE", "below": 75, "then": {"action": "sell", "qty": 5, "limit": 74.5}})
    t0 = datetime.now(ET)
    for i in range(4):                                  # never held yet: the buy hasn't filled
        (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(
            {"at": (t0 + timedelta(minutes=10 * i)).isoformat(), "all_positions": []}))
        agent.check_alerts(tmp_path, Rm(), quote=lambda s: {}, now=t0 + timedelta(minutes=10 * i))
    assert _al(tmp_path)[0]["status"] == "active" and "unheldSince" not in _al(tmp_path)[0]


def test_an_account_that_failed_to_read_is_never_read_as_unheld(tmp_path):
    t0 = datetime.now(ET)
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(
        {"at": t0.isoformat(), "all_positions": [], "accounts": [dict(id="x", error="timeout")]}))
    assert agent._snap_held(tmp_path, t0) == (None, None)
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(
        {"at": t0.isoformat(), "all_positions": [dict(symbol="BRK B", sec_type="STK", qty=2)]}))
    held, _ = agent._snap_held(tmp_path, t0)
    assert held[agent._norm_sym("BRK-B")] == 2


def test_an_unreadable_snapshot_time_is_unknown(tmp_path):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({"at": "yesterday-ish", "all_positions": []}))
    assert agent._snap_held(tmp_path, datetime.now(ET)) == (None, None)
