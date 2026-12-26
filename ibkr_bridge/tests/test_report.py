"""The report card's statistics and verdicts."""
from datetime import date

from ibkr_bridge import report as rp


def tr(label, pnl, r, status="closed", spy=0.0):
    return dict(label=label, strategy=label.lower(), status=status, pnl=pnl, R=r, spy=spy, days=3, entry_date="2026-10-01",
                exit_date="2026-10-01", intent={})


def test_stats_and_verdicts():
    few = rp.stats([tr("A", 100, 1.0)] * 5)
    assert few["verdict"] == "too early" and few["needed"] == 25
    lose = rp.stats([tr("A", -100, -1.0)] * 12 + [tr("A", 50, 0.5)] * 6)
    assert lose["verdict"] == "losing" and lose["expectancy"] < 0
    good = rp.stats([tr("A", 200, 2.0)] * 20 + [tr("A", -100, -1.0)] * 12)
    assert good["verdict"] == "proven" and good["profitFactor"] == round(4000 / 1200, 2)
    assert good["maxDrawdown"] <= 0


def test_a_winner_that_lags_spy_is_not_proven():
    lagging = rp.stats([tr("A", 200, 2.0, spy=500.0)] * 20 + [tr("A", -100, -1.0)] * 12)
    assert lagging["verdict"] == "promising" and lagging["edge"] < 0


def test_paper_and_real_trades_are_counted_apart():
    paper = [tr("A", 100, 1.0), tr("A", -100, -1.0), tr("B", 5, 0.1, status="open"), tr("B", 0, 0, status="noprice")]
    doc = rp.build(paper, [tr("A", 40, 0.4)], date(2026, 10, 21))
    assert [(r["label"], r["closed"], r["open"]) for r in doc["strategies"]] == [("A", 2, 0), ("B", 0, 1)]
    assert [(r["key"], r["pnl"]) for r in doc["realStrategies"]] == [("a", 40.0)] and doc["real"]["closed"] == 1
    assert doc["headline"].startswith("2 closed paper trades, 1 real")
    assert rp.build(paper, [], date(2026, 10, 21))["real"] is None
