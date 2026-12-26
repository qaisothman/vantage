"""Stop audit: real positions get stops by size + volatility; tighter only; proposals wait for a tap."""
import json
from types import SimpleNamespace as NS

from ibkr_bridge import stopaudit, swingdesk


class Store:
    def __init__(self):
        self.ps = []

    def list(self, statuses=None, limit=100):
        return [p for p in self.ps if not statuses or p["status"] in statuses]


class Bridge:
    def __init__(self, tmp):
        self.cfg = NS(state_path=tmp, live=NS(account="U1"))
        self.store = Store()
        self.made, self.rejected = [], []

    def _with_broker(self, ro, fn, live=False, account=None):
        return fn(NS(open_orders=lambda: [dict(symbol="CAT", action="SELL", type="STP", stop=70.0),
                                          dict(symbol="LIN", action="SELL", type="STP", stop=97.0)]))

    def propose(self, it, now=None):
        p = {"id": f"p{len(self.made)}", "status": "proposed", "intent": it}
        self.made.append(it)
        return p

    def reject(self, pid, why, now=None):
        self.rejected.append(pid)


def bars(px, atr_pct, n=60):
    c = [px] * n
    return dict(h=[x * (1 + atr_pct / 2) for x in c], l=[x * (1 - atr_pct / 2) for x in c], c=c)


def test_audit_tightens_wide_stop_and_keeps_good_one(tmp_path):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({
        "account": {"net_liq": 50_000},
        "all_positions": [
            dict(symbol="CAT", sec_type="STK", qty=10, avg_cost=100.0, market_price=95.0, account="U1"),
            dict(symbol="LIN", sec_type="STK", qty=10, avg_cost=100.0, market_price=100.0, account="U1"),
            dict(symbol="SPY", sec_type="OPT", qty=1, avg_cost=1.0, market_price=1.0, expiry="20200101",
                 strike=600, right="C", account="U1")]}))
    b = Bridge(tmp_path)
    q = lambda syms: {"CAT": {"last": 95.0}, "LIN": {"last": 100.0}}
    d = stopaudit.run(b, None, quote=q, bars_fn=lambda s: {"CAT": bars(95.0, 0.06), "LIN": bars(100.0, 0.02)})
    rows = {r["symbol"]: r for r in d["rows"]}
    assert "SPY" not in str(list(rows))                           # expired option ignored
    assert rows["CAT"]["action"] == "tighten" and rows["CAT"]["stop"] > 70
    assert rows["LIN"]["action"] == "ok"                          # 97 is already tighter than the 6% line (94)
    assert len(b.made) == 1 and b.made[0]["type"] == "stock_stop" and b.made[0]["symbol"] == "CAT"
    assert b.made[0]["qty"] == 10 and "STOP CHECK CAT" in b.made[0]["rationale"]


def test_long_term_funds_and_swing_desk_shares_are_left_alone(tmp_path, monkeypatch):
    """No stop for a long-term fund, and none for shares whose exits a swing-desk plan runs."""
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({
        "account": {"net_liq": 50_000},
        "all_positions": [dict(symbol=s, sec_type="STK", qty=10, avg_cost=100.0, market_price=95.0, account="U1")
                          for s in ("VTI", "HD", "CAT")]}))
    b = Bridge(tmp_path)
    monkeypatch.setattr(swingdesk, "own_symbols", lambda store: {"HD"})
    d = stopaudit.run(b, None, quote=lambda syms: {s: {"last": 95.0} for s in syms},
                      bars_fn=lambda syms: {s: bars(95.0, 0.06) for s in syms})
    assert [r["symbol"] for r in d["rows"]] == ["CAT"] and [m["symbol"] for m in b.made] == ["CAT"]


def test_a_working_buys_stop_is_moved_up_to_the_widest_stop_allowed(tmp_path, monkeypatch):
    from ibkr_bridge import autojudge
    monkeypatch.setattr(autojudge, "judge_adjust", lambda *a, **k: (True, "ok"))
    b = Bridge(tmp_path)
    moved = []
    b._with_broker = lambda ro, fn, live=False, account=None: fn(
        NS(adjust_stop=lambda pid, price=None: moved.append((pid, price)) or 1))
    b.store.set_intent = lambda pid, it, now=None: None
    b.store.ps = [dict(id="wide", status="submitted", intent=dict(type="stock_buy", symbol="CAT", account="live", qty=10,
                                                                   limit=100.0, stop=70.0)),
                  dict(id="fine", status="submitted", intent=dict(type="stock_buy", symbol="HD", account="live", qty=10,
                                                                   limit=100.0, stop=90.0))]
    stopaudit.tighten_working(b, log=lambda m: None)
    assert moved == [("wide", 85.0)]


def test_fraction_of_a_share_gets_no_stop_order_and_keeps_the_waiting_one(tmp_path):
    """Less than one share makes no 'stop for 0 shares' order and does not replace a waiting stop proposal."""
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({
        "account": {"net_liq": 50_000},
        "all_positions": [dict(symbol="CAT", sec_type="STK", qty=0.5, avg_cost=100.0, market_price=95.0,
                               account="U1")]}))
    b = Bridge(tmp_path)
    b.store.ps.append(dict(id="w1", status="proposed", intent=dict(type="stock_stop", symbol="CAT", qty=1,
                                                                    account="live")))
    q = lambda syms: {"CAT": {"last": 95.0}}
    d = stopaudit.run(b, None, quote=q, bars_fn=lambda s: {"CAT": bars(95.0, 0.06)})
    assert b.made == [] and b.rejected == []
    assert any("whole shares" in n for n in d["notes"])
