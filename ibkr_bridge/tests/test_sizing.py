"""The engine sizes an order that the owner asks for: the stop from the daily range, the risk from the strategy."""
import json

import pytest

from ibkr_bridge import sizing
from ibkr_bridge.config import LiveConfig
from ibkr_bridge.strategy.rules import RISK_SHARE


def bars(price, day_range, n=60):
    return dict(h=[price * (1 + day_range / 2)] * n, l=[price * (1 - day_range / 2)] * n, c=[price] * n)


def ladder(state, limits, day_range=0.03, net_liq=100_000, **kw):
    return sizing.ladder(state, "CAT", limits, net_liq=net_liq, bars=bars(100, day_range), live_cfg=LiveConfig(),
                         **{"factor": 1.0, **kw})


@pytest.mark.parametrize("total,bids,want", [(10, 3, [3, 3, 4]), (5, 2, [2, 3]), (6, 3, [2, 2, 2]), (3, 1, [3])])
def test_bids_share_the_size_evenly(total, bids, want):
    assert sizing.split(total, bids) == want


def test_a_stock_that_moves_more_gets_a_wider_stop_and_fewer_shares(tmp_path):
    calm, wild = ladder(tmp_path, [100.0], 0.02), ladder(tmp_path, [100.0], 0.05)
    assert calm["stop"] == 96.0 and wild["stop"] == 90.0
    assert calm["total"] == 125 and wild["total"] == 50                # both lose $500 at the stop
    assert calm["riskUsd"] == wild["riskUsd"] == 100_000 * RISK_SHARE


def test_claudes_stop_idea_never_moves_the_engines_stop(tmp_path):
    r = ladder(tmp_path, [100.0], stop_hint=99.0)
    assert r["stop"] == 94.0 and "99.00 not used" in r["why"]


def test_low_conviction_and_a_sell_off_each_halve_the_risk(tmp_path):
    full = ladder(tmp_path, [100.0])["riskUsd"]
    assert ladder(tmp_path, [100.0], conviction_hint="low")["riskUsd"] == full / 2
    assert ladder(tmp_path, [100.0], factor=0.5, conviction_hint="low")["riskUsd"] == full / 4
    assert ladder(tmp_path, [100.0], conviction_hint="high")["riskUsd"] == full          # Claude can only lower it


def test_a_recent_skip_by_claude_halves_the_risk(tmp_path):
    from datetime import datetime, timezone
    (tmp_path / "ai").mkdir()
    (tmp_path / "ai" / "reviews.json").write_text(json.dumps(
        {"x": dict(symbol="CAT", verdict="skip", at=datetime.now(timezone.utc).isoformat())}))
    assert ladder(tmp_path, [100.0])["riskUsd"] == 250


def test_a_name_never_passes_its_share_of_the_account(tmp_path):
    r = ladder(tmp_path, [100.0], 0.005)                               # a tight stop would buy $50,000 of it
    assert r["total"] * 100.0 == 100_000 * LiveConfig().name_max_pct


def test_too_few_shares_for_every_bid_keep_the_top_bids(tmp_path):
    r = ladder(tmp_path, [100.0, 98.0, 96.0], net_liq=4_000)
    assert r["total"] == 2 and r["qtys"] == [1, 1, 0]


def test_no_account_value_is_an_error_not_a_guess(tmp_path):
    assert "account value" in sizing.ladder(tmp_path, "CAT", [100.0], bars=bars(100, 0.03))["error"]


def test_the_order_takes_the_engines_size_and_stop(tmp_path, monkeypatch):
    from ibkr_bridge import ai
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({"account": {"net_liq": 100_000}}))
    monkeypatch.setattr(sizing, "daily_bars", lambda s, period="6mo": bars(100, 0.03))
    monkeypatch.setattr(ai, "quotes", lambda syms: {s: {"last": 102.0} for s in syms})
    made = []

    class B:
        cfg = None

        def propose(self, it, now=None):
            made.append(it)
            return {"status": "proposed", "intent": it}
    ai.place_orders(B(), [dict(action="buy", symbol="CAT", qty=10, limit=100, stop=99, tif="GTC"),
                          dict(action="buy", symbol="CAT", qty=10, limit=98, stop=99, tif="GTC")], "prepare", tmp_path)
    assert len(made) == 2 and all(m["stop"] < 95 for m in made)
    assert sum(m["qty"] for m in made) == made[0]["meta"]["sized"]["total"] != 20
    assert "Sized by the engine" in made[0]["rationale"] and made[0]["meta"]["asked"]
