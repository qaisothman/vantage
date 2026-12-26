"""The indicators board: one percentile rule for every row, and a push when a row turns extreme."""
from datetime import datetime
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from ibkr_bridge import indicators as ind
from ibkr_bridge.store import ET

NOW = datetime(2026, 10, 23, 9, 15, tzinfo=ET)


def prices(vix_today: float, n=600):
    """A flat, slightly noisy market; the VIX counts up from 10 to 20 and ends at `vix_today`."""
    rng = np.random.default_rng(1)
    idx = pd.bdate_range("2024-01-01", periods=n)
    d = pd.DataFrame({t: 100 + rng.normal(0, 1, n) for t in ind.TICKERS}, index=idx)
    d["^VIX"] = np.r_[np.linspace(10, 20, n - 1), vix_today]
    return d


class Remote:
    def __init__(self):
        self.docs, self.alerts = {}, []

    def publish(self, kind, doc):
        self.docs[kind] = doc

    def alert(self, title, *a, **k):
        self.alerts.append(title)


@pytest.mark.parametrize("pct,zone,tone", [
    (0.0, "calm", "normal"), (0.19, "calm", "normal"), (0.2, "normal", "normal"), (0.79, "normal", "normal"),
    (0.8, "warning", "warn"), (0.94, "warning", "warn"), (0.95, "extreme", "danger"), (1.0, "extreme", "danger")])
def test_the_zone_is_the_percentile_counted_from_the_calm_end(pct, zone, tone):
    assert ind.zone_of(pct, ind.HIGH) == (zone, tone)


def test_a_measure_that_is_stressed_when_low_is_counted_from_the_other_end():
    assert ind.zone_of(0.01, ind.LOW) == ind.TOP_ZONE and ind.zone_of(0.99, ind.LOW)[0] == "calm"


def test_a_row_compares_today_with_its_own_past():
    s = pd.Series(range(100), index=pd.bdate_range("2025-01-01", periods=100))
    r = ind.row("k", "Name", "Trend", s, "%", ind.HIGH, "What it is.")
    assert r["pct"] == 1.0 and r["zone"] == "extreme" and r["says"] == "Higher than 100% of the values since 2025."
    assert ind.row("k", "Name", "Trend", s[:ind.MIN_POINTS - 1], "%", ind.HIGH, "") is None


def test_the_board_is_saved_and_published(tmp_path):
    rem = Remote()
    d = ind.run(SimpleNamespace(state_path=tmp_path), rem, now=NOW, fetch=lambda: prices(25.0), log=lambda *_: None)
    assert {r["key"] for r in d["rows"]} == {m[0] for m in ind.MEASURES} and rem.docs["indicators"] == d
    vix = next(r for r in d["rows"] if r["key"] == "vix")
    assert vix["value"] == 25.0 and vix["zone"] == "extreme" and "VIX (extreme)" in d["headline"]
    assert {r["group"] for r in d["rows"]} <= set(d["groups"])


def test_entering_the_extreme_zone_is_pushed_once(tmp_path):
    rem, cfg = Remote(), SimpleNamespace(state_path=tmp_path)

    def run(vix):
        ind.run(cfg, rem, now=NOW, fetch=lambda: prices(vix), log=lambda *_: None)
        return [t for t in rem.alerts if t.startswith("VIX:")]
    assert run(25.0) == []                                 # the first run knows no earlier zone
    assert run(15.0) == [] and run(25.0) == ["VIX: extreme"] and run(26.0) == ["VIX: extreme"]


def test_claude_reads_the_rows_outside_their_usual_range():
    def r(name, zone, tone):
        return dict(name=name, zone=zone, tone=tone, value=1.5, unit="x", says="Higher than 90% of the values since 2016.")
    lines = ind.lines_of([r("A", "normal", "normal"), r("B", "warning", "warn"), r("C", "extreme", "danger")], 8)
    assert lines == ["2 of 3 measures are outside their usual range.",
                     "C: 1.5x, extreme. Higher than 90% of the values since 2016.",
                     "B: 1.5x, warning. Higher than 90% of the values since 2016."]
    assert ind.lines_of([], 8) == []


def test_a_first_run_without_a_board_gives_claude_nothing(tmp_path):
    assert ind.summary_lines(tmp_path) == []
