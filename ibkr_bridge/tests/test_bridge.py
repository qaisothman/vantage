"""Run: python -m pytest ibkr_bridge/tests -q   (from the repository's folder)"""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from ibkr_bridge import risk
from ibkr_bridge.broker import FakeBroker, LiveAccountRefused
from ibkr_bridge.config import Config, RiskLimits
from ibkr_bridge.models import AccountState, Position, put_obligations
from ibkr_bridge.service import Bridge
from ibkr_bridge.store import Store, session_expiry

ET = ZoneInfo("America/New_York")
MON_2PM = datetime(2026, 10, 12, 14, 0, tzinfo=ET)        # Monday, market open
TODAY = MON_2PM.date()
EXP = "20261113"                                          # 32 DTE
L = RiskLimits()


def acct(account_id="DU1234567", cash=30_000.0, positions=None):
    return AccountState(account_id=account_id, net_liq=30_000.0, cash=cash, available_funds=cash,
                        positions=positions if positions is not None else
                        [Position("AAPL", "STK", 10, 300, 310)])


def chk(intent, state=None, orders_today=0):
    return risk.check(intent, state or acct(), L, orders_today, TODAY)


# ------------------------------------------------------------------ risk
def test_stock_buy_within_limits_passes():
    assert chk(dict(type="stock_buy", symbol="MSFT", qty=5, limit=100, stop=90)) == []


def test_stock_buy_requires_stop():
    assert "missing fields" in chk(dict(type="stock_buy", symbol="MSFT", qty=5, limit=100))[0]


def test_stock_buy_risk_cap():
    v = chk(dict(type="stock_buy", symbol="MSFT", qty=10, limit=100, stop=60))   # $400 > 1% of 30k
    assert any("risk to stop" in x for x in v)


def test_stock_buy_position_cap_counts_existing_holding():
    # AAPL already $3,100; adding $3,000 -> $6,100 > 20% ($6,000)
    v = chk(dict(type="stock_buy", symbol="AAPL", qty=10, limit=300, stop=298))
    assert any("of net liq" in x for x in v)


def test_stop_must_be_below_limit():
    assert any("must be below" in x for x in chk(dict(type="stock_buy", symbol="MSFT", qty=1, limit=100, stop=110)))


def test_no_shorting():
    assert any("shorting" in x for x in chk(dict(type="stock_sell", symbol="AAPL", qty=11, limit=310)))
    assert chk(dict(type="stock_sell", symbol="AAPL", qty=10, limit=310)) == []


def test_csp_cash_secured_ok_and_refused():
    assert chk(dict(type="csp_open", symbol="XYZ", qty=1, limit=1.2, expiry=EXP, strike=50)) == []
    v = chk(dict(type="csp_open", symbol="SPY", qty=1, limit=8, expiry=EXP, strike=600))
    assert any("not cash-secured" in x for x in v)


def test_csp_dte_window():
    assert any("outside" in x for x in chk(dict(type="csp_open", symbol="XYZ", qty=1, limit=1,
                                                expiry="20270115", strike=50)))
    assert any("past" in x for x in chk(dict(type="csp_open", symbol="XYZ", qty=1, limit=1,
                                             expiry="20261009", strike=50)))


def test_put_spread_rules():
    ok = dict(type="put_spread_open", symbol="SPY", qty=1, limit=2.5, expiry=EXP, short_strike=600, long_strike=595)
    assert chk(ok) == []
    assert any("BELOW" in x for x in chk({**ok, "long_strike": 605}))
    assert any("impossible" in x for x in chk({**ok, "limit": 5.0}))
    assert any("max loss" in x for x in chk({**ok, "qty": 3}))       # $750 > 1% ($300)


def test_live_account_always_violates():
    v = chk(dict(type="stock_sell", symbol="AAPL", qty=1, limit=310), acct("U7654321"))
    assert any("LIVE" in x for x in v)


def test_daily_order_brake():
    v = chk(dict(type="stock_sell", symbol="AAPL", qty=1, limit=310), orders_today=10)
    assert any("daily order limit" in x for x in v)


def test_option_close_cannot_flip_position():
    st = acct(positions=[Position("XYZ", "OPT", -1, 1.0, 0.5, EXP, 50.0, "P")])
    assert chk(dict(type="option_close", symbol="XYZ", qty=1, limit=0.5, expiry=EXP, strike=50, right="P"), st) == []
    assert any("would open" in x for x in chk(dict(type="option_close", symbol="XYZ", qty=2, limit=0.5,
                                                   expiry=EXP, strike=50, right="P"), st))


