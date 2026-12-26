"""IBKR live price stream."""
import json
import time
from datetime import datetime
from types import SimpleNamespace as NS

from ibkr_bridge import stream


def test_read_only_fresh_quotes(tmp_path):
    (tmp_path / "stream").mkdir()
    q = {"SPY": {"last": 600.0, "prevClose": 590.0, "src": "ibkr"}}
    (tmp_path / "stream" / "quotes.json").write_text(json.dumps({"ts": time.time(), "quotes": q}))
    assert stream.read(tmp_path)["SPY"]["last"] == 600.0
    (tmp_path / "stream" / "quotes.json").write_text(json.dumps({"ts": time.time() - 60, "quotes": q}))
    assert stream.read(tmp_path) == {}


def test_symbols_from_positions_and_orders(tmp_path):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({"all_positions": [
        {"symbol": "MSFT", "sec_type": "STK", "qty": 1}, {"symbol": "SPY", "sec_type": "OPT", "qty": 2}]}))
    store = NS(list=lambda statuses=None, limit=0: [{"intent": {"account": "live", "symbol": "KO"}}])
    s = stream.symbols(tmp_path, store)
    assert s[:3] == ["SPY", "QQQ", "IWM"] and "MSFT" in s and "KO" in s and s.count("SPY") == 1


def test_a_snapshot_has_the_price_and_the_close_before():
    t = NS(last=600.0, close=590.0, bid=599.5, ask=600.5, high=605.0, low=595.0, marketPrice=lambda: 600.0)
    q = stream.snapshot({"SPY": t}, datetime(2026, 10, 30, 19, 0))
    assert q["SPY"]["prevClose"] == 590.0 and q["SPY"]["src"] == "ibkr"


def test_ai_quotes_prefers_the_stream(monkeypatch):
    from ibkr_bridge import ai
    monkeypatch.setattr(stream, "read", lambda *a, **k: {"SPY": {"last": 600.0, "prevClose": 590.0, "src": "ibkr"},
                                                         "VIX": {"last": 20.0, "prevClose": None, "src": "ibkr"}})
    q = ai.quotes(["SPY", "^VIX"])
    assert q["SPY"]["src"] == "ibkr" and q["^VIX"]["last"] == 20.0
