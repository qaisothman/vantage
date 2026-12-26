"""The cost check (costgate.py): fees + spread as a share of the dollar risk to the stop."""
import json
from datetime import datetime, timezone

import pytest

from ibkr_bridge import costgate, overlimit

RTH = datetime(2026, 11, 24, 16, 0, tzinfo=timezone.utc)      # Tue 11:00 New York
NIGHT = datetime(2026, 11, 25, 2, 0, tzinfo=timezone.utc)     # Tue 21:00 New York
FEES = 2 * 0.35 * 1.3                                        # in and out, each at the minimum fee


def buy(qty=10, limit=100.0, stop=88.0, sym="ABC", **meta):
    return {"type": "stock_buy", "symbol": sym, "qty": qty, "limit": limit, "stop": stop, "account": "live",
            "meta": dict(meta, strategy=meta.get("strategy", "swingdesk"))}


def quotes(tmp_path, sym="ABC", bid=99.90, ask=100.10, ts=None):
    d = tmp_path / "stream"
    d.mkdir(exist_ok=True)
    (d / "quotes.json").write_text(json.dumps({"ts": RTH.timestamp() if ts is None else ts,
                                               "quotes": {sym: {"bid": bid, "ask": ask, "last": (bid + ask) / 2}}}))


def test_fee_tiered_min_per_share_and_cap():
    assert costgate.fee(10, 100) == pytest.approx(0.35 * 1.3)          # minimum
    assert costgate.fee(1000, 50) == pytest.approx(3.5 * 1.3)          # $0.0035 a share
    assert costgate.fee(1, 5) == pytest.approx(0.05 * 1.3)             # never more than 1% of the trade
    assert costgate.fee(0, 100) == 0.0


def test_normal_trade_passes_and_carries_the_numbers(tmp_path):
    quotes(tmp_path)
    it, v = costgate.check(tmp_path, buy(), RTH)
    assert v is None
    c = it["meta"]["cost"]
    assert c["spreadFrom"] == "live bid/ask" and c["spreadBps"] == pytest.approx(20.0, abs=0.1)
    assert c["fees"] == pytest.approx(FEES) and c["risk"] == pytest.approx(120)
    assert c["r"] == pytest.approx((FEES + 10 * 0.20) / 120, abs=1e-3)


def test_tight_stop_small_trade_is_skipped_not_parked(tmp_path):
    quotes(tmp_path)
    it, v = costgate.check(tmp_path, buy(qty=10, stop=99.0), RTH)      # $10 at risk, about $3 of costs
    assert v and v.startswith("costs: ") and "0.29R" in v
    assert not overlimit.is_soft(v)                                   # a refusal, not an over-limit idea


def test_line_is_exactly_the_max(tmp_path, monkeypatch):
    monkeypatch.setattr(costgate, "DEFAULT_SPREAD_BPS", 0.0)          # no quote file: fees only
    risk_at_line = FEES / costgate.COST_R_MAX                          # costs = exactly 0.10R
    stop = 100 - risk_at_line / 10
    assert costgate.check(tmp_path, buy(stop=stop - 1e-6), RTH)[1] is None
    assert costgate.check(tmp_path, buy(stop=stop + 0.01), RTH)[1]


def test_wide_spread_from_the_stream_counts(tmp_path):
    quotes(tmp_path, bid=99.0, ask=101.0)                             # 200 bps
    it, v = costgate.check(tmp_path, buy(stop=90.0), RTH)              # $20 spread on $100 risk
    assert v and it["meta"]["cost"]["spreadBps"] == pytest.approx(200, abs=0.5)


def test_stale_or_after_hours_quote_uses_the_default(tmp_path):
    quotes(tmp_path, bid=99.0, ask=101.0, ts=RTH.timestamp() - 600)
    assert costgate.check(tmp_path, buy(), RTH)[0]["meta"]["cost"]["spreadFrom"] == "assumed"
    quotes(tmp_path, bid=99.0, ask=101.0, ts=NIGHT.timestamp())
    c = costgate.check(tmp_path, buy(), NIGHT)[0]["meta"]["cost"]
    assert c["spreadFrom"] == "assumed" and c["spreadBps"] == costgate.DEFAULT_SPREAD_BPS


def test_no_quote_file_uses_the_default(tmp_path):
    assert costgate.check(tmp_path, buy(), RTH)[0]["meta"]["cost"]["spreadFrom"] == "assumed"


@pytest.mark.parametrize("meta", [
    {"asked": True},
    {"check": "c1"},
    {"owner_word": True},
    {"hedge": True},
    {"strategy": "hedge"},
])
def test_the_owners_orders_and_hedges_are_left_alone(tmp_path, meta):
    it = buy(stop=99.5, **meta)
    out, v = costgate.check(tmp_path, it, RTH)
    assert v is None and out is it


def test_claudes_own_asks_are_checked(tmp_path):
    _, v = costgate.check(tmp_path, buy(stop=99.5, asked=True, auto=True), RTH)
    assert v
    _, v = costgate.check(tmp_path, buy(stop=99.5, check="c1", auto=True), RTH)
    assert v


