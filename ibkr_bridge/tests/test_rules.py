"""The owner's standing rules and the settings that chat Claude can change."""
from ibkr_bridge import rules
from ibkr_bridge.broker import FakeBroker
from ibkr_bridge.models import AccountState, Position


def test_rules_saved_and_injected(tmp_path):
    r = rules.add(tmp_path, "Never buy oil stocks")
    assert r["id"] and rules.load(tmp_path)[0]["text"].startswith("Never")
    assert "THE OWNER'S STANDING RULES" in rules.block(tmp_path) and r["id"] in rules.block(tmp_path)
    assert rules.remove(tmp_path, r["id"]) and rules.block(tmp_path) == ""


def test_fake_option_stop_never_more_than_held():
    st = AccountState("U1", 20_000, 10_000, 10_000,
                      [Position("SPY", "OPT", 1, 500, 5.0, expiry="20261218", strike=600.0, right="C")])
    b = FakeBroker(st, live=True)
    ids = b.option_stop("SPY", "20261218", 600, "C", 3, 4.0, 3.8, "ostop-x")
    assert ids and b.orders["ostop-x"][0]["qty"] == 1
    try:
        b.option_stop("SPY", "20261218", 610, "C", 1, 4.0, 3.8, "ostop-y")
        raise AssertionError("should refuse an option not held")
    except RuntimeError:
        pass
