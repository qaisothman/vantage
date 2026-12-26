"""risk.check_live: the rules for real money. A soft one holds an order back until the owner's own tap."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from ibkr_bridge import overlimit, risk
from ibkr_bridge.config import LiveConfig
from ibkr_bridge.models import AccountState, Position

DAY = date(2026, 11, 17)
EXPIRY = "20261218"


def cfg(**kw):
    return LiveConfig(**{**dict(enabled=True, sleeve_enabled=True, account="U1"), **kw})


def account(names=(), net_liq=100_000):
    return AccountState("U1", net_liq, net_liq, net_liq, [Position(s, "STK", 1, 100.0, 100.0) for s in names])


def buy(sym="CAT", qty=20, limit=100.0, **meta):
    return dict(type="stock_buy", symbol=sym, qty=qty, limit=limit, stop=round(limit * 0.96, 2), account="live",
                purpose="sleeve", meta={"strategy": "swingdesk", **meta})


def check(it, names=(), live=None, strategy="swingdesk", new=0, **kw):
    return risk.check_live(it, account(names), live or cfg(), strategy, new, DAY, **kw)


def has(found, text):
    return [x for x in found if text in x]


def test_a_buy_inside_every_rule_passes():
    assert check(buy()) == []


@pytest.mark.parametrize("live", [cfg(enabled=False), cfg(sleeve_enabled=False)])
def test_live_trading_is_off_until_both_switches_are_on(live):
    assert has(check(buy(), live=live), "live trading is off")


def test_only_the_configured_account_and_the_listed_strategies():
    other = AccountState("U2", 100_000, 100_000, 100_000, [])
    assert has(risk.check_live(buy(), other, cfg(), "swingdesk", 0, DAY), "not one of your configured real accounts")
    assert has(check(buy(), strategy="unknown"), "isn't on the live strategy list")


def test_the_loss_at_the_stop_and_the_share_of_one_name_are_capped():
    assert has(check(dict(buy(qty=140), stop=90.0)), "risk to stop")              # $1,400 of $100,000
    assert has(check(buy(qty=160)), "of net liq")                                 # 16% in one name


def test_a_small_buy_is_a_soft_limit_judged_on_the_whole_position():
    small = "minimum buy"
    hit = has(check(buy(qty=4)), small)
    assert hit and overlimit.is_soft(hit[0])
    assert not has(check(buy(qty=5)), small)
    assert not has(check(buy(qty=4), ["CAT"]), small)                             # one share held already
    assert not has(check(buy(qty=3), pending=[buy(qty=3, limit=99.0)]), small)    # the other bid counts
    assert not has(check(buy(qty=3, ladder="ask-CAT-2026-11-17", ladderUsd=600.0)), small)
    assert has(check(buy(qty=3, ladderUsd=600.0)), small)                         # without its ladder it stands alone
    assert not has(check(buy(qty=3, hedge=True)), small)


def test_no_new_name_past_the_most_holdings_but_adding_is_fine():
    ten, full = [f"S{i}" for i in range(10)], "max 10 names"
    held = ten + ["VTI", "BND"]                                                   # the long-term funds don't count
    hit = has(check(buy("NEM"), held), full)
    assert hit and overlimit.is_soft(hit[0])
    assert not has(check(buy("S3"), held), full)
    assert not has(check(buy("NEM"), ten[:9]), full)
    assert has(check(buy("NEM"), ten[:9], pending=[buy("LIN")]), full)            # a waiting buy takes a place


def test_the_weekly_limit_counts_only_new_positions_of_the_system():
    week = "new system positions this week"
    assert has(check(buy(), new=3), week)
    assert not has(check(buy(), new=2), week)
    assert not has(check(buy(asked=True), new=9), week)                           # the owner's own order
    assert not has(check(buy(), ["CAT"], new=9), week) and not has(check(buy(), new=9, week_syms={"CAT"}), week)


PUT = dict(type="csp_open", symbol="KO", qty=1, strike=60, limit=0.6, expiry=EXPIRY, account="live", purpose="sleeve")


def test_a_sold_put_without_a_cap_is_refused():
    assert has(check(PUT, strategy="csp", live=cfg(strategies=["csp"])), "survive-first")


def test_sold_puts_tie_up_at_most_their_share_of_the_account():
    live = cfg(strategies=["csp"], capped_only=False)
    st = account()
    st.positions = [Position("PEP", "OPT", -1, 2.0, 1.5, EXPIRY, 140.0, "P")]     # $14,000 of $25,000
    assert not has(risk.check_live(PUT, st, live, "csp", 0, DAY), "tie up")
    assert has(risk.check_live(dict(PUT, qty=2), st, live, "csp", 0, DAY), "tie up")


def test_a_hedge_has_its_own_budget():
    put = dict(type="option_buy", symbol="SPY", qty=2, limit=9.0, expiry="20270115", strike=600, right="P", account="live",
               purpose="sleeve", meta={"strategy": "hedge", "hedge": True})
    assert check(put, strategy="hedge") == []                                     # $1,800, under 2%
    assert has(check(dict(put, qty=3), strategy="hedge"), "premium")
    assert has(check(dict(put, meta={"strategy": "claude"}), strategy="claude"), "premium")   # 1% for a bet


@pytest.fixture
def bridge(tmp_path):
    from ibkr_bridge.tests.test_brake import setup
    return setup(tmp_path)


@pytest.mark.parametrize("meta", [{"strategy": "ask", "asked": True}, {"strategy": "swingdesk"}])
def test_over_a_soft_limit_the_system_cannot_send_it_and_the_owners_tap_can(bridge, monkeypatch, meta):
    b, _, real = bridge
    now = datetime(2026, 11, 17, 11, 0, tzinfo=ZoneInfo("America/New_York"))
    p = b.propose(dict(buy(qty=4), tif="DAY", meta=meta), now=now)
    assert p["status"] == "proposed", p.get("message")
    m = p["intent"]["meta"]
    assert any("minimum buy" in x for x in (m.get("over_limit") or []) + (m.get("warnings") or []))
    b.autopilot(now=now)
    assert b.store.get(p["id"])["status"] == "proposed" and real.orders == {}
    r = b.approve(p["id"], lambda *_: True, now=now, by="Owner (app)")
    assert r["status"] == "submitted", r.get("message")


def test_every_deciding_prompt_carries_the_ruin_rule():
    from ibkr_bridge import agent, agentic, ai, autojudge, crashmind, desk, rounds
    from ibkr_bridge.principles import RUIN_RULE
    for text in (ai.REVIEW_SYSTEM, agent.SYSTEM, agentic.DISPATCH, autojudge.SYSTEM, crashmind.SYSTEM, desk.DESK,
                 rounds.ROUND):
        assert RUIN_RULE in text