@pytest.mark.parametrize("it", [
    {"type": "stock_sell", "symbol": "ABC", "qty": 1, "limit": 100},
    {"type": "option_buy", "symbol": "ABC", "qty": 1, "limit": 1.0},
    {"type": "stock_buy", "symbol": "ABC", "qty": 10, "limit": 100.0, "stop": None, "meta": {}},
    {"type": "stock_buy", "symbol": "ABC", "qty": 10, "limit": 100.0, "stop": 101.0, "meta": {}},
    {"type": "stock_buy", "symbol": "ABC", "qty": 0, "limit": 100.0, "stop": 99.0, "meta": {}},
])
def test_not_judged(tmp_path, it):
    out, v = costgate.check(tmp_path, it, RTH)
    assert v is None and "cost" not in (out.get("meta") or {})


def test_original_intent_is_not_mutated(tmp_path):
    it = buy(stop=99.5)
    costgate.check(tmp_path, it, RTH)
    assert "cost" not in it["meta"]


def _bridge(tmp_path, monkeypatch):
    from ibkr_bridge.broker import FakeBroker
    from ibkr_bridge.config import Config, LiveConfig
    from ibkr_bridge.models import AccountState
    from ibkr_bridge.service import Bridge
    from ibkr_bridge.store import Store
    cfg = Config(state_dir=str(tmp_path))
    cfg.live = LiveConfig(enabled=True, account="U7654321", sleeve_enabled=True)
    real = FakeBroker(AccountState("U7654321", 60_000, 60_000, 60_000, []), live=True)
    return Bridge(cfg, Store(tmp_path / "t.db"), lambda ro: real, lambda ro, acct=None: real)


NOW_P = datetime(2026, 11, 19, 15, 0, tzinfo=timezone.utc)
DEAR = dict(type="stock_buy", account="live", purpose="sleeve", symbol="DEAR", qty=10, limit=100.0, stop=99.5,
            meta=dict(strategy="swingdesk"))


def test_propose_skips_a_dear_order_and_keeps_the_numbers_on_a_fine_one(tmp_path, monkeypatch):
    """Wiring: Bridge.propose runs the check on live stock buys; a dear one is refused, not parked."""
    b = _bridge(tmp_path, monkeypatch)
    p = b.propose(dict(DEAR), now=NOW_P)
    your_call(p, "costs: ")                               # high costs = a warning, the owner's tap decides
    ok = b.propose(dict(DEAR, symbol="FINE", stop=88.0), now=NOW_P)
    assert ok["status"] == "proposed", ok.get("message")
    assert ok["intent"]["meta"]["cost"]["r"] < costgate.COST_R_MAX


def test_the_owners_ask_through_propose_is_not_judged(tmp_path, monkeypatch):
    b = _bridge(tmp_path, monkeypatch)
    p = b.propose(dict(DEAR, meta=dict(strategy="ask", asked=True)), now=NOW_P)
    assert "costs: " not in str(p.get("message") or "")


