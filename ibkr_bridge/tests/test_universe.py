"""The app's watch lists."""
import json
from datetime import date, timedelta

from ibkr_bridge import sectors, strategy
from ibkr_bridge import universe as uv


def test_the_lists_hold_the_strategy_the_dow_and_the_funds():
    by = {x["key"]: x for x in uv.build_lists()}
    assert tuple(x["symbol"] for x in by["strategy"]["symbols"]) == strategy.WATCHLIST
    assert len(by["index:dow"]["symbols"]) == 30
    assert by["index:funds"]["symbols"][0] == dict(symbol="SPY", name="S&P 500")
    assert {x["group"] for x in by.values()} == {"index", "sector", "funds"}          # the tabs of the app
    assert len(uv.members()) == len(set(uv.members()))
    assert uv.priority(strategy.WATCHLIST[0]) < uv.priority("NVDA") < uv.priority("XLK")


def test_every_listed_stock_has_a_sector():
    for symbol in (*strategy.WATCHLIST, *uv.DOW_30):
        assert sectors.stock_sector(symbol) in sectors.STOCK_SECTORS, symbol


def test_in_focus_is_the_next_week_of_earnings_and_the_document_is_published(tmp_path):
    today = date.today()
    (tmp_path / "events").mkdir()
    (tmp_path / "events" / "doc.json").write_text(json.dumps(dict(earnings=[
        dict(symbol="KO", date=(today + timedelta(days=30)).isoformat()),
        dict(symbol="HD", date=(today + timedelta(days=3)).isoformat()),
        dict(symbol="JPM", date=(today - timedelta(days=3)).isoformat())])))
    sent = {}

    class Remote:
        def publish(self, kind, doc):
            sent[kind] = doc
    doc = uv.run(tmp_path, Remote(), log=lambda *_: None)
    assert doc["inFocus"] == [dict(symbol="HD", why=[f"earnings {today + timedelta(days=3):%m-%d}"])]
    assert sent["lists"] == doc == json.loads((tmp_path / "universe" / "lists.json").read_text())


def test_a_sector_comes_from_the_map_then_from_the_fundamentals_cache(tmp_path):
    (tmp_path / "fundamentals").mkdir()
    (tmp_path / "fundamentals" / "deep.json").write_text(json.dumps(dict(ABC=dict(sector="Energy"))))
    assert sectors.sector_of("spy", tmp_path) == "Index" and sectors.is_fund("SPY")
    assert sectors.sector_of("KO", tmp_path) == "Consumer Defensive" and not sectors.is_fund("KO")
    assert sectors.sector_of("ABC", tmp_path) == "Energy"
    assert sectors.sector_of("XYZ", tmp_path) == "Other"
