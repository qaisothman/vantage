"""Kill switch: pause blocks new trades (not exits); close_all cancels entries and closes positions."""
from datetime import datetime
from zoneinfo import ZoneInfo

from ibkr_bridge import control
from ibkr_bridge.broker import FakeBroker
from ibkr_bridge.config import Config, LiveConfig
from ibkr_bridge.models import AccountState, Position
from ibkr_bridge.service import Bridge
from ibkr_bridge.store import Store

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 10, 14, 11, 0, tzinfo=ET)
BUY = dict(type="stock_buy", symbol="MSFT", qty=10, limit=100.0, stop=90.0, rationale="t")


class R:
    def __init__(self):
        self.alerts, self.done = [], []

    def alert(self, *a, **kw):
        self.alerts.append(a)


def bridge(tmp_path, positions=(), live_positions=None):
    cfg = Config(state_dir=str(tmp_path))
    paper = FakeBroker(AccountState("DU1", 100_000, 100_000, 100_000, list(positions)))
    real = None
    if live_positions is not None:
        cfg.live = LiveConfig(enabled=True, account="U1", sleeve_enabled=True)
        real = FakeBroker(AccountState("U1", 50_000, 20_000, 20_000, list(live_positions)), live=True)
        real.cfg = cfg
    return Bridge(cfg, Store(tmp_path / "t.db"), lambda ro: paper, (lambda ro: real) if real else None), paper, real


def test_pause_blocks_opening_not_closing(tmp_path):
    b, paper, _ = bridge(tmp_path, [Position("AAPL", "STK", 10, 100, 110)])
    control.set_pause(b.cfg.state_path, "paper", True, NOW)
    assert b.propose(BUY, now=NOW)["status"] == "rejected"
    sell = b.propose(dict(type="stock_sell", symbol="AAPL", qty=10, limit=109.0, rationale="x"), now=NOW)
    assert sell["status"] == "proposed"
    control.set_pause(b.cfg.state_path, "paper", False, NOW)
    assert b.propose(BUY, now=NOW)["status"] == "proposed"


def test_close_all_paper(tmp_path):
    pos = [Position("AAPL", "STK", 10, 100, 110),
           Position("SPY", "OPT", -1, 3.0, 2.0, expiry="20261120", strike=600, right="P"),
           Position("SPY", "OPT", 1, 1.0, 0.5, expiry="20261120", strike=590, right="P")]
    b, paper, _ = bridge(tmp_path, pos)
    entry = b.propose(BUY, now=NOW)
    b.approve(entry["id"], lambda *_: True, now=NOW, by="Owner")             # a working entry order
    waiting = b.propose({**BUY, "symbol": "GOOGL", "limit": 50.0, "stop": 45.0}, now=NOW)
    status, msg = control.process(b, R(), {"id": "r1", "kind": "close_all", "symbol": "paper"}, NOW)
    assert status == "done", msg
    assert paper.orders[entry["id"]][0]["status"] == "Cancelled"
    assert b.store.get(waiting["id"])["status"] == "rejected"
    closes = [p for p in b.store.list(statuses=("submitted",)) if (p["intent"].get("meta") or {}).get("rule") == "kill"]
    assert len(closes) == 3
    assert closes and all(p["intent"]["type"] in ("stock_sell", "option_close") for p in closes)
    assert control.paused(b.cfg.state_path, False)


def test_close_all_live_keeps_long_term_funds(tmp_path):
    live = [Position("VTI", "STK", 100, 100, 110), Position("NEE", "STK", 10, 100, 102)]
    b, _, real = bridge(tmp_path, [], live_positions=live)
    status, msg = control.process(b, R(), {"id": "r2", "kind": "close_all", "symbol": "live"}, NOW)
    syms = [p["intent"]["symbol"] for p in b.store.list(statuses=("submitted",))]
    assert syms == ["NEE"] and "long-term fund — kept" in msg


def test_resume_scope(tmp_path):
    b, _, _ = bridge(tmp_path)
    control.process(b, R(), {"id": "a", "kind": "pause", "symbol": "all"}, NOW)
    assert control.paused(b.cfg.state_path, True) and control.paused(b.cfg.state_path, False)
    control.process(b, R(), {"id": "b", "kind": "resume", "symbol": "paper"}, NOW)
    assert control.paused(b.cfg.state_path, True) and not control.paused(b.cfg.state_path, False)


def test_close_all_never_builds_a_sell_0_for_a_fraction():
    """A holding of less than one share makes no 'sell 0' order (the broker refuses it): the fraction is named
    instead."""
    out, notes = control.close_intents([Position("HON", "STK", 0.5, 100, 110), Position("NEE", "STK", 10, 100, 102)],
                                       True, "r9", set())
    assert [o["symbol"] for o in out] == ["NEE"] and any("HON" in n and "IBKR app" in n for n in notes)
