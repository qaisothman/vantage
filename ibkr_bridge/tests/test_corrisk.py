"""Too much of one bet: names that move together share one cap; the bad-week loss is capped too."""
import random
from datetime import date, timedelta

from ibkr_bridge import corrisk


def _series():
    rnd = random.Random(7)
    d, out = date(2026, 4, 1), {"AAA": {}, "BBB": {}, "CCC": {}, "TQQQ": {}}
    px = {k: 100.0 for k in out}
    while len(out["AAA"]) < 120:
        d += timedelta(days=1)
        if d.weekday() >= 5:
            continue
        m = rnd.gauss(0, 0.02)
        rets = {"AAA": m, "BBB": 0.9 * m + rnd.gauss(0, 0.006), "CCC": rnd.gauss(0, 0.02), "TQQQ": rnd.gauss(0, 0.01)}
        for k in out:
            px[k] *= 1 + rets[k]
            out[k][d.isoformat()] = px[k]
    return out


CL = _series()
FETCH = lambda syms: {s: CL.get(s, {}) for s in syms}  # noqa: E731
SNAP = {"accounts": [{"netLiq": 10_000}],
        "all_positions": [dict(symbol="AAA", sec_type="STK", qty=40, market_price=100.0)]}


def _buy(sym, qty, limit=100.0):
    return dict(type="stock_buy", account="live", purpose="sleeve", symbol=sym, qty=qty, limit=limit, stop=90.0)


def test_linked_buy_is_cut_to_fit(tmp_path):
    out, refuse = corrisk.adjust(_buy("BBB", 20, CL["BBB"][max(CL["BBB"])]), tmp_path, SNAP, fetch=FETCH)
    c = out["meta"]["corr"]
    assert refuse is None and c["linked"][0]["symbol"] == "AAA" and c["linked"][0]["rho"] > 0.8
    assert out["qty"] < 20 and c["shrunkFrom"] == 20 and "move together" in out["rationale"]


def test_unrelated_buy_passes(tmp_path):
    out, refuse = corrisk.adjust(_buy("CCC", 20), tmp_path, SNAP, fetch=FETCH)
    assert refuse is None and out["qty"] == 20 and out["meta"]["corr"]["linked"] == []


def test_refused_when_almost_nothing_fits(tmp_path):
    snap = {**SNAP, "all_positions": [dict(symbol="AAA", sec_type="STK", qty=49, market_price=100.0)]}
    out, refuse = corrisk.adjust(_buy("BBB", 20, 100.0), tmp_path, snap, fetch=FETCH)
    assert refuse and refuse.startswith("too much of one bet")


def test_leverage_counts_and_diversifiers_skip(tmp_path):
    assert corrisk.intent_usd(_buy("TQQQ", 10, 50.0), 50.0) == 1500.0
    assert not corrisk.applies(_buy("BND", 10), tmp_path)
    assert not corrisk.applies({**_buy("VTI", 1), "purpose": "core"}, tmp_path)
    assert not corrisk.applies(dict(type="option_buy", account="live", symbol="SPY", right="P", qty=1, limit=2,
                                    meta={"hedge": True}), tmp_path)


def test_groups_doc(tmp_path):
    snap = {**SNAP, "all_positions": SNAP["all_positions"] + [
        dict(symbol="BBB", sec_type="STK", qty=20, market_price=100.0),
        dict(symbol="CCC", sec_type="STK", qty=10, market_price=100.0)]}
    doc = corrisk.groups(tmp_path, snap, fetch=FETCH)
    top = doc["groups"][0]
    assert set(top["members"]) == {"AAA", "BBB"} and top["over"] and doc["notes"]
    assert doc["weekLoss"]["pct"] > 0
