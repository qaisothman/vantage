"""Protection details: stray overnight quotes, a stop needs a trade, a missed stop check, a buy no longer at IBKR."""
from datetime import datetime
from zoneinfo import ZoneInfo

from ibkr_bridge import gapguard

ET = ZoneInfo("America/New_York")


def test_stray_overnight_bid_ignored():
    pos = [dict(symbol="CAT", sec_type="STK", qty=10)]
    notes = []
    # bid 80 against a last overnight trade of 110 -> stray, not a stop break
    out = gapguard.night_breaks(pos, {"CAT": 100.0}, {"CAT": {"bid": 80.0, "ask": 112.0, "last": 110.0}}, notes)
    assert out == [] and notes
    out = gapguard.night_breaks(pos, {"CAT": 100.0}, {"CAT": {"bid": 97.0, "ask": 98.0, "last": 97.5}})
    assert out and out[0]["limit"] == round(97.0 * (1 - gapguard.NIGHT_SLIP), 2)


def test_missed_protection_slot_is_reported(tmp_path):
    from ibkr_bridge import jobhealth
    (tmp_path / "stopaudit").mkdir()
    msg = jobhealth.protection_slots(tmp_path, datetime(2026, 11, 4, 12, 0, tzinfo=ET))
    assert msg and "morning stop check" in msg and "closing" not in msg
    assert jobhealth.protection_slots(tmp_path, datetime(2026, 11, 4, 9, 0, tzinfo=ET)) is None
    (tmp_path / "stopaudit" / "done-2026-11-04-am").write_text("x")
    assert jobhealth.protection_slots(tmp_path, datetime(2026, 11, 4, 12, 0, tzinfo=ET)) is None


def test_night_stop_needs_a_trade_under_the_stop():
    pos = [dict(symbol="HON", sec_type="STK", qty=10)]
    notes = []
    # bid 99 under the 100 stop, but the last overnight trade 101 is above it -> not acted
    out = gapguard.night_breaks(pos, {"HON": 100.0}, {"HON": {"bid": 99.0, "ask": 101.0, "last": 101.0}}, notes)
    assert out == [] and any("last overnight trade" in n for n in notes)
    out = gapguard.night_breaks(pos, {"HON": 100.0}, {"HON": {"bid": 98.0, "ask": 99.0, "last": 98.5}})
    assert out


def test_vanished_live_buy_is_reported():
    from ibkr_bridge.remote import vanished

    class St:
        def list(self, statuses=None, limit=0):
            return [dict(id="order002", status="submitted", submitted_at="2026-11-04T15:00:00+00:00",
                         updated_at="2026-11-04T15:00:00+00:00",
                         intent=dict(type="stock_buy", symbol="KO", qty=10, limit=100.0, account="live",
                                     ibkr_account="U1"))]

        def events_for(self, pid, kind=None):
            return []
    gone = vanished([dict(ref="order001", symbol="KO")], St(), "U1")
    assert gone and "no longer working" in gone[0]["what"]
    assert vanished([dict(ref="order002", symbol="KO")], St(), "U1") == []
    assert vanished([], St(), "U9") == []                     # another account's buy: not this account's problem
