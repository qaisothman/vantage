"""Total money at risk across every trade at once."""
import json
from datetime import datetime, timezone

from ibkr_bridge import heat

NOW = datetime(2026, 11, 3, 15, 0, tzinfo=timezone.utc)


class FakeStore:
    def __init__(self, rows):
        self.rows = rows

    def list(self, statuses=None, limit=500):
        return [r for r in self.rows if statuses is None or r["status"] in statuses]


def snap(nl=20000):
    return {"accounts": [{"netLiq": nl}], "all_positions": [
        {"symbol": "AAA", "sec_type": "STK", "qty": 10, "avg_cost": 100, "market_price": 100},
        {"symbol": "BBB", "sec_type": "STK", "qty": 10, "avg_cost": 50, "market_price": 50},       # no stop
        {"symbol": "BND", "sec_type": "STK", "qty": 100, "avg_cost": 100, "market_price": 100},   # long-term fund
        {"symbol": "XYZ", "sec_type": "OPT", "qty": 2, "avg_cost": 1.0, "market_price": 1.0, "expiry": "20261218",
         "strike": 50, "right": "C"},
        {"symbol": "IWM", "sec_type": "OPT", "qty": 2, "avg_cost": 0.5, "market_price": 0.5, "expiry": "20261127",
         "strike": 200, "right": "P"},                                                              # hedge
    ], "open_orders": [{"symbol": "AAA", "sec_type": "STK", "action": "SELL", "type": "STP LMT", "stop": 90}]}


def prop(status, **it):
    base = dict(account="live", purpose="sleeve", type="stock_buy")
    return dict(id=it.pop("id", "p"), status=status, created_at=NOW.isoformat(), intent={**base, **it})


def test_compute_adds_everything(tmp_path):
    store = FakeStore([prop("submitted", symbol="CCC", qty=10, limit=40, stop=36),     # working: $40
                       prop("proposed", symbol="DDD", qty=4, limit=100, stop=90),     # waiting: $40
                       prop("proposed", symbol="VTI", qty=5, limit=190, stop=0, purpose="core")])  # not counted
    h = heat.compute(tmp_path, store, NOW, snap=snap(), px={"AAA": 100, "BBB": 50, "XYZ 20261218 50C": 1.0,
                                                             "IWM 20261127 200P": 0.5})
    # AAA (100-90)*10 = 100 ; BBB no stop 15% of 500 = 75 ; XYZ calls 2*100*1.0 = 200
    assert h["held"] == 375
    assert h["working"] == 40 and h["waiting"] == 40
    assert h["total"] == 455 and abs(h["totalPct"] - 455 / 20000) < 1e-4
    assert h["hedges"] == 100 and h["coreValue"] == 10000           # a long-term fund isn't heat
    assert h["unprotected"] == ["BBB"]
    assert h["gap"] > h["total"]
    assert "If every stop hits" in h["headline"]


def test_a_big_trade_keeps_its_size(tmp_path):
    """Total risk is information: it never cuts or refuses an order."""
    px = {"AAA": 100, "BBB": 50, "XYZ 20261218 50C": 1.0}
    working = FakeStore([prop("submitted", symbol="DDD", qty=40, limit=100, stop=90)])  # $400 working
    s = snap(10000)                                     # 375 held + 400 working before this trade
    big = dict(account="live", purpose="sleeve", type="stock_buy", symbol="EEE", qty=100, limit=50, stop=45)  # $500
    out = heat.annotate(big, tmp_path, working, NOW, snap=s, px=px)
    assert out["qty"] == 100 and "Size cut" not in str(out.get("rationale") or "")
    h = out["meta"]["heat"]
    assert h["beforeUsd"] == 775 and h["thisUsd"] == 500 and h["afterUsd"] == 775 + 500
    assert abs(h["afterPct"] - 0.1275) < 1e-4


def test_exits_hedges_and_long_term_funds_add_no_risk():
    for it in (dict(account="live", type="stock_sell", symbol="AAA", qty=1, limit=1),
               dict(account="live", type="option_buy", symbol="SPY", right="P", qty=1, limit=1, meta={"hedge": True}),
               dict(account="live", type="stock_buy", purpose="core", symbol="VTI", qty=1, limit=1, stop=0),
               dict(account="paper", type="stock_buy", symbol="AAA", qty=1, limit=10, stop=9)):
        assert not heat.applies(it)


def test_publish_writes_file(tmp_path):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({"accounts": [{"netLiq": 1000}], "all_positions": []}))
    h = heat.publish(tmp_path, FakeStore([]))
    assert json.loads((tmp_path / "heat.json").read_text())["total"] == 0 and "room" not in h


def test_protect_waits_longer_after_each_failure():
    from datetime import timedelta
    from ibkr_bridge.service import _protect_backoff
    f = [{"ts": (NOW - timedelta(minutes=5)).isoformat()}]
    assert _protect_backoff(f, NOW) is True                    # 1 failure -> wait 10 min
    assert _protect_backoff(f, NOW + timedelta(minutes=6)) is False
    f3 = f * 3
    assert _protect_backoff(f3, NOW + timedelta(minutes=20)) is True   # 3 failures -> 30 min
    assert _protect_backoff([], NOW) is False


def test_a_huge_total_never_cuts_holds_or_refuses_an_order_through_the_bridge(tmp_path, monkeypatch):
    """The whole order path, not only heat.py: the system's own buy keeps its size and goes out without an
    over-limit mark, and an automatic approval meets no total-risk rule."""
    from ibkr_bridge import autojudge
    from ibkr_bridge.tests.test_accounts import NOW as T, PLAN, setup
    b, _ = setup(tmp_path)
    big = dict(asOf=T.isoformat(), netLiq=10000.0, total=5000.0, totalPct=0.5, gap=6000.0, gapPct=0.6,
               held=5000.0, working=0.0, waiting=0.0, adding=0.0, hedges=0.0, coreValue=0.0, coreFall=0.0,
               rows=[], notes=[], unprotected=[], headline="x")
    monkeypatch.setattr(heat, "compute", lambda *a, **k: big)              # 50% of the account if every stop hit
    p = b.propose(PLAN, now=T)
    assert p["status"] == "proposed" and int(p["intent"]["qty"]) == int(PLAN["qty"])
    m = p["intent"]["meta"]
    assert m["heat"]["beforePct"] == 0.5 and not m.get("over_limit")
    assert not any("every stop hit" in str(x) for x in (p.get("violations") or []))
    monkeypatch.setattr(autojudge, "gate", lambda *a, **k: (True, "Claude ok"))
    r = b.approve(p["id"], lambda *_: True, now=T, by="Owner")          # every new buy is the owner's call
    assert r["status"] == "submitted" and not b.store.events_for(p["id"], "override")
