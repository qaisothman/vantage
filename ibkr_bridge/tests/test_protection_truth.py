"""Protection follows what is really working at IBKR, not old orders in the store."""
import json
from datetime import datetime, timezone

from ibkr_bridge import protection, standing
from ibkr_bridge.config import Config
from ibkr_bridge.store import Store

NOW = datetime(2026, 11, 6, 17, 0, tzinfo=timezone.utc)


def _snap(tmp, positions, orders, at=NOW):
    (tmp / "ibkr_live_snapshot.json").write_text(json.dumps(dict(at=at.isoformat(), all_positions=positions,
                                                                 open_orders=orders)))


def test_old_stop_in_the_store_is_not_protection(tmp_path):
    st = Store(tmp_path / "t.db")
    p = st.add(dict(type="stock_stop", symbol="CAT", qty=1, stop=90.0, limit=89.0, account="live"), [], now=NOW)
    st.set_status(p["id"], "submitted", now=NOW)
    pos = [dict(symbol="CAT", sec_type="STK", qty=1.5, avg_cost=100, market_price=95, account="U1"),
           dict(symbol="MSFT", sec_type="STK", qty=10, avg_cost=90, market_price=100, account="U1")]
    _snap(tmp_path, pos, [dict(order_id=1, symbol="MSFT", sec_type="STK", action="SELL", type="STP LMT", qty=10,
                               stop=95.0, account="U1")])
    prot = protection.of(tmp_path, st, now=NOW)
    assert (True, "CAT") not in prot                       # the store has a stop at 90, IBKR has none
    assert protection.at_ibkr(prot[(True, "MSFT")]) and "95.00 working at IBKR" in prot[(True, "MSFT")]["why"]
    _snap(tmp_path, pos, [], at=datetime(2026, 11, 6, 15, 0, tzinfo=timezone.utc))   # stale snapshot: store again
    assert (True, "CAT") in protection.of(tmp_path, st, now=NOW)


def test_any_protective_stop_goes_through_the_exits_rule(tmp_path):
    cfg = Config(state_dir=str(tmp_path))
    cfg.standing.exits = True
    st = Store(tmp_path / "t.db")
    p = st.add(dict(type="stock_stop", symbol="CAT", qty=1, stop=90, limit=89, account="live",
                    meta=dict(strategy="ask", asked=True)), [], now=NOW)
    assert standing.rule_for(cfg, st, p) == "exits"       # a protective stop needs no tap
    q = st.add(dict(type="stock_stop", symbol="CAT", qty=1, stop=85, limit=84, account="live",
                    meta=dict(owner_word=True)), [], now=NOW)
    assert standing.rule_for(cfg, st, q) is None          # lowering a stop is the owner's call


def test_snapshot_prices_filled_from_the_stream(tmp_path):
    import time
    from ibkr_bridge.models import AccountState, Position
    from ibkr_bridge.remote import _fill_prices
    (tmp_path / "stream").mkdir()
    (tmp_path / "stream" / "quotes.json").write_text(json.dumps(dict(ts=time.time(), quotes={
        "KO": {"last": 105.0, "src": "ibkr"}, "PG": {"last": 101.0, "src": "ibkr"}})))
    st = AccountState("U1", 1, 1, 1, [Position("KO", "STK", 10, 90.0, 90.0), Position("PG", "STK", 10, 95.0, 100.0),
                                      Position("VZ", "STK", 10, 80.0, 80.0)])
    assert _fill_prices(tmp_path, st) == 1
    assert st.positions[0].market_price == 105.0 and st.positions[1].market_price == 100.0   # a real price stays
    assert st.positions[2].market_price == 80.0                                               # no stream price: as is
