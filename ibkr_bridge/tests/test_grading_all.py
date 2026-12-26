"""The report card grades every call against SPY, and says when it can't."""
import json
from datetime import date

import pytest

from ibkr_bridge import dailybars, grading, trust


def reviews(state, **verdicts):
    (state / "ai").mkdir()
    (state / "ai" / "reviews.json").write_text(json.dumps(
        {s: dict(symbol=s, verdict=v, at="2026-11-02T10:00") for s, v in verdicts.items()}))


def closes(end):
    """15 sessions from 2 November that go from 100 to `end`."""
    days = [d for d in range(2, 21) if date(2026, 11, d).weekday() < 5]
    return {f"2026-11-{d:02d}": 100 + (end - 100) * i / (len(days) - 1) for i, d in enumerate(days)}


def test_every_symbol_is_priced_once_together_with_spy(tmp_path, monkeypatch):
    names = [f"A{chr(65 + i // 26)}{chr(65 + i % 26)}" for i in range(140)]
    reviews(tmp_path, **{s: "ok" for s in names})
    asked = []
    monkeypatch.setattr(dailybars, "closes", lambda state, symbols, day: asked.append(symbols) or {
        s: closes(100 if s == "SPY" else 110) for s in symbols})
    out = grading.grade_claude(tmp_path, date(2026, 12, 1))
    assert asked == [sorted([*names, "SPY"])] and out["byVerdict"]["ok"]["n"] == 140


@pytest.mark.parametrize("verdict, end, right", [("ok", 110, True), ("ok", 90, False), ("skip", 90, True),
                                                 ("skip", 110, False), ("fix", 90, True)])
def test_a_verdict_is_right_when_the_stock_did_what_it_said(tmp_path, verdict, end, right):
    reviews(tmp_path, KO=verdict)
    out = grading.grade_claude(tmp_path, date(2026, 12, 1), closes_of=lambda s: closes(100 if s == "SPY" else end))
    assert [r["right"] for r in out["recent"]] == [right]


def test_no_spy_is_said_not_hidden(tmp_path):
    reviews(tmp_path, KO="ok")
    out = grading.grade_claude(tmp_path, date(2026, 12, 1), closes_of=lambda s: {})
    assert "no S&P prices" in out["line"]


def g(n, side, ex):
    return [dict(symbol=f"S{i}", side=side, role="review", excess=ex, right=(ex > 0) == (side == "long")) for i in range(n)]


def test_an_ok_is_worth_the_gap_between_approved_and_refused_names():
    s = trust.summarize(g(40, "long", -0.02) + g(40, "avoid", -0.03))
    assert s["separation"] == 0.01 and "+1.0% against the names you refused" in s["line"]
    assert "carried no information" in s["line"] and "no real difference" in grading.separation_text(s)
    better = trust.summarize(g(40, "long", 0.03) + g(40, "avoid", -0.03))
    assert better["separation"] == 0.06 and "no information" not in better["line"]
    worse = trust.summarize(g(40, "long", -0.05) + g(40, "avoid", -0.01))
    assert worse["separation"] == -0.04 and "REFUSED names did better" in grading.separation_text(worse)
    assert "separation" not in trust.summarize(g(40, "long", -0.02) + g(5, "avoid", -0.05))      # too few refused
