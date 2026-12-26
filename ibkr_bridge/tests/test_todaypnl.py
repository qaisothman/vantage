"""Profit of today: from the last close, or from the owner's own price for what they traded today."""
import json
from datetime import datetime
from types import SimpleNamespace as NS

import pytest

from ibkr_bridge import liveview, stream, todaypnl
from ibkr_bridge.store import ET

NOW = datetime(2026, 11, 18, 15, 0, tzinfo=ET)                      # a Wednesday
READ = datetime(2026, 11, 18, 14, 0, tzinfo=ET)


def at(h, m=0, day=18):
    return datetime(2026, 11, day, h, m, tzinfo=ET).isoformat()


def fill(side, qty, px, t, sym="MSFT", sec="STK", comm=1.0, acct="U1", **more):
    return dict(acct=acct, book="real", t=t, sec=sec, sym=sym, side=side, qty=qty, px=px,
                mult=100.0 if sec == "OPT" else 1.0, comm=comm, **more)


def doc(tmp_path, fills=(), held=(), quotes=None, now=NOW):
    (tmp_path / "journal").mkdir(exist_ok=True)
    (tmp_path / "journal" / "fills.json").write_text(json.dumps({str(i): f for i, f in enumerate(fills)}))
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        read_at=READ.isoformat(), accounts=[], all_positions=[
            dict(dict(sec_type="STK", account="U1", avg_cost=90.0), **p) for p in held])))
    return liveview.build(tmp_path, quotes or {"MSFT": dict(last=103.0, prevClose=100.0)}, now)


def test_held_since_yesterday_counts_from_the_last_close(tmp_path):
    d = doc(tmp_path, held=[dict(symbol="MSFT", qty=10)])
    assert d["dayPnl"] == 30 and d["positions"][0]["dayPnl"] == 30 and d["dayMissing"] == [] == d["closed"]


def test_bought_today_counts_from_the_buy_price_after_the_fee(tmp_path):
    d = doc(tmp_path, [fill("BOT", 10, 104.0, at(10))], [dict(symbol="MSFT", qty=10)])
    assert d["dayPnl"] == -11                                      # not +30: the price was 104, not yesterday's 100
    d = doc(tmp_path, [fill("BOT", 4, 104.0, at(10))], [dict(symbol="MSFT", qty=10)])
    assert d["dayPnl"] == 6 * 3 - 4 - 1                              # 6 shares since yesterday, 4 bought today


@pytest.mark.parametrize("fills, profit", [
    ([("SLD", 10, 97.0, at(11))], -31),                              # held since yesterday, sold today
    ([("BOT", 10, 99.0, at(10)), ("SLD", 10, 101.0, at(11))], 18),   # in and out today
])
def test_a_position_closed_today_still_counts(tmp_path, fills, profit):
    d = doc(tmp_path, [fill(*f) for f in fills])
    assert d["positions"] == [] and d["dayPnl"] == profit
    assert d["closed"] == [dict(key="MSFT", symbol="MSFT", dayPnl=profit)]


def test_a_part_sold_today_counts_up_to_its_sale(tmp_path):
    d = doc(tmp_path, [fill("SLD", 4, 101.0, at(11))], [dict(symbol="MSFT", qty=6)])
    assert d["dayPnl"] == 6 * 3 + 4 - 1 and d["closed"] == []


def test_a_trade_after_the_snapshot_is_not_counted_twice(tmp_path):
    d = doc(tmp_path, [fill("SLD", 10, 101.0, at(14, 30))], [dict(symbol="MSFT", qty=10)])      # still in the snapshot
    assert d["dayPnl"] == 9
    d = doc(tmp_path, [fill("BOT", 10, 101.0, at(14, 30))])                                      # not yet in it
    assert d["dayPnl"] == 0 and d["closed"] == []


def test_a_short_closed_today(tmp_path):
    d = doc(tmp_path, [fill("BOT", 5, 98.0, at(11))])
    assert d["dayPnl"] == 9 and d["closed"][0]["dayPnl"] == 9        # short from 100, bought back at 98


def test_options_count_a_hundred_shares_each(tmp_path):
    f = fill("BOT", 2, 1.50, at(10), sym="SPY", sec="OPT", comm=2.0, exp="20261218", k=600.0, right="C")
    held = dict(symbol="SPY", sec_type="OPT", qty=2, expiry="20261218", strike=600.0, right="C")
    d = doc(tmp_path, [f], [held], {"SPY 20261218 600C": dict(bid=1.5, ask=2.5, prevClose=1.0)})
    assert d["dayPnl"] == 98


def test_only_the_same_account_and_the_same_session(tmp_path):
    fills = [fill("BOT", 10, 104.0, at(10), acct="U2"), fill("BOT", 10, 90.0, at(10, day=17)),
             dict(fill("BOT", 10, 90.0, at(10)), book="paper")]
    d = doc(tmp_path, fills, [dict(symbol="MSFT", qty=10), dict(symbol="MSFT", qty=10, account="U2")])
    assert d["dayPnl"] == 30 - 11


def test_the_weekend_shows_fridays_result(tmp_path):
    for t in (datetime(2026, 11, 20, 21, tzinfo=ET), datetime(2026, 11, 21, 12, tzinfo=ET),
              datetime(2026, 11, 22, 19, tzinfo=ET)):
        assert todaypnl.session_of(t).isoformat() == "2026-11-20"
    assert todaypnl.session_of(datetime(2026, 11, 22, 20, 5, tzinfo=ET)).isoformat() == "2026-11-23"


def test_a_missing_price_is_named_and_a_damaged_journal_gives_no_figure(tmp_path):
    d = doc(tmp_path, [fill("SLD", 5, 50.0, at(11), sym="KO")], [dict(symbol="MSFT", qty=10)])
    assert d["dayPnl"] == 30 and d["dayMissing"] == ["KO"]
    (tmp_path / "journal" / "fills.json").write_text('{"1": {"acct"')
    d = liveview.build(tmp_path, {"MSFT": dict(last=103.0, prevClose=100.0)}, NOW)
    assert d["dayPnl"] is None and d["positions"][0]["dayPnl"] is None and d["positions"][0]["value"] == 10 * 103


def test_the_stream_keeps_the_price_of_what_was_sold_today(tmp_path, monkeypatch):
    doc(tmp_path, [fill("SLD", 5, 50.0, at(11), sym="KO"),
                   fill("SLD", 1, 2.0, at(11), sym="SPY", sec="OPT", exp="20261218", k=600.0, right="C")])
    real = todaypnl.trades
    monkeypatch.setattr(todaypnl, "trades", lambda state, now: real(state, NOW))
    assert "KO" in stream.symbols(tmp_path, NS(list=lambda **k: []))
    assert [o["key"] for o in liveview.option_positions(tmp_path)] == ["SPY 20261218 600C"]
