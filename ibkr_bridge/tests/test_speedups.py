"""Performance changes keep the same answers with less work."""
import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from ibkr_bridge.store import Store

ET = ZoneInfo("America/New_York")


def test_store_has_the_event_and_status_indexes(tmp_path):
    s = Store(tmp_path / "t.db")
    names = {r[0] for r in s.db.execute("select name from sqlite_master where type='index'")}
    assert {"ix_events_pid_kind", "ix_proposals_status_created", "ix_proposals_created"} <= names
    plan = " ".join(str(tuple(r)) for r in s.db.execute(
        "explain query plan select * from events where proposal_id=? and kind=?", ("x", "fill")))
    assert "ix_events_pid_kind" in plan


def test_hands_off_ownership_same_answer_one_scan(tmp_path):
    from ibkr_bridge import handsoff
    s = Store(tmp_path / "t.db")
    mine = {"type": "stock_buy", "symbol": "AAA", "qty": 1, "limit": 1, "account": "live",
            "meta": {"strategy": "ask", "asked": True}}
    sysb = {"type": "stock_buy", "symbol": "BBB", "qty": 1, "limit": 1, "account": "live", "meta": {"strategy": "swingdesk"}}
    for i, it in enumerate((mine, sysb)):
        s.db.execute("INSERT INTO proposals (id, created_at, expires_at, status, intent, violations, order_refs, "
                     "updated_at, message) VALUES (?,?,?,?,?,?,?,?,?)",
                     (f"p{i}", f"2026-11-20T10:0{i}", "2026-11-20T16:00", "filled", json.dumps(it), "[]", "[]", "", ""))
    s.db.commit()
    handsoff._NEWEST.clear()
    calls = []
    real = s.list
    s.list = lambda **k: calls.append(1) or real(**k)
    assert handsoff.opened_by_owner(s, "AAA") is True                 # the owner's own ask
    assert handsoff.opened_by_owner(s, "BBB") is False                # the system's
    assert handsoff.opened_by_owner(s, "CCC") is True                 # never bought by the system = the owner's IBKR trade
    assert len(calls) == 1                                          # one scan for all three


def test_guard_prices_come_from_the_live_stream_first(tmp_path, monkeypatch):
    from ibkr_bridge import guard, mcal
    monkeypatch.setattr(mcal, "regular", lambda now, *a, **k: True)
    (tmp_path / "stream").mkdir()
    (tmp_path / "stream" / "quotes.json").write_text(json.dumps({"ts": time.time(), "quotes": {
        "SPY": {"last": 700.0, "prevClose": 710.0}, "VIX": {"last": 30.0, "prevClose": 28.0}}}))
    asked = []

    class YF:
        @staticmethod
        def download(syms, **k):
            asked.append(list(syms))
            raise RuntimeError("network")
    import sys
    monkeypatch.setitem(sys.modules, "yfinance", YF)
    q = guard.fetch_quotes(["SPY", "^VIX"], tmp_path)
    assert q == {"SPY": (700.0, 710.0), "^VIX": (30.0, 28.0)} and not asked
    # a stale stream: Yahoo for everything
    (tmp_path / "stream" / "quotes.json").write_text(json.dumps({"ts": time.time() - 120, "quotes": {
        "SPY": {"last": 700.0, "prevClose": 710.0}}}))
    try:
        guard.fetch_quotes(["SPY"], tmp_path)
    except RuntimeError:
        pass
    assert asked == [["SPY"]]


def test_guard_outside_regular_hours_keeps_yahoo(tmp_path, monkeypatch):
    import sys
    from ibkr_bridge import guard, mcal
    monkeypatch.setattr(mcal, "regular", lambda now, *a, **k: False)
    (tmp_path / "stream").mkdir()
    (tmp_path / "stream" / "quotes.json").write_text(json.dumps({"ts": time.time(), "quotes": {
        "SPY": {"last": 700.0, "prevClose": 710.0}}}))
    asked = []

    class YF:
        @staticmethod
        def download(syms, **k):
            asked.append(list(syms))
            raise RuntimeError("network")
    monkeypatch.setitem(sys.modules, "yfinance", YF)
    try:
        guard.fetch_quotes(["SPY"], tmp_path)
    except RuntimeError:
        pass
    assert asked == [["SPY"]]                                       # pre/after-market prints never drive the guard


def test_guard_never_watches_long_term_funds():
    from ibkr_bridge import guard
    pos = [dict(symbol=s, sec_type="STK", qty=10, avg_cost=100.0, account="U1") for s in ("VTI", "BND", "GOOGL")]
    syms = {i["symbol"] for i in guard.watch_list([], pos)}
    assert syms == {"GOOGL"}


def test_same_second_rows_keep_their_write_order(tmp_path):
    s = Store(tmp_path / "t.db")
    for k in ("submitted", "approved", "resized", "app_approve", "filled"):
        s.log("p1", k, {"k": k}, datetime(2026, 11, 20, 10, 0, tzinfo=ET))
    s.db.commit()
    assert [e["kind"] for e in s.events_for("p1")] == ["submitted", "approved", "resized", "app_approve", "filled"]
    for i in range(3):
        s.db.execute("INSERT INTO proposals (id, created_at, expires_at, status, intent, violations, order_refs, "
                     "updated_at, message) VALUES (?,?,?,?,?,?,?,?,?)",
                     (f"r{i}", "2026-11-20T10:00", "2026-11-20T16:00", "proposed", "{}", "[]", "[]", "", ""))
    s.db.commit()
    assert [p["id"] for p in s.list(statuses=("proposed",))] == ["r0", "r1", "r2"]


def test_hands_off_memo_drops_on_any_write(tmp_path):
    from ibkr_bridge import handsoff
    s = Store(tmp_path / "t.db")
    handsoff._NEWEST.clear()
    assert handsoff.opened_by_owner(s, "AAA") is True
    it = {"type": "stock_buy", "symbol": "AAA", "qty": 1, "limit": 1, "account": "live", "meta": {"strategy": "swingdesk"}}
    s.db.execute("INSERT INTO proposals (id, created_at, expires_at, status, intent, violations, order_refs, "
                 "updated_at, message) VALUES (?,?,?,?,?,?,?,?,?)",
                 ("p9", "2026-11-20T10:00", "2026-11-20T16:00", "filled", json.dumps(it), "[]", "[]", "", ""))
    s.db.commit()
    assert handsoff.opened_by_owner(s, "AAA") is False                 # seen at once, not after 30 s
