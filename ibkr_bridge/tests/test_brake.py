"""The loss brake: a large fall of the real account stops new trades until the owner resumes."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

from ibkr_bridge import brake, risk
from ibkr_bridge.broker import FakeBroker, describe
from ibkr_bridge.config import Config, LiveConfig
from ibkr_bridge.models import AccountState, Position
from ibkr_bridge.service import Bridge
from ibkr_bridge.store import Store

NOW = datetime(2026, 10, 14, 10, 0, tzinfo=ZoneInfo("America/New_York"))
LIVE = LiveConfig(enabled=True, account="U7654321", sleeve_enabled=True)
BUY = dict(type="stock_buy", symbol="CAT", qty=10, limit=100.0, stop=95.0, rationale="a close above the 20-day high",
           account="live", purpose="sleeve", meta={"strategy": "swingdesk"})


def setup(tmp_path, positions=None):
    cfg = Config(state_dir=str(tmp_path))
    cfg.live = LiveConfig(enabled=True, account="U7654321", sleeve_enabled=True)
    paper = FakeBroker(AccountState("DU1", 100_000, 100_000, 100_000, []))
    real = FakeBroker(AccountState("U7654321", 50_000, 50_000, 50_000, positions or []), live=True)
    real.cfg = cfg
    return Bridge(cfg, Store(tmp_path / "t.db"), lambda ro: paper, lambda ro: real), paper, real


def test_a_fall_under_the_line_puts_the_brake_on_and_only_the_owner_resumes(tmp_path):
    brake.update(tmp_path, 50_000, 0.20, NOW)
    brake.update(tmp_path, 40_100, 0.20, NOW)
    assert not brake.on(tmp_path)                                       # -19.8%
    brake.update(tmp_path, 40_000, 0.20, NOW)
    assert brake.on(tmp_path) is True
    brake.update(tmp_path, 49_000, 0.20, NOW)
    assert brake.on(tmp_path) is True                                   # a recovery alone doesn't resume it
    brake.resume(tmp_path, 40_000, NOW)
    assert not brake.on(tmp_path) and brake.load(tmp_path)["peak"] == 40_000


def test_a_damaged_file_counts_as_on(tmp_path):
    (tmp_path / brake.FILE).write_text("{")
    assert brake.on(tmp_path)


def test_the_brake_holds_a_buy_back_and_never_a_sale(tmp_path):
    st = AccountState("U7654321", 50_000, 50_000, 50_000, [Position("CAT", "STK", 10, 100, 100)])
    check = lambda it: risk.check_live(it, st, LIVE, "swingdesk", 0, date(2026, 10, 14), brake_on=True)
    assert any("live trading is paused" in x for x in check(BUY))
    assert check(dict(type="stock_sell", symbol="CAT", qty=10, limit=99.0, account="live", purpose="sleeve")) == []


def test_with_the_brake_on_only_the_owners_tap_can_send_a_buy(tmp_path):
    b, _, real = setup(tmp_path)
    brake.update(tmp_path, 100_000, 0.20, NOW)
    brake.update(tmp_path, 50_000, 0.20, NOW)
    p = b.propose(BUY, now=NOW)
    assert p["intent"]["meta"]["tap_only"] and "paused" in p["intent"]["rationale"]
    b.autopilot(now=NOW)
    assert real.orders == {}


def test_real_money_waits_for_the_tap_while_paper_is_automatic(tmp_path):
    b, paper, real = setup(tmp_path)
    b.propose({k: v for k, v in BUY.items() if k not in ("account", "purpose")}, now=NOW)
    p = b.propose(BUY, now=NOW)
    assert p["status"] == "proposed", p["message"]
    b.autopilot(now=NOW)
    assert len(paper.orders) == 1 and real.orders == {}
    assert describe(p["intent"])[0].startswith("LIVE ACCOUNT — REAL MONEY · Active U76…321 account")
    b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")
    assert p["id"] in real.orders


def test_a_stop_for_shares_already_held(tmp_path):
    b, _, real = setup(tmp_path, positions=[Position("V", "STK", 10, 100.0, 95.0)])
    it = dict(type="stock_stop", symbol="V", qty=10, stop=90.0, limit=89.0, account="live", purpose="sleeve",
              ibkr_account="U7654321", rationale="protect", meta={"own_position": True})
    p = b.propose(it, now=NOW)
    assert p["status"] == "proposed", p["message"]
    assert describe(p["intent"])[1].startswith("PROTECTIVE SELL 10 V STP 90.00 LMT 89.00 GTC")
    b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")
    assert p["id"] in real.orders
    too_many = b.propose({**it, "qty": 11}, now=NOW)
    assert too_many["status"] == "rejected" and "never sell short" in too_many["message"]
    assert b.propose({**it, "limit": 91.0}, now=NOW)["status"] == "rejected"


def test_a_strategy_that_is_switched_off_is_refused(tmp_path):
    from ibkr_bridge import sysctl
    b, _, _ = setup(tmp_path)
    sysctl.set_switch(tmp_path, "swingdesk", False, by="Owner (test)", why="a test")
    p = b.propose(BUY, now=NOW)
    assert p["status"] == "rejected" and "switched OFF" in p["message"]
