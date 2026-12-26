"""Sleeves: what belongs where, the cash that sold puts tie up, the room of each sleeve, targets from the app."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from ibkr_bridge import sleeves as slv
from ibkr_bridge.store import Store

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 10, 22, 10, 0, tzinfo=ET)


def test_classify_intents():
    c = slv.classify_intent
    assert c({"type": "stock_buy", "symbol": "VTI"}) == "long"
    assert c({"type": "stock_buy", "symbol": "HD", "meta": {"strategy": "swingdesk"}}) == "swing"
    assert c({"type": "stock_buy", "symbol": "HD", "meta": {"strategy": "ask"}}) == "swing"
    assert c({"type": "csp_open"}) == "income" and c({"type": "put_spread_open"}) == "income"
    assert c({"type": "option_buy", "meta": {"strategy": "ask"}}) == "options"
    assert c({"type": "option_buy", "meta": {"strategy": "hedge", "hedge": True}}) == "hedge"
    assert c({"type": "stock_sell"}) is None and c({"type": "option_close"}) is None


def test_intent_usd():
    assert slv.intent_usd({"type": "stock_buy", "qty": 10, "limit": 50}) == 500
    assert slv.intent_usd({"type": "option_buy", "qty": 2, "limit": 1.5}) == 300
    assert slv.intent_usd({"type": "csp_open", "qty": 1, "strike": 45, "limit": 1}) == 4500
    assert slv.intent_usd({"type": "put_spread_open", "qty": 2, "short_strike": 50, "long_strike": 45, "limit": 1}) == 1000


def test_targets_normalize_and_cache(tmp_path):
    assert slv.targets(tmp_path) == slv.DEFAULT_TARGETS

    class R:
        def sleeve_targets(self):
            return dict(long=0.6, swing=0.2, income=0.1, options=0.05, cash=0.05)
    t = slv.targets(tmp_path, R())
    assert t["long"] == 0.6 and abs(sum(t.values()) - 1) < 1e-6
    assert slv.targets(tmp_path) == t                                   # cached for runs without Supabase
    assert slv.normalize({"long": -1}) is None


def test_targets_never_set_in_the_app_are_the_defaults(tmp_path):
    class R:
        def sleeve_targets(self):
            return None
    assert slv.targets(tmp_path, R()) == slv.DEFAULT_TARGETS


def snap_file():
    return {"accounts": [dict(role="active", netLiq=100_000, cash=30_000), dict(role="income", netLiq=0, cash=0)],
            "all_positions": [
                dict(symbol="MSFT", sec_type="STK", qty=50, market_price=400.0, role="active"),    # the owner's -> long
                dict(symbol="CAT", sec_type="STK", qty=45, market_price=400.0, role="active"),     # an order's -> swing
                dict(symbol="KO", sec_type="OPT", qty=-4, market_price=0.5, strike=55, right="P",
                     expiry="20261127", role="active"),                                         # income 22,000
                dict(symbol="SPY", sec_type="OPT", qty=2, market_price=5.0, strike=600, right="P",
                     expiry="20261120", role="active"),                                         # an order's hedge
                dict(symbol="AAPL", sec_type="OPT", qty=5, market_price=5.0, strike=300, right="C",
                     expiry="20261120", role="active")]}                                        # the owner's -> options


def store_with_history(tmp_path):
    st = Store(tmp_path / "t.db")
    p = st.add({"type": "stock_buy", "symbol": "CAT", "qty": 45, "limit": 400, "account": "live", "purpose": "sleeve",
                "meta": {"strategy": "swingdesk"}}, [], NOW)
    st.set_status(p["id"], "filled", "", now=NOW)
    h = st.add({"type": "option_buy", "symbol": "SPY", "qty": 2, "limit": 5, "expiry": "20261120", "strike": 600,
                "right": "P", "account": "live", "meta": {"strategy": "hedge", "hedge": True}}, [], NOW)
    st.set_status(h["id"], "filled", "", now=NOW)
    st.add({"type": "stock_buy", "symbol": "VTI", "qty": 40, "limit": 300, "account": "live", "purpose": "sleeve",
            "meta": {"strategy": "ask"}}, [], NOW)          # waiting
    return st


def test_every_sleeve_counts_what_it_holds_and_its_room(tmp_path):
    st = store_with_history(tmp_path)
    s = slv.snapshot(tmp_path, st, dict(slv.DEFAULT_TARGETS), snap_file(), NOW)
    r = {x["key"]: x for x in s["sleeves"]}
    assert s["total"] == 100_000
    assert r["long"]["usd"] == 20_000 and r["long"]["waitingUsd"] == 12_000
    assert r["swing"]["usd"] == 18_000 and r["income"]["usd"] == 22_000 and r["options"]["usd"] == 2_500
    assert s["hedge"]["usd"] == 1_000 and "SPY" in s["hedge"]["positions"][0]["desc"]
    assert s["cash"]["usd"] == 30_000 - 22_000                            # the sold puts tie up cash
    assert r["long"]["roomUsd"] == 50_000 - 20_000 - 12_000 and r["swing"]["roomUsd"] == 20_000 - 18_000
    assert r["income"]["roomUsd"] == 0 and r["income"]["over"] is False   # 22% against 15%: not over by DRIFT


def test_a_sleeve_far_over_its_target_has_no_room_and_a_note(tmp_path):
    t = dict(slv.DEFAULT_TARGETS, income=0.05, cash=0.20)
    s = slv.snapshot(tmp_path, store_with_history(tmp_path), t, snap_file(), NOW)
    income = next(x for x in s["sleeves"] if x["key"] == "income")
    assert income["over"] and income["roomUsd"] == 0
    assert any("Income is 22%" in n and "5% target" in n and "Nothing is sold automatically" in n for n in s["notes"])


def test_spread_counts_width_and_publish(tmp_path):
    pos = [dict(symbol="KO", sec_type="OPT", qty=-2, market_price=1, strike=60, right="P", expiry="20261120",
                account="A"),
           dict(symbol="KO", sec_type="OPT", qty=2, market_price=0.4, strike=55, right="P", expiry="20261120",
                account="A")]
    assert slv.position_usd(pos[0], pos) == 1_000                       # (60-55) x 100 x 2
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(snap_file()))
    sent = {}

    class R:
        def sleeve_targets(self):
            return None

        def publish(self, kind, doc):
            sent[kind] = doc
    d = slv.publish(tmp_path, None, R())
    assert sent["sleeves"]["total"] == 100_000 and (tmp_path / "sleeves.json").exists() and d["headline"]
