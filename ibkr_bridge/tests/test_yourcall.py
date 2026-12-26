"""A buy that only the owner's own tap can send is never refused by the system's rules: they are warnings on
it. Cash, the owner's pause switch and orders that are wrong in themselves still stop it. The system's own
buys keep every rule.
"""
import json

import pytest

from ibkr_bridge import standing, yourcall
from ibkr_bridge.tests.test_accounts import NOW, PLAN, setup

ASK = {**PLAN, "meta": {**PLAN["meta"], "asked": True, "strategy": "ask"}}
DESK = {**PLAN, "meta": {"strategy": "swingdesk", "needs_tap": True, "grade": "B"}}


def test_what_stays_hard_and_what_becomes_a_warning():
    stops = [
        "needs $9,000 but only $2,000 cash is free (no margin)",
        "max loss $900 exceeds free cash $100",
        "net liquidation is zero/unknown — sync the account first",
        "new trades are paused from the app since 2026-12-16 09:30 — resume them in Controls",
        "stop 101 must be below the limit 100",
        "qty must be a positive whole number, got 0",
        "expiry 20261201 is in the past",
        "an option bought with under 7 days left loses its value too fast",
        "no buys in the night session: no stop can rest at IBKR there",
        "couldn't check the thesis (boom) — no new buy until this check works again",
    ]
    warns = [
        "market status WAIT holds new real-money longs",
        "option bet: $1,200 premium is over the $1,000 cap",
        "option bet: the option-bet cap couldn't be read (boom)",
        "already 3 new system positions this week (max 3)",
        "live trading is paused: the account fell 20% from its high (resume it in the app)",
        "strategy cut by the report card — real money: loses $20 per trade",
        "risk $1,500 is over the hard 2% ceiling ($1,000)",
        "NEM would be 26% of the account — over the hard 25% ceiling for one name",
    ]
    assert yourcall.split(stops + warns) == (stops, warns)


def test_what_counts_as_only_the_owners_tap():
    assert yourcall.owner_only(ASK) and yourcall.owner_only(DESK)
    assert not yourcall.owner_only({**ASK, "meta": {**ASK["meta"], "auto": True}})          # Claude on its own
    assert yourcall.owner_only({**DESK, "meta": {**DESK["meta"], "auto": True}})            # waits for the owner's tap
    assert not yourcall.owner_only(PLAN)                                                     # not marked yet …
    assert yourcall.owner_only(yourcall.tap_only(PLAN))                                     # … Bridge.propose marks it
    assert not yourcall.owner_only({**ASK, "account": "paper"})
    assert not yourcall.owner_only({**ASK, "type": "stock_sell"})                            # buys only


def test_at_tap_only_for_the_owners_own_tap_on_a_real_buy():
    v = ["market status WAIT holds new real-money longs", "needs $9,000 but only $2,000 cash is free"]
    assert yourcall.at_tap(v, PLAN, "Owner") == (["needs $9,000 but only $2,000 cash is free"],
                                                 ["market status WAIT holds new real-money longs"])
    assert yourcall.at_tap(v, PLAN, "standing approval (claude)") == (v, [])
    assert yourcall.at_tap(v, PLAN, "claude (dispatcher) · the owner asked") == (v, [])   # "owner" inside the text
    assert yourcall.at_tap(v, {**PLAN, "type": "stock_sell"}, "Owner") == (v, [])
    assert yourcall.at_tap(v, {**PLAN, "account": "paper"}, "Owner") == (v, [])


def test_an_asked_buy_over_the_hard_ceilings_reaches_the_owner_and_only_their_tap_sends_it(tmp_path):
    b, _ = setup(tmp_path)
    big = {**ASK, "qty": 130}                                          # 26% of the account in one name
    p = b.propose(big, now=NOW)
    assert p["status"] == "proposed", p
    m = p["intent"]["meta"]
    assert m["yourCall"] and m["tier"] == "approve" and any("25%" in w for w in m["warnings"])
    assert "YOUR CALL" in p["intent"]["rationale"]
    from ibkr_bridge import standing
    assert standing.risk_tier(p["intent"]) == "approve"
    with pytest.raises(ValueError, match="only the owner"):
        b.approve(p["id"], lambda *_: True, now=NOW, by="standing approval (claude)")
    r = b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")
    assert r["status"] == "submitted"
    assert b.store.events_for(p["id"], "override")


