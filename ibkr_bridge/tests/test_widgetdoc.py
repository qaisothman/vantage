"""The Lock Screen widget says what to DO, not just numbers."""
from datetime import datetime

from ibkr_bridge import widgetdoc as wd
from ibkr_bridge.store import ET


def test_action_priority():
    sess = {"open": False, "label": "Closed until Mon"}
    a = wd.action([{"key": "gateway", "what": "IB Gateway (real) down"}], [{"symbol": "MSFT"}], [], sess)
    assert a["title"] == "IBKR is logged out" and a["link"] == "login" and "Log in" in a["detail"]   # any day: tap to log in
    a = wd.action([], [{"symbol": "MSFT"}, {"symbol": "MSFT"}, {"symbol": "KO"}], [], sess)
    assert a["title"] == "3 orders need you" and a["detail"] == "MSFT KO" and a["link"] == "orders"
    a = wd.action([], [], [{"symbol": "MSFT", "dist": 0.009, "stop": 396, "last": 400}], sess)
    assert "MSFT 0.9% above its stop" == a["title"]
    a = wd.action([{"key": "stream", "what": "quotes stale"}], [], [], sess)
    assert a["title"] == "All set" and a["tone"] == "green"


def test_session_line_weekend():
    s = wd.session_line(datetime(2026, 11, 7, 17, 0, tzinfo=ET))         # Saturday
    assert not s["open"] and s["label"] == "Closed until Mon" and s["opensAt"].startswith("2026-11-09T09:30")


def test_results_split_system_and_own():
    daily = [dict(d="2026-11-02", system=0, asked=0, app=133, n=dict(system=0, asked=0, app=1),
                  wins=dict(system=0, asked=0, app=1)),
             dict(d="2026-11-03", system=-74, asked=0, app=0, n=dict(system=1, asked=0, app=0),
                  wins=dict(system=0, asked=0, app=0)),
             dict(d="2026-11-04", system=30, asked=-20, app=0, n=dict(system=1, asked=1, app=0),
                  wins=dict(system=1, asked=0, app=0)),
             dict(d="2026-09-02", system=0, asked=0, app=500, n=dict(system=0, asked=0, app=1),
                  wins=dict(system=0, asked=0, app=1))]
    r = wd.results(daily, "2026-10-08", spy_pct=-0.02, net_liq=50_000)
    assert r["system"] == {"n": 2, "wins": 1, "pnl": -44} and r["own"] == {"n": 2, "wins": 1, "pnl": 113}
    assert "system −$44" in r["line"] and "yours +$113" in r["line"] and "SPY -2.0%" in r["line"]


def test_login_request_once_per_10_min(tmp_path):
    from ibkr_bridge import health
    m = health.request_login(tmp_path)
    assert "Logging in" in m and (tmp_path / health.LOGIN_FILE).exists()
    assert "Already logging in" in health.request_login(tmp_path)
