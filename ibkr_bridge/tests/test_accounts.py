"""Separate real accounts by purpose: routing, per-account checks/orders, fallback while unfunded."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from ibkr_bridge import accounts
from ibkr_bridge.broker import FakeBroker, LiveAccountRefused
from ibkr_bridge.config import Config, LiveConfig, load_config
from ibkr_bridge.models import AccountState, Position
from ibkr_bridge.service import Bridge
from ibkr_bridge.store import Store

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 10, 21, 10, 0, tzinfo=ET)
ACT, INC, LT = "U1000001", "U2000002", "U3000003"
CSP = dict(type="csp_open", symbol="KO", qty=1, expiry="20261120", strike=50.0, limit=1.0, rationale="income",
           account="live", purpose="sleeve", meta={"strategy": "csp"})
PLAN = dict(type="stock_buy", symbol="NEM", qty=5, limit=100.0, stop=95.0, rationale="plan",
            account="live", purpose="sleeve", meta={"strategy": "swingdesk"})


def setup(tmp_path, income_cash=40_000.0, lt_cash=20_000.0, act_positions=()):
    cfg = Config(state_dir=str(tmp_path))
    cfg.live = LiveConfig(enabled=True, account=ACT, sleeve_enabled=True, roles={"income": INC, "longterm": LT},
                          capped_only=False)
    cfg.live.strategies = [*cfg.live.strategies, "csp"]                     # what the test trades are filed under
    paper = FakeBroker(AccountState("DU1", 1e6, 1e6, 1e6, []))
    real = {ACT: FakeBroker(AccountState(ACT, 50_000, 50_000, 50_000, list(act_positions)), live=True),
            INC: FakeBroker(AccountState(INC, income_cash, income_cash, income_cash, []), live=True),
            LT: FakeBroker(AccountState(LT, lt_cash, lt_cash, lt_cash, []), live=True)}
    for r in real.values():
        r.cfg = cfg
    factory = lambda ro, account=None: real[account or ACT]
    return Bridge(cfg, Store(tmp_path / "t.db"), lambda ro: paper, factory), real


def test_roles_and_route():
    live = LiveConfig(enabled=True, account=ACT, roles={"income": INC, "longterm": LT})
    assert accounts.known(live) == {ACT: "active", INC: "income", LT: "longterm"}
    funded = lambda a: 10_000.0
    assert accounts.route(live, CSP, funded) == (INC, "")
    assert accounts.route(live, PLAN, funded) == (ACT, "")
    acct, note = accounts.route(live, CSP, lambda a: 0.0)              # income not funded yet
    assert acct == ACT and "Income account" in note and "Active" in note
    with pytest.raises(ValueError):
        accounts.route(live, {**PLAN, "ibkr_account": "U9999999"}, funded)
    close = dict(type="stock_sell", symbol="NEM", qty=5, limit=99.0, account="live", purpose="sleeve")
    assert accounts.route(live, close, funded, holder=lambda i: LT) == (LT, "")


def test_roles_only_from_ibkr_json(tmp_path, monkeypatch):
    p = tmp_path / "ibkr.json"
    p.write_text(json.dumps({"state_dir": str(tmp_path), "accounts": {"income": INC, "longterm": LT},
                             "live": {"enabled": True, "account": ACT, "port": 4003}}))
    (tmp_path / "overrides.json").write_text(json.dumps({"accounts": {"income": "U6666666"}}))
    cfg = load_config(str(p))
    assert cfg.live.roles == {"income": INC, "longterm": LT}
    p.write_text(json.dumps({"state_dir": str(tmp_path), "accounts": {"income": "DU123"}}))
    with pytest.raises(SystemExit):
        load_config(str(p))


def test_income_trade_goes_to_income_account(tmp_path):
    b, real = setup(tmp_path)
    p = b.propose(CSP, now=NOW)
    assert p["status"] == "proposed" and p["intent"]["ibkr_account"] == INC
    b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")
    assert p["id"] in real[INC].orders and p["id"] not in real[ACT].orders
    q = b.propose(PLAN, now=NOW)
    assert q["intent"]["ibkr_account"] == ACT
    b.approve(q["id"], lambda *_: True, now=NOW, by="Owner")
    assert q["id"] in real[ACT].orders


def test_unfunded_income_falls_back_to_active_with_a_note(tmp_path):
    b, real = setup(tmp_path, income_cash=0.0)
    p = b.propose(CSP, now=NOW)
    assert p["intent"]["ibkr_account"] == ACT and "not" not in p["message"]
    assert "Active account" in p["intent"]["meta"]["route_note"]


def test_close_goes_to_the_account_holding_it(tmp_path):
    b, real = setup(tmp_path)
    real[LT].state.positions = [Position("VTI", "STK", 10, 90, 100)]
    sell = dict(type="stock_sell", symbol="VTI", qty=10, limit=99.0, rationale="x", account="live",
                purpose="sleeve")
    p = b.propose(sell, now=NOW)
    assert p["intent"]["ibkr_account"] == LT


def test_broker_refuses_an_order_for_another_account(tmp_path):
    b, real = setup(tmp_path)
    with pytest.raises(LiveAccountRefused):
        real[ACT].place({**PLAN, "ibkr_account": INC}, "x1")


def test_cash_check_uses_the_routed_account(tmp_path):
    b, real = setup(tmp_path, income_cash=1_000.0)       # funded (>= $500) but can't secure a $5,000 put
    p = b.propose(CSP, now=NOW)
    assert p["intent"]["ibkr_account"] == INC and p["status"] == "rejected"


def test_puts_on_leveraged_funds_stay_out_of_the_income_account():
    live = LiveConfig(enabled=True, account=ACT, roles={"income": INC, "longterm": LT})
    acct, note = accounts.route(live, {**CSP, "symbol": "TQQQ"}, lambda a: 5_000.0)
    assert acct == ACT and "leveraged" in note


def test_income_on_the_main_account():
    from types import SimpleNamespace as NS
    from ibkr_bridge.accounts import route, known
    lc = NS(account="A1", roles={"income": "A1", "longterm": "L1"}, min_funded=500)
    csp = dict(type="csp_open", symbol="KO", qty=1, strike=40, expiry="2026-12-18", limit=1)
    assert route(lc, csp, lambda a: 20000.0) == ("A1", "") and known(lc) == {"A1": "active", "L1": "longterm"}