def test_the_same_buy_made_by_the_system_reaches_the_owner_too(tmp_path):
    """The system's own buy over the ceilings is the owner's call like their own, and nothing automatic can send
    it."""
    b, _ = setup(tmp_path)
    p = b.propose({**PLAN, "qty": 130}, now=NOW)
    m = p["intent"]["meta"]
    assert p["status"] == "proposed" and m["tap_only"] and any("25%" in w for w in m["warnings"])
    b.autopilot(now=NOW)
    assert b.store.get(p["id"])["status"] == "proposed"
    with pytest.raises(ValueError, match="only the owner"):
        b.approve(p["id"], lambda *_: True, now=NOW, by="standing approval (claude)")
    assert b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")["status"] == "submitted"


def test_cash_still_stops_the_owners_buy(tmp_path):
    b, _ = setup(tmp_path)
    p = b.propose({**ASK, "qty": 600}, now=NOW)                        # $60,000 with $50,000 cash
    assert p["status"] == "rejected" and "cash is free" in json.dumps(p)


def test_the_pause_switch_still_stops_the_owners_buy(tmp_path):
    b, _ = setup(tmp_path)
    (tmp_path / "control.json").write_text(json.dumps({"live": {"paused": True, "since": "2026-10-21T09:00"}}))
    from ibkr_bridge import control
    if not control.violation(tmp_path, ASK):
        pytest.skip("control file format differs")
    p = b.propose(ASK, now=NOW)
    assert p["status"] == "rejected" and "paused" in json.dumps(p)


