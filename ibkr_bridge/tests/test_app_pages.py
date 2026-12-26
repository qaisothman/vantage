"""App pages: activity 'who', results curve, push holding action."""
import json
from datetime import date

from ibkr_bridge import activity, resultscurve
from ibkr_bridge.remote import holding_action


def test_who_from():
    assert activity.who_from("confirmed by standing approval (exits) · checked by Claude: fine") == \
        "Autopilot (exits & stops) · Claude checked"
    assert activity.who_from("approved by Owner in the app") == "You (your tap)"
    assert activity.who_from("confirmed by standing approval (claude) · decided by Claude (crash protocol)") == \
        "Claude decided · autopilot sent it"


def test_curve_cumulates_and_compares_spy():
    daily = [dict(d="2026-11-02", system=0, asked=0, app=0),
             dict(d="2026-11-03", system=10, asked=0, app=0),
             dict(d="2026-11-04", system=0, asked=-1, app=-3)]
    spy = {"2026-11-02": 100.0, "2026-11-03": 101.0, "2026-11-04": 99.0}
    c = resultscurve.curve(daily, dict(system=5, asked=0, app=0), spy, 10000.0, date(2026, 11, 4))
    assert [p["d"] for p in c["points"]] == ["2026-11-02", "2026-11-03", "2026-11-04"]
    assert c["points"][1]["system"] == 10 and c["points"][1]["spy"] == 100.0
    last = c["points"][-1]
    assert last["system"] == 15 and last["yours"] == -4 and last["total"] == 11 and last["spy"] == -100.0
    assert "ahead" in c["line"]


def test_holding_action(tmp_path):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(
        {"all_positions": [{"symbol": "CAT", "qty": 2, "sec_type": "STK"}, {"symbol": "SPY", "qty": 1, "sec_type": "OPT"}]}))
    assert holding_action(tmp_path, "CAT") == {"category": "HOLDING", "symbol": "CAT", "qty": 2}
    assert holding_action(tmp_path, "SPY") is None
    assert holding_action(tmp_path, "MARKET") is None
