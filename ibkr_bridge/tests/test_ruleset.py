"""One source of the rules (ruleset.py): the prompt carries the values the code enforces, and follows live changes."""
from dataclasses import replace

import pytest

from ibkr_bridge import corrisk, heat, optcap, risk, room, rules, ruleset, stops, sysctl
from ibkr_bridge.config import LiveConfig
from ibkr_bridge.strategy.rules import RISK_SHARE


class Cfg:
    def __init__(self, live):
        self.live = live


def test_the_prompt_states_the_values_of_the_code(tmp_path):
    lc = LiveConfig()
    t = ruleset.text(tmp_path, Cfg(lc))
    assert f"one trade can lose over {lc.max_risk_pct:.0%} of the account; one name over {lc.name_max_pct:.0%}" in t
    assert f"stocks that move together over {corrisk.GROUP_CAP:.0%}" in t
    assert f"a position under ${lc.min_buy_usd:,.0f}; more than {lc.max_holdings} names" in t
    assert f"an option bet over ${optcap.MAX_BET:,.0f}" in t and f"under {risk.MIN_BUY_DTE} days left" in t
    assert f"A trade risks {RISK_SHARE:.1%} of the account at its stop" in t
    assert "information, with no limit on it" in t and "A NEW POSITION IS THE OWNER'S CALL" in t


def test_the_stop_rules_come_from_the_stop_code(tmp_path):
    t = ruleset.text(tmp_path, Cfg(LiveConfig()))
    assert f"a new entry's stop is {stops.RANGES:g} average daily ranges under it, at most {stops.MAX_PCT:.0%}" in t
    assert f"at most {stops.HELD_RANGES:g} average daily ranges under the cost" in t
    assert f"never less than {stops.HELD_MIN:.0%} or more than {stops.HELD_MAX:.0%}" in t
    assert f"without a stop counts as a loss of {heat.NO_STOP_PCT:.0%}" in t
    assert f"in the first {room.BREATH_CLOSES} closes" in t
    assert "a stop only moves UP" in t


@pytest.mark.parametrize("change, line", [
    (dict(max_risk_pct=0.02), "one trade can lose over 2% of the account"),
    (dict(name_max_pct=0.10), "one name over 10%"),
    (dict(brake_drawdown=0.25), "the account 25% under its high"),
    (dict(max_holdings=5), "more than 5 names"),
    (dict(long_term_funds=["VTI"]), "the long-term funds (VTI) need no stop"),
])
def test_a_changed_setting_shows_up_in_the_prompt(tmp_path, change, line):
    assert line in ruleset.text(tmp_path, Cfg(replace(LiveConfig(), **change)))


def test_uncapped_puts_are_named_only_while_they_are_refused(tmp_path):
    assert "an uncapped sold put" in ruleset.text(tmp_path, Cfg(LiveConfig()))
    assert "an uncapped sold put" not in ruleset.text(tmp_path, Cfg(replace(LiveConfig(), capped_only=False)))


def test_the_weekly_limit_set_in_controls_is_the_one_in_the_prompt(tmp_path):
    sysctl.set_limit(tmp_path, "newNames", 2, by="claude (test)", why="test")
    assert "more than 2 new system positions a week" in ruleset.text(tmp_path, Cfg(LiveConfig()))


def test_the_owners_rules_ride_along(tmp_path):
    rules.add(tmp_path, "No new names in the last week of a quarter")
    t = ruleset.block(tmp_path, Cfg(LiveConfig()))
    assert "THE OWNER'S STANDING RULES" in t and "last week of a quarter" in t
    lim = ruleset.limits(tmp_path, Cfg(LiveConfig()))
    assert lim["warnings"]["riskPerTrade"] == LiveConfig().max_risk_pct and lim["by_owner"]["rules"]


def test_claudes_own_record_is_always_shown_once_there_is_one(tmp_path, monkeypatch):
    assert "YOUR GRADED RECORD" not in ruleset.text(tmp_path, Cfg(LiveConfig()))
    monkeypatch.setattr("ibkr_bridge.calib.block", lambda state: "YOUR GRADED RECORD: x")
    assert "YOUR GRADED RECORD" in ruleset.text(tmp_path, Cfg(LiveConfig()))
