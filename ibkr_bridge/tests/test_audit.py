"""Audit trail outbox, one exit at a time per position."""
from types import SimpleNamespace as NS

from ibkr_bridge import audit
from ibkr_bridge.broker import FakeBroker
from ibkr_bridge.config import Config, LiveConfig
from ibkr_bridge.models import AccountState, Position
from ibkr_bridge.service import Bridge
from ibkr_bridge.store import Store


def test_audit_ships_real_money_events_once(tmp_path):
    st = Store(tmp_path / "t.db")
    real = st.add({"type": "stock_buy", "symbol": "MSFT", "qty": 2, "limit": 100, "account": "live"}, [])
    st.set_status(real["id"], "approved", "confirmed by Owner (tap)")
    st.add({"type": "stock_buy", "symbol": "AAPL", "qty": 2, "limit": 100, "account": "paper"}, [])
    sent = []
    remote = NS(secret="s", _rpc=lambda fn, body: sent.append((fn, body["p_rows"])))
    n = audit.ship(st, remote, tmp_path, force=True)
    assert n == 2 and all(r["symbol"] == "MSFT" for r in sent[0][1])               # paper stays local
    assert any(r["by"] == "Owner" for r in sent[0][1])
    assert audit.ship(st, remote, tmp_path, force=True) == 0 and len(sent) == 1    # nothing twice


def test_two_exits_never_oversell(tmp_path):
    cfg = Config(state_dir=str(tmp_path))
    cfg.live = LiveConfig(enabled=True, account="U7654321", sleeve_enabled=True)
    real = FakeBroker(AccountState("U7654321", 20_000, 10_000, 10_000, [Position("CAT", "STK", 10, 90, 100)]), live=True)
    b = Bridge(cfg, Store(tmp_path / "t.db"), lambda ro: real, lambda ro, acct=None: real)
    sell = dict(type="stock_sell", symbol="CAT", qty=10, limit=99, account="live", purpose="sleeve",
                meta={"rule": "crash"})
    p1 = b.propose(sell)
    b.store.set_status(p1["id"], "submitted", "working")                          # the crash sell is at IBKR
    p2 = b.propose({**sell, "meta": {"rule": "stop_close"}})
    assert p2["status"] == "rejected" and "already working" in p2["message"]
    p3 = b.propose({**sell, "meta": {"rule": "x"}, "limit": 98})
    assert p3["status"] == "rejected"