def test_put_obligations_pairs_spreads():
    st = acct(positions=[Position("SPY", "OPT", -1, 2, 2, EXP, 600.0, "P"),
                         Position("SPY", "OPT", 1, 1, 1, EXP, 590.0, "P"),
                         Position("XYZ", "OPT", -2, 1, 1, EXP, 50.0, "P")])
    csp, spread = put_obligations(st)
    assert spread == 1000 and csp == 10_000


def test_existing_obligations_reduce_free_cash():
    st = acct(cash=12_000, positions=[Position("XYZ", "OPT", -2, 1, 1, EXP, 50.0, "P")])   # $10k promised
    v = chk(dict(type="csp_open", symbol="ABC", qty=1, limit=1, expiry=EXP, strike=40), st)
    assert any("not cash-secured" in x for x in v)


# ------------------------------------------------------------------ flow
@pytest.fixture
def setup(tmp_path):
    cfg = Config(state_dir=str(tmp_path))
    fake = FakeBroker(acct())
    return Bridge(cfg, Store(tmp_path / "t.db"), lambda ro: fake), fake


BUY = dict(type="stock_buy", symbol="msft", qty=5, limit=100, stop=90, rationale="test")


def test_propose_approve_fill(setup):
    bridge, fake = setup
    p = bridge.propose(BUY, now=MON_2PM)
    assert p["status"] == "proposed" and p["intent"]["symbol"] == "MSFT"
    p = bridge.approve(p["id"], lambda lines, st: True, now=MON_2PM, by="Owner")
    assert p["status"] == "submitted" and len(p["order_refs"]) == 2       # entry + protective stop
    fake.fill(p["id"])
    assert bridge.refresh(now=MON_2PM)[0]["status"] == "filled"


def test_declined_confirmation_sends_nothing(setup):
    bridge, fake = setup
    p = bridge.propose(BUY, now=MON_2PM)
    assert bridge.approve(p["id"], lambda lines, st: False, now=MON_2PM, by="Owner")["status"] == "proposed"
    assert fake.orders == {}


def test_rejected_proposal_cannot_be_approved(setup):
    bridge, _ = setup
    p = bridge.propose({**BUY, "qty": 100}, now=MON_2PM)
    assert p["status"] == "rejected"
    with pytest.raises(ValueError):
        bridge.approve(p["id"], lambda *_: True, now=MON_2PM, by="Owner")


def test_proposal_expires_at_session_close(setup):
    bridge, fake = setup
    p = bridge.propose(BUY, now=MON_2PM)
    with pytest.raises(ValueError, match="expired"):
        bridge.approve(p["id"], lambda *_: True, now=MON_2PM.replace(hour=16, minute=1), by="Owner")
    assert fake.orders == {}


def test_after_close_proposal_rolls_to_next_session_skipping_weekend():
    fri_5pm = datetime(2026, 10, 16, 17, 0, tzinfo=ET)
    assert session_expiry(fri_5pm).astimezone(ET) == datetime(2026, 10, 19, 16, 0, tzinfo=ET)


def test_recheck_at_approval_uses_fresh_account(setup):
    bridge, fake = setup
    p = bridge.propose(BUY, now=MON_2PM)
    fake.state.cash = 100.0                       # money moved since the idea was proposed
    with pytest.raises(ValueError, match="re-check"):
        bridge.approve(p["id"], lambda *_: True, now=MON_2PM, by="Owner")
    assert fake.orders == {} and bridge.store.get(p["id"])["status"] == "rejected"


def test_live_account_cannot_place_even_if_risk_bypassed():
    with pytest.raises(LiveAccountRefused):
        FakeBroker(acct("U7654321")).place(BUY, "x")


def test_sync_writes_snapshot(setup):
    bridge, _ = setup
    s = bridge.sync(now=MON_2PM)
    assert s["account"]["is_paper"] and s["obligations"]["free_cash"] == 30_000


