"""Market status: the strategy's filter on daily closes, and today's prices on top of it."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from ibkr_bridge import regime as rg

ET = ZoneInfo("America/New_York")
NOON = datetime(2026, 11, 17, 12, 0, tzinfo=ET)
TODAY = "2026-11-17"


def judged(last: float, days: int = 260) -> dict:
    close = [100.0] * (days - 1) + [last]
    return rg.assess(close, close, close)


def today(change, vix=16.0, vix_change=0.0, prev=None, **kw) -> dict:
    return rg.overlay(judged(101.0), prev, TODAY, change, vix, vix_change, **kw)


def test_the_filter_of_the_strategy_decides_go_or_wait():
    assert judged(101.0)["state"] == "GO" and judged(99.0)["state"] == "WAIT"
    assert "200-day average" in judged(99.0)["why"][0]


def test_too_little_history_counts_as_no():
    r = judged(101.0, days=150)
    assert r["state"] == "WAIT" and "too little history" in r["why"][0]


@pytest.mark.parametrize("kw,state", [
    (dict(change=-0.005), "GO"), (dict(change=-0.02), "SELLOFF"), (dict(change=-0.005, vix_change=0.25), "SELLOFF"),
    (dict(change=-0.04), "CRASH"), (dict(change=0.0, vix=41.0), "CRASH"),
    (dict(change=0.0, overnight="severe"), "CRASH"), (dict(change=0.0, overnight="shock", session=False), "SELLOFF"),
    (dict(change=0.0, overnight="shock"), "GO")])
def test_todays_prices_overrule_the_daily_status(kw, state):
    assert today(**kw)["state"] == state


def test_a_sell_off_lasts_until_the_day_is_repaired_and_a_crash_all_day():
    fell = today(-0.025)
    assert today(-0.012, prev=fell)["state"] == "SELLOFF" and today(-0.005, prev=fell)["state"] == "GO"
    assert today(0.01, prev=today(-0.05))["state"] == "CRASH"
    assert today(0.01, prev={**today(-0.05), "overlayDay": "2026-11-16"})["state"] == "GO"


def test_yesterdays_crash_falls_back_to_the_daily_status(tmp_path):
    rg.save(tmp_path, today(-0.05))
    assert rg.load(tmp_path, NOON)["state"] == "CRASH"
    later = rg.load(tmp_path, NOON.replace(day=18))
    assert later["state"] == "GO" and later["staleOverlay"] == "CRASH"


def test_a_change_is_reported_once():
    first, changed = rg.step(None, judged(101.0))
    assert changed
    assert not rg.step({**first, "since": "x"}, judged(102.0))[1]
    rec, changed = rg.step({**first, "since": "x"}, judged(99.0))
    assert changed and rec["previous"] == "GO" and rec["since"] is None


# ------------------------------------------------------------------ what it holds back
def order(kind="stock_buy", **meta) -> dict:
    return dict(type=kind, symbol="CAT", account="live", purpose="sleeve", right=meta.pop("right", None),
                meta={"strategy": "claude", **meta})


@pytest.fixture
def waiting(tmp_path):
    rg.save(tmp_path, judged(99.0))
    return tmp_path


def test_wait_holds_the_systems_own_new_buys(waiting):
    assert "market status is WAIT" in rg.violation(waiting, order())
    assert "WAIT" in rg.violation(waiting, order("option_buy", right="C"))


@pytest.mark.parametrize("intent", [
    order("stock_sell"), order("stock_stop"), order(hedge=True), order("option_buy", right="P"),
    order(asked=True), order(claude_decided=True), {**order(), "account": None}])
def test_wait_never_holds_exits_hedges_or_the_owners_own_orders(waiting, intent):
    assert rg.violation(waiting, intent) is None


def test_go_and_a_sell_off_let_a_buy_through_at_their_size(tmp_path):
    now = datetime.now(ET).date().isoformat()
    for state, size in (("GO", 1.0), ("SELLOFF", 0.5)):
        rg.save(tmp_path, dict(state=state, overlayDay=now, base="GO"))
        assert rg.violation(tmp_path, order()) is None and rg.size_factor(tmp_path) == size


def test_a_damaged_status_file_is_an_error_not_a_go(tmp_path):
    rg.save(tmp_path, judged(101.0))
    (tmp_path / "pulse" / "regime.json").write_text("{")
    with pytest.raises(Exception):
        rg.violation(tmp_path, order())