def test_an_error_inside_the_check_refuses_the_buy_and_keeps_its_other_violations(tmp_path, monkeypatch):
    b = _bridge(tmp_path, monkeypatch)
    monkeypatch.setattr(costgate, "check", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    p = b.propose(dict(DEAR, symbol="ERR"), now=NOW_P)
    assert p["status"] == "rejected" and "couldn't check what the trade costs (boom)" in p["message"]
    monkeypatch.setattr("ibkr_bridge.regime.violation", lambda *a, **k: "market status is WAIT: a test")
    q = b.propose(dict(DEAR, symbol="ERR2"), now=NOW_P)                  # an earlier violation survives the error
    assert "market status is WAIT" in str(q.get("message") or "") + str((q["intent"].get("meta") or {}).get("over_limit"))


def test_paper_orders_are_not_judged(tmp_path, monkeypatch):
    b = _bridge(tmp_path, monkeypatch)
    p = b.propose(dict(DEAR, account="paper", symbol="PAP"), now=NOW_P)
    assert "costs: " not in str(p.get("message") or "")


@pytest.mark.parametrize("body", ["[1, 2]", '{"ts": 0, "quotes": [1]}', '{"quotes": {"ABC": "x"}}', "not json"])
def test_a_bad_quote_file_falls_back_to_the_default(tmp_path, body):
    (tmp_path / "stream").mkdir()
    (tmp_path / "stream" / "quotes.json").write_text(body)
    out, _ = costgate.check(tmp_path, buy(), RTH)
    assert out["meta"]["cost"]["spreadFrom"] == "assumed"


def test_quote_a_little_newer_than_now_is_fresh_but_far_future_is_not(tmp_path):
    quotes(tmp_path, bid=99.0, ask=101.0, ts=RTH.timestamp() + 30)
    assert costgate.check(tmp_path, buy(), RTH)[0]["meta"]["cost"]["spreadFrom"] == "live bid/ask"
    quotes(tmp_path, bid=99.0, ask=101.0, ts=RTH.timestamp() + 3600)
    assert costgate.check(tmp_path, buy(), RTH)[0]["meta"]["cost"]["spreadFrom"] == "assumed"


def test_symbol_missing_from_a_fresh_file_uses_the_default(tmp_path):
    quotes(tmp_path, sym="OTHER")
    assert costgate.check(tmp_path, buy(), RTH)[0]["meta"]["cost"]["spreadFrom"] == "assumed"


def test_desk_shrink_stops_where_the_fees_still_fit(tmp_path, monkeypatch):
    from ibkr_bridge import desk
    b = _bridge(tmp_path, monkeypatch)
    p = b.propose(dict(DEAR, symbol="SHR", qty=20, stop=98.0), now=NOW_P)   # 20 sh: $40 risk, about $3 of costs
    assert p["status"] == "proposed", p.get("message")
    ok, ch = desk.apply_take(b, p, {"qty_factor": 0.25, "why": "smaller"}, NOW_P)
    it = b.store.get(p["id"])["intent"]
    assert ok and it["qty"] == 10                                           # 5 would not cover its fees; 10 does
    assert costgate.check(tmp_path, it, NOW_P)[1] is None
    assert it["meta"]["cost"]["r"] <= costgate.COST_R_MAX
    assert it["meta"]["cost"]["risk"] == pytest.approx(10 * 2.0)            # the numbers follow the new size
    assert "fees" in ch


def test_desk_shrink_that_still_fits_is_kept(tmp_path, monkeypatch):
    from ibkr_bridge import desk
    b = _bridge(tmp_path, monkeypatch)
    p = b.propose(dict(DEAR, symbol="BIG", qty=40, stop=88.0), now=NOW_P)
    desk.apply_take(b, p, {"qty_factor": 0.5, "why": "half"}, NOW_P)
    assert b.store.get(p["id"])["intent"]["qty"] == 20


def test_crossed_quote_is_not_trusted(tmp_path):
    quotes(tmp_path, bid=101.0, ask=99.0)
    assert costgate.check(tmp_path, buy(), RTH)[0]["meta"]["cost"]["spreadFrom"] == "assumed"


def test_desk_limit_change_that_leaves_no_room_for_fees_is_undone(tmp_path, monkeypatch):
    from ibkr_bridge import desk
    b = _bridge(tmp_path, monkeypatch)
    p = b.propose(dict(DEAR, symbol="LIM", qty=10, stop=95.0), now=NOW_P)   # $50 at risk: fine
    assert p["status"] == "proposed", p.get("message")
    ok, ch = desk.apply_take(b, p, {"limit": 95.5, "why": "lower"}, NOW_P)  # $5 at risk: costs ~0.4R
    it = b.store.get(p["id"])["intent"]
    assert it["limit"] == 100.0 and "limit" not in ch
    assert costgate.check(tmp_path, it, NOW_P)[1] is None


def test_desk_limit_and_size_change_together(tmp_path, monkeypatch):
    from ibkr_bridge import desk
    b = _bridge(tmp_path, monkeypatch)
    p = b.propose(dict(DEAR, symbol="LS", qty=20, stop=90.0), now=NOW_P)
    desk.apply_take(b, p, {"limit": 98.0, "qty_factor": 0.5, "why": "both"}, NOW_P)   # $80 at risk: fine
    it = b.store.get(p["id"])["intent"]
    assert it["limit"] == 98.0 and it["qty"] == 10


def test_desk_size_cut_survives_a_limit_that_is_undone(tmp_path, monkeypatch):
    from ibkr_bridge import desk
    b = _bridge(tmp_path, monkeypatch)
    p = b.propose(dict(DEAR, symbol="CUT", qty=40, stop=98.0), now=NOW_P)
    assert p["status"] == "proposed", p.get("message")
    ok, ch = desk.apply_take(b, p, {"limit": 98.5, "qty_factor": 0.5, "why": "both"}, NOW_P)
    it = b.store.get(p["id"])["intent"]
    assert it["limit"] == 100.0 and it["qty"] == 20 and "size 40 -> 20" in ch


def test_desk_grow_back_finds_the_smallest_size_that_fits(tmp_path, monkeypatch):
    from ibkr_bridge import desk
    b = _bridge(tmp_path, monkeypatch)
    p = b.propose(dict(DEAR, symbol="BIN", qty=200, stop=98.0), now=NOW_P)
    desk.apply_take(b, p, {"qty_factor": 0.04, "why": "tiny"}, NOW_P)       # 8 sh: too dear
    q = b.store.get(p["id"])["intent"]["qty"]
    probe = dict(b.store.get(p["id"])["intent"])
    assert costgate.check(tmp_path, probe, NOW_P)[1] is None
    assert costgate.check(tmp_path, dict(probe, qty=q - 1), NOW_P)[1]      # one share fewer would not fit


def your_call(p, text):
    """A rule is a warning on the buy: the order reaches the owner and only the owner's tap sends it."""
    m = p["intent"].get("meta") or {}
    assert p["status"] == "proposed", p.get("message")
    assert m.get("tap_only") and any(text in w for w in m.get("warnings") or []), m.get("warnings")
    return m
