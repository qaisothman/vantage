"""The analysis job: bars, the list of symbols, the market block."""
import json
from datetime import date, datetime, timedelta

from ibkr_bridge import analysis_run as ar
from ibkr_bridge import strategy
from ibkr_bridge.store import ET


def read(bias, gauge):
    return dict(bias=bias, sentiment=dict(gauge=gauge), timeframes=dict(W=dict(score=60), D=dict(score=-30)))


def test_the_market_block_is_the_index_funds_together(tmp_path):
    (tmp_path / "pulse").mkdir()
    (tmp_path / "pulse" / "regime.json").write_text(json.dumps(dict(state="GO", action="New trades at normal size.")))
    (tmp_path / "pulse" / "doc.json").write_text(json.dumps(dict(vix=dict(level=17.2))))
    m = ar.market(dict(SPY=read("uptrend", 60), QQQ=read("uptrend", 70), KO=read("downtrend", 10)), tmp_path)
    assert m["status"] == "GO" and m["sentiment"] == dict(gauge=65, label="greed")
    assert m["indexes"]["SPY"] == dict(bias="uptrend", score=dict(W=60, D=-30)) and "KO" not in m["indexes"]
    assert "VIX 17.2" in m["notes"] and "0 of 1 stocks in an uptrend" in m["notes"]


def test_the_market_block_without_any_data(tmp_path):
    m = ar.market({}, tmp_path)
    assert m["sentiment"] == dict(gauge=50, label="neutral") and m["status"] is None and m["notes"] == []


def test_the_symbols_are_the_watch_lists_and_what_was_asked_for_lately(tmp_path):
    (tmp_path / "analysis").mkdir()
    old = (date.today() - timedelta(days=ar.KEEP_ASKED + 1)).isoformat()
    (tmp_path / "analysis" / "extra.json").write_text(json.dumps(dict([("ABC.L", date.today().isoformat())], IBM=date.today().isoformat(), DIS=old)))

    syms = ar.universe(tmp_path)
    assert syms[:4] == list(ar.INDEXES) and set(strategy.WATCHLIST) <= set(syms) and "IBM" in syms
    assert "DIS" not in syms and "ABC.L" not in syms and len(syms) == len(set(syms))


def test_the_last_sessions_replace_the_cached_ones():
    row = dict(_day="2026-11-02", d=["2026-10-29", "2026-10-30"], o=[1, 2], h=[1, 2], l=[1, 2], c=[1, 2], v=[1, 2])
    tail = dict(d=["2026-10-30", "2026-11-02"], o=[2, 3], h=[2.5, 3], l=[2, 3], c=[2.2, 3], v=[5, 6])
    m = ar.merge_tail(row, tail)
    assert m["d"][-1] == "2026-11-02" and m["c"] == [1, 2.2, 3] and m["_day"] == "2026-11-02"


def test_which_bars_still_form():
    monday = dict(d=["2026-10-30", "2026-11-02"])
    assert ar.partial_flags(monday, datetime(2026, 11, 2, 11, 0, tzinfo=ET)) == dict(D=True, W=True, M=True)
    assert ar.partial_flags(monday, datetime(2026, 11, 2, 17, 0, tzinfo=ET)) == dict(D=False, W=True, M=True)
    weekend = datetime(2026, 10, 31, 12, 0, tzinfo=ET)
    assert ar.partial_flags(dict(d=["2026-10-30"]), weekend) == dict(D=False, W=False, M=False)
