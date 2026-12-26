"""How far an automatic rule may raise a stop (room.py)."""
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from ibkr_bridge import room, stopmove

ET = ZoneInfo("America/New_York")


def at(h, m, day=6):
    return datetime(2026, 11, day, h, m, tzinfo=ET).astimezone(timezone.utc)


def fill(sym, t, side="BOT", ref="", qty=1, px=100.0):
    return dict(sym=sym, t=t.isoformat(), side=side, ref=ref, qty=qty, px=px, book="real", sec="STK")


def test_child_of_a_waiting_buy_protects_nothing():
    orders = [dict(order_id=101, symbol="MSFT", action="BUY", type="LMT", qty=10),
              dict(order_id=102, symbol="MSFT", action="SELL", type="STP", stop=90.0, qty=10, parent=101),
              dict(order_id=104, symbol="MSFT", action="SELL", type="STP", stop=90.0, qty=5, parent=103)]
    got = stopmove.stop_orders(orders, "MSFT", {"MSFT"})
    assert [o["order_id"] for o in got] == [104]           # the filled buy's child only


def test_no_automatic_raise_outside_regular_hours_or_at_the_open(tmp_path):
    kw = dict(last=100.0, cost=95.0, atr_pct=0.08, fills=[], closes={})
    assert room.limit(tmp_path, "CAT", now=at(4, 30), **kw)["max"] is None
    assert "10:00" in room.limit(tmp_path, "CAT", now=at(9, 45), **kw)["why"]


def test_new_positions_breathe_two_sessions(tmp_path):
    f = [fill("MSFT", at(11, 0, day=5), px=100.0)]
    # Fri 12:00: one close since the Thu buy -> breathing: max = cost - 1 daily range
    r = room.limit(tmp_path, "MSFT", now=at(12, 0), last=105.0, cost=100.0, atr_pct=0.04, fills=f, closes={})
    assert r["max"] == round(100.0 - 0.04 * 105.0, 2) and "breathe" in r["why"]
    ok, note = room.check_raise(tmp_path, "MSFT", 104.0, 90.0, by="system", now=at(12, 0),
                                last=105.0)
    # (no fills / ATR files here -> no breathing, default 3% ATR) the clamp keeps it >= 1 ATR under the price
    assert ok is not None and ok <= 105.0 * 0.97 + 0.01 and "capped" in note
    # Mon: two closes passed -> the normal room only
    r2 = room.limit(tmp_path, "MSFT", now=at(12, 0, day=9), last=105.0, cost=100.0, atr_pct=0.04, fills=f, closes={})
    assert "breathe" not in r2["why"] and abs(r2["max"] - (105.0 - 0.04 * 105.0)) < 0.02


def test_a_real_winner_skips_the_breathing(tmp_path):
    f = [fill("KO", at(10, 0, day=5))]
    closes = {"2026-11-05": 100 * (1 + 2.5 * 0.03)}                       # closed +2.5 ATR on the buy day
    r = room.limit(tmp_path, "KO", now=at(11, 0), last=108.0, cost=100.0, atr_pct=0.03, fills=f, closes=closes)
    assert "breathe" not in r["why"]


def test_the_owners_word_is_never_limited(tmp_path):
    assert room.check_raise(tmp_path, "CAT", 94.0, 90.0, by="Owner (in chat)", now=at(4, 30)) == (94.0, "")
    assert room.check_raise(tmp_path, "CAT", 94.0, 90.0, by="claude (dispatcher)", now=at(4, 30))[0] is None


def test_fresh_manual_buys(tmp_path):
    (tmp_path / "journal").mkdir()
    rows = {"a": fill("JNJ", at(11, 30, day=5)), "b": fill("MSFT", at(12, 50), ref="a0000001"),
            "c": fill("CAT", at(10, 15)), "d": fill("KO", at(10, 0, day=3))}
    (tmp_path / "journal" / "fills.json").write_text(json.dumps(rows))
    got = room.fresh_manual(tmp_path, at(13, 0))
    assert got == {"CAT"}                                                   # JNJ is over 20 h ago, MSFT is a system order


def test_raise_stop_clamps_or_refuses(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({"all_positions": [
        {"symbol": "CAT", "qty": 1, "avg_cost": 95.0, "account": "U1"}]}))
    orders = [dict(order_id=7, symbol="CAT", action="SELL", type="STP LMT", stop=90.0, qty=1, ref="r1")]
    moved = []

    class B:
        cfg = NS(state_path=str(tmp_path))
        store = NS(get=lambda ref: None)

        def _with_broker(self, ro, fn, live=True, account=None):
            def adjust(ref, price=None, qty=None):
                moved.append(price)
                for o in orders:                       # the raise is read back from the broker
                    if o["ref"] == ref:
                        o["stop"] = price
                return 1
            return fn(NS(open_orders=lambda: orders, adjust_stop=adjust))
    monkeypatch.setattr("ibkr_bridge.room.regular", lambda now: False, raising=False)
    import ibkr_bridge.mcal as mc
    monkeypatch.setattr(mc, "regular", lambda now, *a, **k: False)
    ok, line = stopmove.raise_stop(B(), "CAT", 94.0, why="just under cost", by="claude (dispatcher)", last=100.0)
    assert not ok and "regular hours" in line and not moved                # outside them: refused
    ok, line = stopmove.raise_stop(B(), "CAT", 94.0, why="owner's call", by="Owner (in chat)", last=100.0)
    assert ok and moved == [94.0]                                           # the owner's word goes through


def test_the_daily_range_of_a_new_holding_is_estimated_from_its_closes():
    from ibkr_bridge.dailybars import range_pct
    assert range_pct([100.0, 110.0] * 12) > 0.1 and range_pct([100.0]) is None
