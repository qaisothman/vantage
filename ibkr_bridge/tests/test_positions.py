"""positions.py: one plan per holding, with contradictions between orders reported."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from ibkr_bridge import positions

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 6, 11, 0, tzinfo=ET)


def _snap(tmp, positions_, orders):
    (tmp / "ibkr_live_snapshot.json").write_text(json.dumps(dict(all_positions=positions_, open_orders=orders,
                                                                 at=NOW.isoformat())))


def pos(sym, qty, avg, px, sec="STK"):
    return dict(symbol=sym, sec_type=sec, qty=qty, avg_cost=avg, market_price=px, account="U1")


def stp(sym, qty, stop, oid=1, parent=None):
    return dict(order_id=oid, symbol=sym, sec_type="STK", action="SELL", type="STP LMT", qty=qty, stop=stop,
                limit=stop * 0.98, account="U1", parent=parent)


def test_clean_book_has_one_plan(tmp_path):
    _snap(tmp_path, [pos("MSFT", 2, 100, 110)], [stp("MSFT", 2, 90)])
    d = positions.build(tmp_path, now=NOW)
    assert d["counts"] == {"danger": 0, "warn": 0}
    assert "stop 90 at IBKR for 2/2" in d["stocks"][0]["plan"] and d["stocks"][0]["owner"] == "yours"


def test_contradictions_are_named(tmp_path):
    _snap(tmp_path, [pos("MSFT", 2, 100, 110), pos("BND", 10, 100, 101), pos("CAT", 2, 100, 110),
                     pos("HON", 10, 100, 102)],
          [stp("BND", 100, 90, 2), stp("CAT", 2, 90, 3),
           dict(order_id=4, symbol="CAT", sec_type="STK", action="SELL", type="LMT", qty=2, limit=120, account="U1"),
           dict(order_id=5, symbol="HON", sec_type="STK", action="BUY", type="LMT", qty=5, limit=95, account="U1"),
           stp("HON", 5, 90, 6, parent=5)])
    d = positions.build(tmp_path, now=NOW)
    what = " | ".join(c["what"] for c in d["conflicts"] if c["severity"] == "danger")
    assert "MSFT: 2 shares held with NO stop" in what
    assert "BND: stops cover 100 shares but 10" in what     # a long-term fund needs no stop, but this one would short 90
    assert "BND: 10 shares held with NO stop" not in what
    assert "CAT: sells for 4 shares" in what                # limit sell + stop for the same 2 shares
    assert "HON: 10 shares held with NO stop" in what       # the bracket stop of an unfilled buy protects nothing


def test_stops_over_cover_and_fractions(tmp_path):
    _snap(tmp_path, [pos("KO", 2, 100, 110), pos("LIN", 1.5, 100, 110)], [stp("KO", 3, 90, 1), stp("LIN", 1, 90, 2)])
    d = positions.build(tmp_path, now=NOW)
    sev = {c["symbol"]: c["severity"] for c in d["conflicts"]}
    assert sev.get("KO") == "danger" and "LIN" not in sev     # half a share can't carry a stop: info only


def test_the_stop_checks_level_above_the_working_stop_is_information(tmp_path):
    (tmp_path / "stopaudit").mkdir()
    (tmp_path / "stopaudit" / "last.json").write_text(json.dumps(dict(rows=[dict(symbol="CAT", stop=95.0)])))
    _snap(tmp_path, [pos("CAT", 1, 100, 110)], [stp("CAT", 1, 90)])
    d = positions.build(tmp_path, now=NOW)
    assert not d["conflicts"]
    assert any(p["severity"] == "info" and "wants the stop at 95" in p["what"] for p in d["stocks"][0]["problems"])


def test_kinds_and_what_earnings_do_to_each_holding(tmp_path):
    from ibkr_bridge.store import Store
    store = Store(tmp_path / "t.db")
    p = store.add(dict(type="stock_buy", symbol="CAT", qty=1, limit=100, account="live", purpose="sleeve",
                       meta={"strategy": "swingdesk"}), [])
    store.set_status(p["id"], "filled", "test")
    (tmp_path / "events").mkdir()
    (tmp_path / "events" / "doc.json").write_text(json.dumps(dict(earnings=[
        dict(symbol=s, date="2026-11-09") for s in ("CAT", "KO")])))
    _snap(tmp_path, [pos("CAT", 1, 100, 110), pos("KO", 5, 100, 101), pos("VTI", 3, 100, 110), pos("TQQQ", 2, 100, 101)], [])
    rows = {r["symbol"]: r for r in positions.build(tmp_path, store=store, now=NOW)["stocks"]}
    assert [rows[s]["kind"] for s in ("CAT", "VTI", "TQQQ")] == ["stock", "long-term fund", "leveraged ETF"]
    why = {s: next((w["why"] for w in rows[s]["wanted"] if w["rule"] == "earnings gap guard"), None) for s in rows}
    assert "sold before the close" in why["CAT"] and "Claude decides" in why["KO"] and why["VTI"] is None
    assert not rows["VTI"]["problems"] and rows["CAT"]["owner"] == "swingdesk"
    from ibkr_bridge import holdingplan
    plan = {r["symbol"]: r for r in holdingplan.build(tmp_path, store, NOW)["stocks"]}
    assert any(s["rule"] == "earnings" and "sold before the close" in s["line"] for s in plan["CAT"]["sellsIf"])
    assert any("SPY -4% or QQQ -5%" in s["line"] for s in plan["KO"]["sellsIf"]) and not plan["VTI"]["sellsIf"]
    assert any("SPY -2% or QQQ -3%" in s["line"] for s in plan["TQQQ"]["sellsIf"])


def test_jobhealth_reports_danger_only(tmp_path):
    from ibkr_bridge.jobhealth import positions_check
    _snap(tmp_path, [pos("MSFT", 2, 100, 110)], [stp("MSFT", 2, 90)])
    assert positions_check(tmp_path) is None
    _snap(tmp_path, [pos("MSFT", 2, 100, 110)], [])
    assert "NO stop" in positions_check(tmp_path)


def test_a_waiting_sell_that_cancels_the_stop_is_not_counted_twice(tmp_path):
    """1 share held with a stop for 1, plus a waiting sell with cancel_stops: the sell takes the stop away when it
    goes out, so only 1 share can ever be sold and nothing is flagged."""
    from ibkr_bridge.store import Store
    store = Store(tmp_path / "t.db")
    sell = dict(type="stock_sell", symbol="JPM", qty=1, limit=109.0, account="live")
    _snap(tmp_path, [pos("JPM", 1, 100, 110)], [stp("JPM", 1, 90)])
    store.add(dict(sell, cancel_stops=True), [])
    d = positions.build(tmp_path, store=store, now=NOW)
    assert not [c for c in d["conflicts"] if c["severity"] == "danger"]
    assert d["stocks"][0]["waitingSells"] == 1 and "1 waiting to sell" in d["stocks"][0]["plan"]
    # a sell that leaves the stop in place still adds up to 2 shares — that one is real
    s2 = Store(tmp_path / "u.db")
    s2.add(sell, [])
    d = positions.build(tmp_path, store=s2, now=NOW)
    assert any("JPM: sells for 2 shares" in c["what"] for c in d["conflicts"] if c["severity"] == "danger")
    # a trim that shrinks the stop to what stays: 1 of 3 sold + stop shrunk to the 2 that stay = fits
    _snap(tmp_path, [pos("JPM", 3, 100, 110)], [stp("JPM", 3, 90)])
    s3 = Store(tmp_path / "v.db")
    s3.add(dict(sell, keep_qty=2), [])
    assert not [c for c in positions.build(tmp_path, store=s3, now=NOW)["conflicts"] if c["severity"] == "danger"]
    s3.add(dict(sell, qty=2, keep_qty=2), [])                # 3 sold + the stop kept for 2 = 5 > 3 held
    assert any("JPM: sells for 5 shares" in c["what"]
               for c in positions.build(tmp_path, store=s3, now=NOW)["conflicts"])
    # cancel_stops_of only takes one buy's bracket stop: the other stops stay, so they still count
    s4 = Store(tmp_path / "w.db")
    s4.add(dict(sell, qty=3, cancel_stops_of="b1"), [])
    assert any("JPM: sells for 6 shares" in c["what"]
               for c in positions.build(tmp_path, store=s4, now=NOW)["conflicts"])
    # ... unless that buy's bracket stop is the one resting: then the sell takes it away and nothing doubles
    _snap(tmp_path, [pos("JPM", 3, 100, 110)], [dict(stp("JPM", 3, 90), ref="b1")])
    assert not [c for c in positions.build(tmp_path, store=s4, now=NOW)["conflicts"] if c["severity"] == "danger"]
    # two waiting sells of different kinds: if the plain one goes first the stop is still there — flagged
    _snap(tmp_path, [pos("JPM", 2, 100, 110)], [stp("JPM", 2, 90)])
    s5 = Store(tmp_path / "x.db")
    s5.add(dict(sell, cancel_stops=True), [])
    s5.add(sell, [])
    assert any("JPM: sells for 4 shares" in c["what"]
               for c in positions.build(tmp_path, store=s5, now=NOW)["conflicts"])
    # a limit sell already WORKING at IBKR next to the full stop is still flagged, waiting sell or not
    _snap(tmp_path, [pos("JPM", 1, 100, 110)], [stp("JPM", 1, 90, 1), dict(
        order_id=2, symbol="JPM", sec_type="STK", action="SELL", type="LMT", qty=1, limit=120, account="U1")])
    assert any("JPM: sells for 2 shares" in c["what"]
               for c in positions.build(tmp_path, store=store, now=NOW)["conflicts"])


def test_a_fraction_without_a_stop_is_not_a_danger(tmp_path):
    """IBKR takes no stop on a fraction of a share, so half a share without one raises no 'NO stop' alert."""
    _snap(tmp_path, [pos("WMT", 0.5, 100, 110), pos("MSFT", 2, 100, 110)], [])
    d = positions.build(tmp_path, now=NOW)
    danger = " | ".join(c["what"] for c in d["conflicts"] if c["severity"] == "danger")
    assert "MSFT: 2 shares held with NO stop" in danger and "WMT" not in danger
    wmt = next(r for r in d["stocks"] if r["symbol"] == "WMT")
    assert any(c["severity"] == "info" and "fraction" in c["what"] for c in wmt["problems"])