def test_unfilled_orders_reserve_cash(setup):
    """Two puts approved back-to-back must not both spend the same cash."""
    bridge, fake = setup
    put = dict(type="csp_open", symbol="KO", qty=1, limit=0.8, expiry=EXP, strike=60)   # $6,000 each
    ids = [bridge.propose({**put, "symbol": s}, now=MON_2PM)["id"] for s in ("KO", "PEP", "MO", "T", "VZ")]
    fake.state.cash = 20_000.0          # only room for three $6k puts
    sent = 0
    for pid in ids:
        try:
            bridge.approve(pid, lambda *_: True, now=MON_2PM, by="Owner"); sent += 1
        except ValueError:
            pass
    assert sent == 3


def test_sizing_cap_makes_a_1m_paper_account_trade_like_30k():
    big = AccountState("DU9", 1_000_000.0, 1_000_000.0, 1_000_000.0, [])
    capped = RiskLimits(sizing_capital=30_000)
    put = dict(type="csp_open", symbol="KO", qty=1, limit=1, expiry=EXP, strike=70)   # $7,000 > 20% of 30k
    assert risk.check(put, big, RiskLimits(), 0, TODAY) == []                        # fine at $1M
    assert any("net liq" in x for x in risk.check(put, big, capped, 0, TODAY))       # refused at $30k
    five = [dict(type="csp_open", symbol=s, qty=1, limit=1, expiry=EXP, strike=55) for s in "ABCDE"]
    v = risk.check({**five[0], "symbol": "F"}, big, capped, 0, TODAY, pending=five)  # 5 x $5.5k = $27.5k out
    assert any("not cash-secured" in x for x in v)                                    # cash capped at $30k too


def test_overrides_file_applies_but_cannot_change_port(tmp_path, monkeypatch):
    from ibkr_bridge.config import load_config
    (tmp_path / "ibkr.json").write_text(json.dumps({"state_dir": str(tmp_path)}))
    (tmp_path / "overrides.json").write_text(json.dumps({"risk": {"sizing_capital": 30000}, "port": 4001}))
    cfg = load_config(str(tmp_path / "ibkr.json"))
    assert cfg.risk.sizing_capital == 30000 and cfg.port == 4002


def test_second_buy_of_same_name_refused_while_first_is_working():
    working = [dict(type="stock_buy", symbol="MSFT", qty=5, limit=100, stop=90)]
    v = risk.check(dict(type="stock_buy", symbol="MSFT", qty=5, limit=100, stop=90), acct(), L, 0, TODAY,
                   pending=working)
    assert any("already working" in x for x in v)


def test_vanished_order_resolves_after_session_close(setup):
    """IBKR dropped the order (never filled): once its session is over, release its cash."""
    bridge, fake = setup
    p = bridge.approve(bridge.propose(BUY, now=MON_2PM)["id"], lambda *_: True, now=MON_2PM, by="Owner")
    fake.orders.pop(p["id"])                                  # gone at IBKR, no position
    assert bridge.refresh(now=MON_2PM) == []                  # still today's session: leave it
    after = datetime(2026, 10, 12, 16, 30, tzinfo=ET)
    assert bridge.refresh(now=after)[0]["status"] == "cancelled"
    assert bridge.store.get(p["id"])["status"] == "cancelled"


def test_vanished_order_with_position_is_not_cancelled(setup):
    bridge, fake = setup
    p = bridge.approve(bridge.propose(BUY, now=MON_2PM)["id"], lambda *_: True, now=MON_2PM, by="Owner")
    fake.orders.pop(p["id"])
    fake.state.positions.append(Position("MSFT", "STK", 5, 100, 101))
    assert bridge.refresh(now=datetime(2026, 10, 12, 16, 30, tzinfo=ET)) == []
    assert bridge.store.get(p["id"])["status"] == "submitted"


def test_orphaned_stop_is_cancelled_when_entry_never_filled(setup):
    """Bracket entry cancelled at IBKR but its GTC stop still working: refresh must cancel the stop."""
    bridge, fake = setup
    p = bridge.approve(bridge.propose(BUY, now=MON_2PM)["id"], lambda *_: True, now=MON_2PM, by="Owner")
    fake.orders[p["id"]][0]["status"] = "Cancelled"            # DAY entry expired unfilled
    out = bridge.refresh(now=datetime(2026, 10, 12, 16, 30, tzinfo=ET))
    assert bridge.store.get(p["id"])["status"] == "cancelled"
    assert any("orphaned" in c["status"] for c in out)
    assert fake.open_orders() == []                            # the stop is gone
