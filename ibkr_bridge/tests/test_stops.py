"""One stop policy: the distance follows the stock's daily range, and a resting stop only moves up."""
import pytest

from ibkr_bridge import stops


def test_a_new_stop_is_the_strategys_number_of_daily_ranges_under_the_entry():
    s = stops.swing("CAT", 100.0, 2.0)
    assert s["stop"] == s["disaster"] == 100.0 - stops.RANGES * 2.0
    assert "2.0 daily ranges" in s["basis"] and s["riskPct"] == 0.04


def test_the_widest_stop_is_capped():
    s = stops.swing("CAT", 100.0, 20.0)
    assert s["stop"] == 85.0 and "capped at 15%" in s["basis"]


@pytest.mark.parametrize("risk,entry,stop,cap,shares", [
    (500, 100, 96, None, 125), (500, 100, 90, None, 50), (500, 100, 96, 5_000, 50),
    (500, 100, 100, None, 0), (0, 100, 96, None, 0)])
def test_the_size_is_the_risk_over_the_distance(risk, entry, stop, cap, shares):
    assert stops.size(risk, entry, stop, cap) == shares


def test_the_order_card_block():
    m = stops.meta(stops.swing("CAT", 100.0, 2.0))
    assert set(m) == {"stop", "disaster", "basis", "mult", "atrPct", "riskPct", "rule"}
    assert stops.from_intent(dict(limit=100, stop=95))["riskPct"] == 0.05 and stops.from_intent({}) is None


def test_the_average_range_and_beta():
    h, l, c = [101.0] * 30, [99.0] * 30, [100.0] * 30
    assert stops.atr(h, l, c) == pytest.approx(2.0) and stops.atr(h[:1], l[:1], c[:1]) is None
    spy = [100 * 1.01 ** (i % 2) for i in range(80)]
    assert stops.beta([100 + 2 * (x - 100) for x in spy], spy) == pytest.approx(2.0, abs=0.05)


# ------------------------------------------------------------------ positions already held ($100,000, 1% = $1,000)
def held(avg, last, qty, day_range, **kw):
    return stops.position_stop("CAT", avg, last, qty, 100_000, day_range, **kw)


def test_the_tighter_of_the_percentage_and_the_dollar_budget_wins():
    few = held(100, 100, 10, 3.0)
    assert few["stop"] == 91.0 and few["action"] == "tighten"                    # 3 daily ranges of 3%
    many = held(100, 100, 200, 3.0)
    assert many["stop"] == 95.0 and "1% of the account" in many["why"]           # $1,000 over 200 shares


def test_a_winner_trails_and_a_loser_past_its_line_is_sold():
    assert held(100, 140, 10, 3.0)["stop"] == 134.0
    assert held(100, 80, 10, 3.0)["action"] == "sell"


def test_a_position_too_big_for_its_daily_range_is_trimmed_not_stopped_by_noise():
    r = held(100, 100, 1_000, 3.0)                                               # the budget line is $1 away
    assert r["action"] == "trim" and r["stop"] == 97.0 and r["trimTo"] == 333


def test_a_resting_stop_is_never_lowered():
    r = held(100, 100, 10, 3.0, current=98.5)
    assert r["stop"] == 98.5 and r["action"] == "ok"


def test_a_bought_option_risks_at_most_half_its_premium():
    r = held(4.0, 3.5, 2, None, kind="option")
    assert r["stop"] == 2.0 and r["lossUsd"] == 400.0
    assert held(4.0, 1.5, 2, None, kind="option")["action"] == "sell"