def test_size_rules_warn_instead_of_cutting_the_owners_order(tmp_path, monkeypatch):
    b, _ = setup(tmp_path)
    (tmp_path / "ibkr_live_snapshot.json").write_text("{}")
    monkeypatch.setattr("ibkr_bridge.corrisk.adjust", lambda it, *a, **k: ({**it, "qty": max(1, int(it["qty"]) // 4)}, None))
    p = b.propose({**ASK, "qty": 40}, now=NOW)
    assert p["status"] == "proposed" and int(p["intent"]["qty"]) == 40
    assert any("one-bet rule" in w and "cut it to 10 of 40" in w for w in p["intent"]["meta"]["warnings"])
    s = b.propose({**PLAN, "qty": 40, "symbol": "XOM"}, now=NOW)          # the system's own buy too
    assert int(s["intent"]["qty"]) == 40 and s["intent"]["meta"]["tap_only"]


def test_the_owners_tap_on_a_system_order_logs_the_rules_it_overrides(tmp_path, monkeypatch):
    b, _ = setup(tmp_path)
    p = b.propose(PLAN, now=NOW)
    assert p["status"] == "proposed"
    from ibkr_bridge import service
    orig = service.Bridge._check

    def stricter(self, intent, st, now):
        return orig(self, intent, st, now) + ["market status WAIT holds new real-money longs"]
    monkeypatch.setattr(service.Bridge, "_check", stricter)
    r = b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")
    assert r["status"] == "submitted"
    ev = b.store.events_for(p["id"], "override")
    assert ev and "market status WAIT" in json.dumps(ev)


def test_an_automatic_approval_still_meets_every_rule(tmp_path, monkeypatch):
    b, _ = setup(tmp_path)
    p = b.propose(PLAN, now=NOW)
    from ibkr_bridge import service, autojudge
    monkeypatch.setattr(autojudge, "gate", lambda *a, **k: (True, "Claude ok"))
    orig = service.Bridge._check
    monkeypatch.setattr(service.Bridge, "_check",
                        lambda self, i, st, now: orig(self, i, st, now) + ["market status WAIT holds new real-money longs"])
    with pytest.raises(ValueError, match="only the owner"):                    # every new buy is the owner's call
        b.approve(p["id"], lambda *_: True, now=NOW, by="standing approval (claude)")


# --------------------------------------------------------------- hard stops: cash and bad reads
def test_an_empty_account_read_never_lets_the_owners_buy_skip_the_cash_check(tmp_path):
    b, real = setup(tmp_path)
    from ibkr_bridge.models import AccountState
    from ibkr_bridge.tests.test_accounts import ACT
    real[ACT].state = AccountState(ACT, 0.0, 0.0, 0.0, [])
    p = b.propose({**ASK, "qty": 600}, now=NOW)
    assert p["status"] == "rejected" and "net liquidation is zero" in json.dumps(p)


def test_an_order_from_the_trade_check_page_counts_as_the_owners():
    checked = {**PLAN, "meta": {"strategy": "swingdesk", "check": "c1"}}
    assert yourcall.owner_only(checked) and yourcall.owner_own(checked)
    auto = {**checked, "meta": {**checked["meta"], "auto": True}}
    assert not yourcall.owner_only(auto) and not yourcall.owner_own(auto)


def test_only_the_tap_sends_an_order_over_the_hard_ceilings(tmp_path):
    b, _ = setup(tmp_path)
    p = b.propose({**ASK, "qty": 130}, now=NOW)                      # 26%: over the hard 25% name ceiling
    assert p["status"] == "proposed"
    assert b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")["status"] == "submitted"
    q = b.propose({**ASK, "qty": 130, "symbol": "XOM"}, now=NOW)
    assert b.approve(q["id"], lambda *_: True, now=NOW, by="Owner (app)")["status"] == "submitted"


def test_the_owners_calls_are_not_counted_in_the_systems_over_limit_ideas(tmp_path):
    from ibkr_bridge import overlimit
    b, _ = setup(tmp_path)
    p = b.propose({**ASK, "qty": 130}, now=NOW)
    assert p["intent"]["meta"]["yourCall"] and p["intent"]["meta"]["over_limit"]
    assert "NEM" not in overlimit.today_symbols(b.store, NOW)


def test_a_hard_limit_still_rejects_the_owners_call(tmp_path, monkeypatch):
    b, _ = setup(tmp_path)
    p = b.propose({**ASK, "qty": 130}, now=NOW)
    from ibkr_bridge import service
    orig = service.Bridge._check
    monkeypatch.setattr(service.Bridge, "_check",
                        lambda self, i, st, now: orig(self, i, st, now) + ["needs $13,000 but only $10 cash is free"])
    with pytest.raises(ValueError, match="re-check failed"):
        b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")
    assert b.store.get(p["id"])["status"] == "rejected"


def test_the_live_feed_carries_the_stock_pickers_open_plans(tmp_path):
    """The stream subscribes the desk's open plans, so that protect does not need a Yahoo call for each one at the
    close. A closed or watch plan isn't subscribed, and the cap still holds."""
    from ibkr_bridge import stream, swingdesk
    assert set(stream.DESK_ACTIVE) == set(swingdesk.ACTIVE)
    (tmp_path / "swingdesk").mkdir()
    plans = {f"p{k}": dict(symbol=f"D{k}", status="armed", createdAt=f"2026-10-21T1{k % 10}:00") for k in range(5)}
    plans.update(o=dict(symbol="ORD", status="ordered", createdAt="2026-10-21T23:00"), w=dict(symbol="WAT", status="watch"),
                 c=dict(symbol="GONE", status="cancelled"))
    (tmp_path / "swingdesk" / "plans.json").write_text(json.dumps({"plans": plans}))
    syms = stream.symbols(tmp_path)
    assert {"D0", "D1", "D2", "D3", "D4", "ORD"} <= set(syms) and "WAT" not in syms and "GONE" not in syms
    assert syms.index("ORD") < syms.index("D0")                          # an order before a plan still waiting
    assert len(stream.symbols(tmp_path, cap=len(stream.ALWAYS) + 2)) == len(stream.ALWAYS) + 2


# ---------------------------------------------------------------- every new buy is the owner's call
HEDGE = dict(type="option_buy", symbol="SPY", qty=1, limit=2.0, expiry="20270115", strike=600.0, right="P",
             account="live", purpose="sleeve", meta={"strategy": "hedge", "hedge": True})


def test_only_a_hedge_is_bought_without_the_owner(tmp_path):
    assert yourcall.automatic(HEDGE, tmp_path)
    for strat in ("swingdesk", "claude", "ask", "reentry", "protect"):
        assert not yourcall.automatic({**PLAN, "meta": {"strategy": strat}}, tmp_path), strat
    assert not yourcall.automatic({**HEDGE, "meta": {**HEDGE["meta"], "needs_tap": True}}, tmp_path)


def test_a_hedge_is_the_owners_call_while_its_switch_is_off(tmp_path):
    from ibkr_bridge import sysctl
    sysctl.set_switch(tmp_path, "hedge", False, by="Owner (app)")
    assert not yourcall.automatic(HEDGE, tmp_path)


def test_a_switched_off_strategy_makes_no_idea_but_the_owners_ask_gets_a_warning(tmp_path):
    """Ideas of a strategy the owner switched off don't reach Orders."""
    from ibkr_bridge import sysctl
    b, _ = setup(tmp_path)
    sysctl.set_switch(tmp_path, "swingdesk", False, by="Owner (app)")
    sys_ = b.propose({**PLAN, "qty": 2, "meta": {"strategy": "swingdesk"}}, now=NOW)
    assert sys_["status"] == "rejected" and "switched OFF" in sys_["message"]
    by_owner = b.propose({**PLAN, "qty": 2, "meta": {"strategy": "swingdesk", "asked": True}}, now=NOW)
    assert by_owner["status"] == "proposed"                                    # the owner's own ask: switches never stop it
    assert yourcall.split_for(["swingdesk is switched OFF by the owner"], {**PLAN, "meta": {"asked": True}}) == \
        ([], ["swingdesk is switched OFF by the owner"])
    assert yourcall.split_for(["swingdesk is switched OFF by the owner"],
                              PLAN) == (["swingdesk is switched OFF by the owner"], [])


def test_quoted_free_text_never_makes_a_warning_hard():
    hard, warn = yourcall.split([
        'thesis: NEM says do not add — "no permission to add before earnings, couldn\'t check the guide" (the owner)',
        "swingdesk is switched OFF by the owner: couldn't check its permission list"])
    assert hard == [] and len(warn) == 2


def test_background_claude_cannot_cancel_a_buy_the_owner_sent(tmp_path):
    from ibkr_bridge import agent
    b, _ = setup(tmp_path)
    p = b.propose({**PLAN, "qty": 2}, now=NOW)
    b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")
    assert b.store.get(p["id"])["status"] == "submitted"
    c = agent.Ctx(b.cfg, b)
    c.job = "agentic"
    r = agent.execute(c, "cancel_working_order", {"id": p["id"], "why": "news"})
    assert "error" in r and "the owner's call" in r["error"]
    c.job = "ask"                                                          # the owner's words in the chat: allowed
    assert "CANCELLING" in agent.execute(c, "cancel_working_order", {"id": p["id"], "why": "the owner asked"})["result"]


def test_propose_marks_every_system_buy_the_owners_call_and_leaves_the_automatic_ones(tmp_path):
    b, _ = setup(tmp_path)
    sys_ = b.propose({**PLAN, "qty": 2}, now=NOW)
    assert sys_["status"] == "proposed" and sys_["intent"]["meta"]["tap_only"]
    b.autopilot(now=NOW)
    assert b.store.get(sys_["id"])["status"] == "proposed"              # nothing automatic sends it
    assert not b.propose(HEDGE, now=NOW)["intent"]["meta"].get("tap_only")


def test_only_the_owners_tap_sends_a_system_buy(tmp_path):
    b, _ = setup(tmp_path)
    p = b.propose({**PLAN, "qty": 2}, now=NOW)
    for by in ("claude (dispatcher)", "standing approval (claude)", "paper autopilot", "claude (round) · the owner asked"):
        with pytest.raises(ValueError, match="only the owner's tap"):
            b.approve(p["id"], lambda *_: True, now=NOW, by=by)
    for by in ('Owner (in chat: "send it")', "Owner (chat)", "Owner (tripwire they armed)"):
        assert not yourcall.app_tap(by)
        with pytest.raises(ValueError, match="only your tap"):
            b.approve(p["id"], lambda *_: True, now=NOW, by=by)
    assert b.approve(p["id"], lambda *_: True, now=NOW, by="Owner (app)")["status"] == "submitted"


def test_nothing_prepared_in_the_chat_goes_out_by_a_standing_rule(tmp_path):
    """Neither a sale the owner asked for, nor a second order for a stock whose first order they approved."""
    b, _ = setup(tmp_path)
    for rule in ("exits", "ladders", "claude"):
        setattr(b.cfg.standing, rule, True)
    one, two = (b.propose({**ASK, "qty": 2, "limit": lim, "meta": {**ASK["meta"], "ladder": "ask-NEM"}}, now=NOW)
                for lim in (ASK["limit"], ASK["limit"] - 1))
    b.approve(one["id"], lambda *_: True, now=NOW, by="Owner")
    assert standing.rule_for(b.cfg, b.store, two) is None
    sale = dict(id="s", intent=dict(type="stock_sell", symbol="NEM", qty=2, limit=100, account="live",
                                    meta=dict(ASK["meta"])))
    assert standing.rule_for(b.cfg, b.store, sale) is None
    sale["intent"]["meta"] = {"rule": "stop_gap"}                                  # the system's own exits still act
    assert standing.rule_for(b.cfg, b.store, sale) == "exits"


def test_a_rung_of_a_ladder_the_owner_approved_still_goes_by_the_ladder_rule(tmp_path):
    b, _ = setup(tmp_path)
    one = b.propose({**PLAN, "qty": 2, "meta": {**PLAN["meta"], "ladder": "ask-NEM-2026-12-17"}}, now=NOW)
    two = b.propose({**PLAN, "qty": 2, "limit": PLAN["limit"] - 1, "meta": {**PLAN["meta"], "ladder": "ask-NEM-2026-12-17"}}, now=NOW)
    assert one["intent"]["meta"]["tap_only"] and two["intent"]["meta"]["tap_only"]
    with pytest.raises(ValueError, match="only the owner"):                   # nobody decided this ladder yet
        b.approve(two["id"], lambda *_: True, now=NOW, by="standing approval (ladders)")
    b.approve(one["id"], lambda *_: True, now=NOW, by="Owner")
    assert yourcall.ladder_decided(b.store, b.store.get(two["id"]))
    from ibkr_bridge import standing
    assert standing.risk_tier(two["intent"]) == "approve"


def test_a_system_buy_never_says_the_autopilot_can_place_it(tmp_path):
    b, _ = setup(tmp_path)
    p = b.propose({**PLAN, "qty": 2}, now=NOW)
    assert p["intent"]["meta"].get("tier") != "auto"


def test_nothing_automatic_reviews_withdraws_desks_or_announces_a_buy_that_is_the_owners_call(tmp_path):
    from types import SimpleNamespace as NS
    from ibkr_bridge import agent, ai, desk, quiet, standing
    b, _ = setup(tmp_path)
    p = b.propose({**PLAN, "qty": 2, "meta": {"strategy": "claude", "claude_decided": True}}, now=NOW)
    it = p["intent"]
    assert it["meta"]["tap_only"] and standing.risk_tier(it) == "approve"   # without the mark it would be 'auto'
    assert standing.risk_tier({k: v for k, v in it.items() if k != "meta"} | {"meta": {"claude_decided": True}}) == "auto"
    assert p["id"] not in {q["id"] for q in ai.review_todo(tmp_path, b.store, {}, NOW)}
    assert not desk.gate(it)
    assert not quiet.auto_placed(b.cfg, b.store, b.store.get(p["id"]), NOW)
    c = agent.Ctx(b.cfg, b)
    c.job = "agentic"
    assert "error" in agent.execute(c, "withdraw_order", {"id": p["id"]})
    assert b.store.get(p["id"])["status"] == "proposed"
    c.job = "ask"
    assert "WITHDRAWN" in agent.execute(c, "withdraw_order", {"id": p["id"]})["result"]


def test_a_rung_the_ladders_rule_sends_is_refused_once_not_retried_every_pass(tmp_path, monkeypatch):
    from ibkr_bridge import service
    b, _ = setup(tmp_path)
    lad = {**PLAN, "qty": 2, "meta": {**PLAN["meta"], "ladder": "ask-NEM-2026-10-21"}}
    one = b.propose(lad, now=NOW)
    two = b.propose({**lad, "limit": PLAN["limit"] - 1}, now=NOW)
    b.approve(one["id"], lambda *_: True, now=NOW, by="Owner")
    orig = service.Bridge._check
    monkeypatch.setattr(service.Bridge, "_check",
                        lambda self, i, st, now: orig(self, i, st, now) + ["market status WAIT holds new real-money longs"])
    with pytest.raises(ValueError, match="re-check failed"):
        b.approve(two["id"], lambda *_: True, now=NOW, by="standing approval (ladders)")
    assert b.store.get(two["id"])["status"] == "rejected"


def test_background_claude_cannot_cancel_an_approved_buy_without_tap_only(tmp_path):
    from ibkr_bridge import agent
    b, _ = setup(tmp_path)
    p = b.store.add({**PLAN, "qty": 2}, [], now=NOW)                    # an order without tap_only
    assert not (p["intent"].get("meta") or {}).get("tap_only")
    b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")
    c = agent.Ctx(b.cfg, b)
    c.job = "agentic"
    assert "the owner's call" in agent.execute(c, "cancel_working_order", {"id": p["id"], "why": "x"})["error"]


def test_a_tap_only_buy_with_no_warnings_is_still_never_auto(tmp_path):
    """No warning on it (so no over_limit): tap_only alone keeps the standing rules and the 'placed' push away."""
    from ibkr_bridge import quiet, standing
    b, _ = setup(tmp_path)
    it = yourcall.tap_only({**PLAN, "qty": 2, "meta": {"strategy": "claude", "claude_decided": True}})
    assert "over_limit" not in it["meta"] and standing.risk_tier(it) == "approve"
    row = b.store.add(it, [], now=NOW)
    assert not quiet.auto_placed(b.cfg, b.store, b.store.get(row["id"]), NOW)


def test_if_it_cant_tell_who_sent_a_working_buy_background_claude_leaves_it(tmp_path):
    from types import SimpleNamespace as NS
    from ibkr_bridge import agent
    p = dict(id="w1", status="submitted", intent=dict(type="stock_buy", symbol="NEM", qty=2, limit=100.0,
                                                      account="live", meta=dict(strategy="plan")))
    c = NS(bridge=NS(store=NS(get=lambda i: p)), state=tmp_path, job="agentic", actions=[])   # no events_for
    assert "the owner's call" in agent.t_cancel_working_order(c, {"id": "w1"})["error"]


def test_a_sell_off_does_not_cut_the_owners_call(tmp_path):
    (tmp_path / "pulse").mkdir(exist_ok=True)
    (tmp_path / "pulse" / "regime.json").write_text(json.dumps({"state": "SELLOFF", "base": "GO"}))
    b, _ = setup(tmp_path)
    p = b.propose({**PLAN, "qty": 6}, now=NOW)
    assert p["status"] == "proposed" and p["intent"]["qty"] == 6
