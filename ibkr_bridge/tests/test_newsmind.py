"""Material news reaches the memory, the reviews, Claude's dispatcher and the score of an order."""
import json
from datetime import datetime, timedelta, timezone

from ibkr_bridge import newsmind, scoring

NOW = datetime(2026, 10, 28, 21, 0, tzinfo=timezone.utc)


class Store:
    def __init__(self, ps):
        self.ps = ps

    def list(self, statuses=None, limit=0):
        return [p for p in self.ps if not statuses or p["status"] in statuses]


def item(key, title, tickers, **ai):
    return dict(key=key, title=title, tickers=tickers, source="CNBC", at=NOW.isoformat(), ai=ai)


def test_material_news_reaches_memory_orders_and_claude(tmp_path):
    store = Store([{"id": "n1", "status": "proposed", "intent": {"account": "live", "symbol": "MSFT"}},
                   {"id": "c1", "status": "submitted", "intent": {"account": "live", "symbol": "CRM"}}])
    tri = [item("a", "Microsoft faces DOJ antitrust scrutiny", ["MSFT"], material=True, direction="bearish",
                scope="stock", urgency="today", why="antitrust probe", affects=[]),
           item("b", "Oracle sinks on miss", ["ORCL"], material=True, direction="bearish", scope="sector",
                urgency="now", affects=["CRM", "ADBE"], why="software demand worry"),
           item("c", "Stocks to watch", [], material=False),
           item("d", "Fed signals another hike", [], material=True, direction="bearish", scope="market",
                urgency="now", affects=["SPY", "QQQ"], why="hawkish Fed")]
    out = newsmind.process(tmp_path, tri, {"META"}, store, NOW, log=lambda *_: None)
    assert out["material"] == 3 and out["recheck"] == ["MSFT"] and out["toClaude"] == 3
    q = json.loads((tmp_path / "agentic" / "queue.json").read_text())
    assert any("working order at IBKR on CRM" in e["body"] for e in q) and any("market-wide" in e["body"] for e in q)
    assert newsmind.recent(tmp_path, "CRM", 24, NOW)[0]["why"] == "software demand worry"
    assert newsmind.stale_since(tmp_path, "MSFT")
    # the same headlines don't go to Claude twice
    assert newsmind.process(tmp_path, tri, {"META"}, store, NOW, log=lambda *_: None)["toClaude"] == 0


def test_one_look_per_story_and_a_new_one_when_the_direction_turns(tmp_path):
    def news(key, direction):
        tri = [item(key, f"Apple {key}", ["AAPL"], material=True, direction=direction, scope="stock", urgency="today")]
        return newsmind.process(tmp_path, tri, {"AAPL"}, Store([]), NOW, log=lambda *_: None)["toClaude"]
    assert [news("a", "bearish"), news("b", "bearish"), news("c", "bullish")] == [1, 0, 1]


def test_the_memory_drops_old_news(tmp_path):
    old = NOW - timedelta(hours=newsmind.KEEP_HOURS + 1)
    newsmind.remember(tmp_path, [dict(item("a", "x", ["AAPL"], material=True), at=old.isoformat())], old)
    assert len(newsmind.recent(tmp_path, "AAPL", 24, old)) == 1
    assert newsmind.remember(tmp_path, [], NOW) == []


def test_bearish_news_is_a_minus_reason_in_the_score(tmp_path):
    newsmind.remember(tmp_path, [item("a", "x", ["MSFT"], material=True, direction="bearish", why="DOJ probe")], NOW)
    sc = scoring.score({"type": "stock_buy", "symbol": "MSFT", "limit": 100, "meta": {}}, tmp_path, now=NOW)
    assert any(r.startswith("− news: DOJ probe") for r in sc["reasons"])
