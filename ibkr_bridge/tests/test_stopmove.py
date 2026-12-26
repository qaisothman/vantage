"""Stop raises (stopmove.raise_stop): the caller's reason is kept, a raise without a reason is complete too, and of
two stop orders on a holding the lower one is raised.
"""
import json
from types import SimpleNamespace as NS

from ibkr_bridge import stopmove


def _bridge(tmp_path, orders, intents, moved, logged):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(all_positions=[
        dict(symbol="XOM", sec_type="STK", qty=10, avg_cost=100.0, account="U1")])))

    class B:
        cfg = NS(state_path=str(tmp_path))
        store = NS(get=lambda ref: dict(intent=intents[ref]) if ref in intents else None,
                   set_intent=lambda ref, it: intents.__setitem__(ref, it),
                   log=lambda ref, kind, d: logged.append((ref, kind, d)),
                   db=NS(commit=lambda: None))

        def _with_broker(self, ro, fn, live=True, account=None):
            def adjust(ref, price=None, qty=None):
                for o in orders:
                    if o["ref"] == ref and price > o["stop"]:
                        o["stop"] = price
                moved.append((ref, price))
                return 1
            return fn(NS(open_orders=lambda: orders, adjust_stop=adjust))
    return B()


def _stop(ref, qty, stop):
    return dict(symbol="XOM", sec_type="STK", action="SELL", type="STP LMT", stop=stop, qty=qty, ref=ref)


def test_a_raise_by_claude_keeps_its_reason_and_reports_done(tmp_path, monkeypatch):
    monkeypatch.setattr("ibkr_bridge.room.check_raise", lambda *a, **k: (a[2], ""))
    orders, moved, logged = [_stop("order001", 10, 90.0)], [], []
    intents = {"order001": dict(type="stock_stop", symbol="XOM", stop=90.0, limit=89.0)}
    ok, line = stopmove.raise_stop(_bridge(tmp_path, orders, intents, moved, logged), "XOM", 95.0,
                                   why="under the 20-day average", by="claude (dispatcher)", last=110.0)
    assert ok and "90.00 -> 95.00" in line and moved == [("order001", 95.0)]
    assert logged[0][2]["why"] == "under the 20-day average"
    assert intents["order001"]["stop"] == 95.0 and intents["order001"]["limit"] == 94.0


def test_a_raise_without_a_reason_is_complete(tmp_path, monkeypatch):
    monkeypatch.setattr("ibkr_bridge.room.check_raise", lambda *a, **k: (a[2], ""))
    orders, moved, logged = [_stop("order001", 10, 90.0)], [], []
    intents = {"order001": dict(type="stock_stop", symbol="XOM", stop=90.0, limit=89.0)}
    ok, _ = stopmove.raise_stop(_bridge(tmp_path, orders, intents, moved, logged), "XOM", 95.0, why=None,
                                by="claude (dispatcher)", last=110.0)
    assert ok and logged[0][2]["why"] == ""


def test_the_lower_of_two_stops_is_raised_and_the_higher_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr("ibkr_bridge.room.check_raise", lambda *a, **k: (a[2], ""))
    orders, moved, logged = [_stop("hi", 5, 95.0), _stop("lo", 5, 90.0)], [], []
    intents = {"hi": dict(type="stock_stop", symbol="XOM", stop=95.0, limit=94.0),
               "lo": dict(type="stock_stop", symbol="XOM", stop=90.0, limit=89.0)}
    b = _bridge(tmp_path, orders, intents, moved, logged)
    ok, line = stopmove.raise_stop(b, "XOM", 95.0, why="match the other stop", by="claude (dispatcher)", last=110.0)
    assert ok and moved == [("lo", 95.0)] and intents["hi"]["stop"] == 95.0 and intents["lo"]["stop"] == 95.0
    ok, line = stopmove.raise_stop(b, "XOM", 95.0, why="again", by="claude (dispatcher)", last=110.0)
    assert not ok and "stops only move up" in line and len(moved) == 1


def test_a_hands_off_holding_is_still_refused(tmp_path, monkeypatch):
    monkeypatch.setattr("ibkr_bridge.handsoff.active", lambda *a, **k: "XOM is hands off")
    orders, moved, logged = [_stop("order001", 10, 90.0)], [], []
    ok, line = stopmove.raise_stop(_bridge(tmp_path, orders, {}, moved, logged), "XOM", 95.0, why="x",
                                   by="claude (dispatcher)", last=110.0)
    assert not ok and "hands off" in line and not moved


def test_a_stop_already_higher_in_one_account_does_not_hold_back_the_other(tmp_path, monkeypatch):
    monkeypatch.setattr("ibkr_bridge.room.check_raise", lambda *a, **k: (a[2], ""))
    monkeypatch.setattr("ibkr_bridge.autojudge.judge_adjust", lambda *a, **k: (True, "ok"))
    monkeypatch.setattr(stopmove, "_SLEEP", lambda s: None)
    orders = dict(U1=[_stop("a", 10, 100.0)], U2=[_stop("b", 10, 90.0)])
    b = _bridge(tmp_path, [], {}, [], [])
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(all_positions=[
        dict(symbol="XOM", sec_type="STK", qty=10, avg_cost=100.0, account=a) for a in orders])))

    def with_broker(ro, fn, live=True, account=None):
        def adjust(ref, price=None, qty=None):
            next(o for o in orders[account] if o["ref"] == ref)["stop"] = price
            return 1
        return fn(NS(open_orders=lambda: orders[account], adjust_stop=adjust))
    b._with_broker = with_broker
    ok, _ = stopmove.raise_stop(b, "XOM", 95.0, by="system", last=110.0)
    assert ok and orders["U1"][0]["stop"] == 100.0 and orders["U2"][0]["stop"] == 95.0
