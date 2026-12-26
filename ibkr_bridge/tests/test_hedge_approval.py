"""A hedge is a protection order: standing approval covers it, and Claude checks it before it is placed."""
from ibkr_bridge import autojudge, standing
from ibkr_bridge.config import StandingConfig
from ibkr_bridge.tests.test_control import NOW, bridge

HEDGE = dict(type="option_buy", symbol="SPY", qty=2, limit=0.5, right="P", strike=600, expiry="20261120", account="live",
             meta={"hedge": True, "strategy": "hedge"})


def test_a_hedge_waits_when_claude_says_no(tmp_path, monkeypatch):
    b, _, live = bridge(tmp_path, live_positions=[])
    b.cfg.standing = StandingConfig(exits=True)
    p = b.store.add(HEDGE, [], NOW)
    assert standing.usd(HEDGE) == 100.0 and standing.check(b.cfg, b.store, p, NOW) == ("exits", None)
    asked = []
    monkeypatch.setattr(autojudge, "judge", lambda cfg, store, p, now:
                        asked.append(p["id"]) or (False, "no need", "Claude", True))
    b.autopilot(NOW)
    assert asked == [p["id"]] and b.store.get(p["id"])["status"] == "proposed" and not live.orders
