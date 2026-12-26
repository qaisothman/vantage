"""Fire drill: every emergency order is built and would be placed by the standing 'exits' rule."""
from types import SimpleNamespace as NS

from ibkr_bridge import drill
from ibkr_bridge.config import LiveConfig, StandingConfig


def test_drill_builds_all_paths_and_autopilot_covers_them(tmp_path):
    cfg = NS(live=LiveConfig(), standing=StandingConfig(exits=True), state_path=tmp_path)
    pos = [dict(symbol="TQQQ", sec_type="STK", qty=10, market_price=100, account="U1"),
           dict(symbol="CAT", sec_type="STK", qty=10, market_price=100, account="U1"),
           dict(symbol="MSFT", sec_type="OPT", qty=1, market_price=5.0, expiry="20261120", strike=100, right="C"),
           dict(symbol="BND", sec_type="STK", qty=50, market_price=100)]
    items = drill.build(pos, cfg)
    paths = sorted({p for p, _ in items})
    assert paths == ["crash", "earnings", "extended", "overnight", "shock"]
    assert all(drill.approval(cfg, None, it) == "exits" for _, it in items)
    assert not any(it["symbol"] == "BND" for _, it in items)
