import json
from datetime import date

from ibkr_bridge import journal as jn

ROLES = {"U111": "active", "U222": "income"}


def F(i, t, side, qty, px, sym="AAPL", sec="STK", acct="U111", book="real", ref=None, realized=None, comm=1.0,
      exp=None, k=None, right=None):
    return dict(id=f"e{i}", acct=acct, book=book, t=f"2026-10-{t}T14:00:00+00:00", sec=sec, sym=sym, exp=exp, k=k,
                right=right, side=side, qty=qty, px=px, mult=100.0 if sec == "OPT" else 1.0, ref=ref, comm=comm,
                realized=realized)


def test_fifo_round_trip_scale_in_out_and_open_mark():
    fills = [F(1, "01", "BOT", 10, 100), F(2, "02", "BOT", 10, 110), F(3, "05", "SLD", 20, 120),
             F(4, "06", "BOT", 5, 50, sym="MSFT")]
    out = jn.lifecycles(fills, ROLES, {("STK", "MSFT", None, None, None): 60.0}, date(2026, 10, 7))
    closed = [t for t in out if t["status"] == "closed"][0]
    assert closed["qty"] == 20 and closed["entry"] == 105 and closed["exit"] == 120
    assert closed["pnl"] == 300 - 3 and closed["days"] == 4 and closed["account"] == "active"
    op = [t for t in out if t["status"] == "open"][0]
    assert op["symbol"] == "MSFT" and op["pnl"] == 50 - 1 and op["exit"] == 60.0


def test_short_option_uses_ibkr_realized_and_flip():
    fills = [F(1, "01", "SLD", 2, 5.0, sym="SPY", sec="OPT", exp="20261113", k=600.0, right="P", acct="U222"),
             F(2, "03", "BOT", 2, 2.0, sym="SPY", sec="OPT", exp="20261113", k=600.0, right="P", acct="U222",
               realized=590.0)]
    t = jn.lifecycles(fills, ROLES, today=date(2026, 10, 3))[0]
    assert t["side"] == "short" and t["pnl"] == 590.0 and t["account"] == "income"
    assert t["desc"] == "SPY 13 Nov 600P" and t["kind"] == "option"
    flip = jn.lifecycles([F(1, "01", "BOT", 5, 10), F(2, "02", "SLD", 8, 12)], ROLES, today=date(2026, 10, 2))
    assert [x["status"] for x in flip] == ["closed", "open"] and flip[1]["side"] == "short" and flip[1]["qty"] == 3


def test_close_of_position_opened_before_the_log():
    t = jn.lifecycles([F(1, "04", "SLD", 10, 50, realized=120.0)], ROLES, today=date(2026, 10, 4))[0]
    assert t["status"] == "closed" and t["pnl"] == 120.0 and t["opened"] is None and t["entry"] == 38.0


def test_record_merges_by_exec_id(tmp_path):
    p = tmp_path / "j" / "fills.json"
    assert jn.record(p, [F(1, "01", "BOT", 1, 1, comm=None)]) == 1
    assert jn.record(p, [F(1, "01", "BOT", 1, 1, comm=2.0)]) == 0
    assert json.loads(p.read_text())["e1"]["comm"] == 2.0


def test_build_merges_bridge_and_manual_and_skips_bridge_fills(tmp_path):
    g = dict(id="p1", type="option_buy", symbol="JPM", qty=1, entry=3.0, status="closed", entry_date="2026-10-01",
             exit_date="2026-10-03", days=2, pnl=150.0, capital=300.0, R=0.5, edge=140.0, label="Swing trades",
             exit=dict(px=4.5, how="closed", rule="target"),
             intent=dict(type="option_buy", symbol="JPM", expiry="20261120", strike=100, right="C",
                         rationale="a close above the 20-day high"))
    live = dict(g, id="p2", intent=dict(g["intent"], ibkr_account="U222"))
    (tmp_path / "scorecard.json").write_text(json.dumps(dict(trades=[g])))
    (tmp_path / "scorecard_live.json").write_text(json.dumps(dict(trades=[live])))
    jn.record(tmp_path / "journal" / "fills.json",
              [F(1, "01", "BOT", 1, 3.0, ref="p1", book="paper", acct="DU1"), F(2, "02", "BOT", 3, 20, sym="F")])
    d = jn.build(tmp_path, {"p1", "p2"}, ROLES, date(2026, 10, 5), "now")
    accts = {t["id"]: t["account"] for t in d["trades"]}
    assert accts == {"b-p1": "paper", "b-p2": "income", "m-e2": "active"}
    b = next(t for t in d["trades"] if t["id"] == "b-p1")
    assert b["desc"] == "JPM 20 Nov 100C" and b["pnlPct"] == 50.0
    assert b["how"] == "closed (target)" and b["why"] == "a close above the 20-day high"
    assert [a["key"] for a in d["accounts"]] == ["active", "income", "longterm", "paper"] and d["fillsSince"] == "2026-10-01"


def test_debit_spread_is_a_spread_not_a_stock():
    t = dict(id="p9", type="debit_spread_open", symbol="QQQ", qty=1, entry=4.0, status="open", entry_date="2026-11-06",
             pnl=10.0, capital=400.0, label="Swing trades",
             intent=dict(type="debit_spread_open", symbol="QQQ", expiry="20261204", right="C", long_strike=600.0,
                         short_strike=610.0))
    row = jn.bridge_trades([t], "real", ROLES)[0]
    assert row["kind"] == "spread" and row["side"] == "long" and row["desc"] == "QQQ 4 Dec 600/610C"
