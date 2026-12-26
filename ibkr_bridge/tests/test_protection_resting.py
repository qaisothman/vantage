"""A protective stop resting at IBKR (submitted stock_stop) is the live stop, not old attached ones."""
import json

from ibkr_bridge import protection
from ibkr_bridge.agent import _how_sized
from ibkr_bridge.store import Store


def test_resting_stop_replaces_old_attached_stops(tmp_path):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(
        {"all_positions": [{"symbol": "HON", "sec_type": "STK", "qty": 10}]}))
    st = Store(tmp_path / "t.db")
    b = st.add(dict(type="stock_buy", symbol="HON", qty=5, limit=100.0, stop=85.0, account="live"), [])
    st.set_status(b["id"], "filled")
    s = st.add(dict(type="stock_stop", symbol="HON", qty=10, limit=89.0, stop=90.0, account="live"), [])
    st.set_status(s["id"], "submitted")
    p = protection.of(tmp_path, st)[(True, "HON")]
    assert p["disaster"] == 90.0 and "working" in p["why"]


def test_how_sized_explains_engine_and_the_owners_resize():
    r = ("Claude (Ask): starter at 100.00 · Sized by the engine: 0.25% of $50,000 = $125 at risk; "
         "stop 87.50 (2 average daily ranges); 10 shares total "
         "Size changed by Owner in the app: 10 -> 5.")
    t = _how_sized({"rationale": r})
    assert "stop 87.50" in t and "10 -> 5" in t
    assert _how_sized({"rationale": "plain"}) is None
