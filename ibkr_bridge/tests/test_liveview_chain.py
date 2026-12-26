"""The app shows the server's live IBKR prices (no second market-data subscription)."""
import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

from ibkr_bridge import chainview as cv
from ibkr_bridge import liveview as lv

ET = ZoneInfo("America/New_York")


def test_live_portfolio_from_stream(tmp_path):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({
        "all_positions": [
            {"symbol": "JPM", "sec_type": "STK", "qty": 10, "avg_cost": 95.0, "market_price": 98.0, "role": "active"},
            {"symbol": "QQQ", "sec_type": "OPT", "qty": 2, "avg_cost": 0.5, "market_price": 0.4, "expiry": "20261127",
             "strike": 500.0, "right": "P", "role": "active"}],
        "accounts": [{"netLiq": 50000.0, "cash": 48940.0, "positions": [{"value": 980.0}, {"value": 80.0}]}]}))
    q = {"JPM": {"last": 105.0, "prevClose": 101.0}, "QQQ 20261127 500P": {"bid": 0.5, "ask": 0.7, "prevClose": 0.4},
         "SPY": {"last": 606.0, "prevClose": 600.0}}
    now = datetime(2026, 11, 2, 7, 30, tzinfo=ET)
    d = lv.build(tmp_path, q, now)
    assert d["session"] == "pre"
    stock = next(r for r in d["positions"] if r["symbol"] == "JPM")
    assert stock["last"] == 105 and round(stock["dayPnl"], 2) == 40 and stock["live"]
    opt = next(r for r in d["positions"] if r["secType"] == "OPT")
    assert opt["last"] == 0.6 and opt["avg"] == 0.5 and round(opt["value"], 2) == 120
    # the snapshot's option avg_cost is already per share (broker.account_state / 100): not divided again
    assert opt["openPnl"] == 20 and opt["openPct"] == 0.2
    assert d["netLiq"] == 48_940 + 10 * 105 + 120
    assert d["watch"][0]["symbol"] == "SPY"
    assert lv.option_positions(tmp_path)[0]["key"] == "QQQ 20261127 500P"


def test_chain_shape():
    today = date(2026, 11, 2)
    legs = [dict(strike=100.0, right="C", bid=4.5, ask=5.5, last=5.0, iv=None, delta=None, oi=1000, volume=50),
            dict(strike=100.0, right="P", bid=3.5, ask=4.5, last=4.0, iv=0.4, delta=-0.4, oi=800, volume=20),
            dict(strike=110.0, right="C", bid=1.5, ask=2.5, last=2.0, iv=0.4, delta=0.2, oi=500, volume=10)]
    d = cv.shape("XOM", 101.0, "20261127", ["20261106", "20261127", "20271217", "20290119"], legs, "IBKR live", today)
    assert d["dte"] == 25 and d["atm"] == 100.0 and d["rows"][0]["call"]["iv"] and d["rows"][0]["call"]["delta"] > 0
    assert d["impliedMove"] == round((5 + 4) / 101, 4) and "20290119" not in d["expirations"]
    assert cv.default_expiry(["20261106", "20261113"], today) == "20261113"
    assert "live" in cv.summary(d)


def test_live_activity_states_and_resting_stops():
    from ibkr_bridge import liveact, liveview
    snap = {"open_orders": [dict(symbol="CAT", action="SELL", type="STP LMT", stop=85, order_id=1),
                            dict(symbol="CAT", action="SELL", type="STP", stop=90, order_id=2),
                            dict(symbol="GOOGL", action="BUY", type="LMT", order_id=9),
                            dict(symbol="GOOGL", action="SELL", type="STP", stop=95, order_id=10, parent=9)]}
    assert liveview.resting_stops(snap) == {"CAT": 90}          # the bracket child of an unfilled buy isn't a stop
    doc = {"positions": [dict(symbol="CAT", key="CAT", last=100, avg=96, qty=10, openPnl=40, openPct=0.04, stop=90)]}
    st, ended = liveact.states(doc, ["CAT", "NEM"], {"CAT": 120})
    assert ended == ["NEM"] and st["CAT"]["stopDist"] == 0.1 and st["CAT"]["target"] == 120
    sent = []

    class R:
        secret = "s"
        def _rpc(self, fn, body):
            return [dict(symbol="CAT", token="t")]
    liveact._cache.update(at=0.0, sent=0.0)
    liveact.tick(".", R(), doc, post=lambda b: sent.append(b) or {"ok": 1})
    assert sent and sent[0]["states"]["CAT"]["pnl"] == 40
    assert liveact.tick(".", R(), doc, post=lambda b: sent.append(b)) is None    # throttled (once a minute)


def test_fallback_publish_when_stream_stale(tmp_path):
    import json, os, time
    from ibkr_bridge import liveview as lv
    (tmp_path / "stream").mkdir()
    q = tmp_path / "stream" / "quotes.json"
    q.write_text(json.dumps({"quotes": {"KO": {"last": 102.0, "prevClose": 101.0}}}))
    old = time.time() - 3600
    os.utime(q, (old, old))
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({
        "all_positions": [{"symbol": "KO", "sec_type": "STK", "qty": 10, "avg_cost": 100.0, "account": "U1"}],
        "open_orders": [{"symbol": "KO", "sec_type": "STK", "action": "SELL", "type": "STP LMT", "stop": 90.0,
                         "order_id": 1}]}))

    class R:
        docs = {}
        def publish(self, k, d): self.docs[k] = d
    r = R()
    assert lv.fallback_publish(tmp_path, r) is True
    ko = [p for p in r.docs["quotes"]["positions"] if p["symbol"] == "KO"][0]
    assert ko["stop"] == 90.0 and "snapshot" in r.docs["quotes"]["source"]
    assert lv.fallback_publish(tmp_path, r) is False          # not again within 10 min


def test_live_down_circuit(tmp_path):
    from ibkr_bridge import broker
    assert broker.live_down_until(tmp_path) is None
    broker.mark_live_down(tmp_path, 60)
    assert broker.live_down_until(tmp_path)
    broker.mark_live_down(tmp_path, -1)
    assert broker.live_down_until(tmp_path) is None
