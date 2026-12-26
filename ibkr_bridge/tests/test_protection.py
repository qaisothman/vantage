"""Existing protection is seen: no duplicate stop from Ask-Claude, no guard panic-close on a protected stock."""
import json
from datetime import date
from types import SimpleNamespace

from ibkr_bridge import ai, guard, protection
from ibkr_bridge.config import GuardConfig
from ibkr_bridge.store import Store


def _state(tmp_path):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(
        {"all_positions": [{"symbol": "CAT", "sec_type": "STK", "qty": 10, "avg_cost": 100.0}]}))
    store = Store(tmp_path / "t.db")
    p = store.add(dict(type="stock_buy", symbol="CAT", qty=10, limit=100.0, stop=95.0, server_stop=90.0,
                       account="live", purpose="sleeve", meta={"strategy": "swingdesk"}), [])
    store.set_status(p["id"], "filled", "test")
    return store


def test_the_stop_attached_to_a_buy_protects_the_position(tmp_path):
    store = _state(tmp_path)
    p = protection.of(tmp_path, store)[(True, "CAT")]
    assert p["disaster"] == 90.0 and p["source"] == "attached" and "90.00" in protection.line(p)
    assert protection.at_ibkr(p)
    assert (False, "CAT") not in protection.of(tmp_path, store)


def test_ask_stop_refused_when_already_protected(tmp_path):
    store = _state(tmp_path)
    made = []
    b = SimpleNamespace(propose=lambda it, now=None: made.append(it) or {"status": "proposed"}, store=store)
    lines = ai.place_orders(b, [{"action": "stop", "symbol": "CAT", "qty": 10, "stop": 95.0}], "set the orders", tmp_path)
    assert not made and "already protected" in lines[0]
    lines = ai.place_orders(b, [{"action": "stop", "symbol": "CAT", "qty": 10, "stop": 97, "replace": True}],
                            "move it", tmp_path)
    assert made and made[0]["type"] == "stock_stop"


def test_guard_alerts_only_on_protected_stock():
    items = [dict(key="live-1:CAT", symbol="CAT", kind="stock", qty=10, cost=100.0, book="live",
                  close=dict(type="stock_sell", symbol="CAT", qty=10))]
    alerts, closes = guard.evaluate({"CAT": (94.0, 100.0)}, items, GuardConfig(), {}, date(2026, 10, 23),
                                    {"live-1:CAT": "IBKR stop 90.00 rests"})
    assert alerts and not closes and "no close needed" in alerts[0]["body"] and alerts[0]["book"] == "real"
    alerts, closes = guard.evaluate({"CAT": (94.0, 100.0)}, items, GuardConfig(), {}, date(2026, 10, 23))
    assert closes


def test_pulse_rings_only_what_matters():
    from ibkr_bridge.pulse import buzz
    assert buzz("Pre-market: SPY up 0.5%") and buzz("VIX above 30: 31.0 (+20%)") and buzz("Big day: SPY -2%")
    assert not buzz("QQQ broke below 500.00 — yesterday's close") and not buzz("VIX above 20: 20.5 (+5%)")
    assert not buzz("Midday: SPY flat") and not buzz("VIX back under 20: 19.5")


def test_daily_cap_skips_orders_the_owner_asked_for():
    from datetime import date as _d
    from ibkr_bridge import risk
    from ibkr_bridge.config import LiveConfig
    lc = LiveConfig(enabled=True, sleeve_enabled=True, account="U1")
    it = dict(type="stock_buy", symbol="NEM", qty=10, limit=100.0, stop=90.0, account="live", purpose="sleeve",
              meta={"strategy": "ask", "asked": True})
    from ibkr_bridge.models import AccountState
    st = AccountState("U1", 50_000, 50_000, 50_000, [])
    v = risk.check_live(it, st, lc, "ask", 9, _d(2026, 10, 23))
    assert not any("new system positions this week" in x for x in v)
    it["meta"] = {"strategy": "ask"}
    v = risk.check_live(it, st, lc, "ask", 9, _d(2026, 10, 23))
    assert any("new system positions this week" in x for x in v)
