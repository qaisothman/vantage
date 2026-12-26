"""Fills newer than the account snapshot count when an exit is judged against what is held."""
import json
from datetime import datetime, timedelta, timezone

from ibkr_bridge import agent
from ibkr_bridge.agent import Ctx, t_withdraw_order

from .test_orphan_stops import bridge

AT = datetime(2026, 11, 20, 19, 20, tzinfo=timezone.utc)


def _state(tmp_path, held=1, fill_after=True):
    snap = dict(at=AT.isoformat(), account={"net_liq": 50000},
                all_positions=[dict(symbol="SPY", sec_type="OPT", qty=held, avg_cost=4.0, market_price=5.0,
                                    expiry="20261130", strike=600.0, right="C", account="U1")])
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(snap))
    j = tmp_path / "journal"
    j.mkdir(exist_ok=True)
    t = AT + (timedelta(minutes=2) if fill_after else -timedelta(minutes=2))
    (j / "fills.json").write_text(json.dumps({"e1": dict(book="real", t=t.isoformat(), sec="OPT", sym="SPY",
                                                         exp="20261130", k=600.0, right="C", side="BOT", qty=1.0,
                                                         px=5.0, ref=None, acct="U1")}))


def _exit(b, qty=2):
    return b.store.add(dict(type="option_close", symbol="SPY", qty=qty, expiry="20261130", strike=600.0, right="C",
                            limit=4.5, account="live", purpose="sleeve", meta={"rule": "plan_exit"}), [])


def test_size_withdrawal_refused_when_a_newer_fill_makes_it_right(tmp_path):
    b, _ = bridge(tmp_path)
    _state(tmp_path)
    p = _exit(b)
    out = t_withdraw_order(Ctx(b.cfg, bridge=b), {"id": p["id"], "why": "Wrong size: sells 2 contracts, 1 is held",
                                                  "reason": "size"})
    assert "error" in out and "2 held now" in out["error"] and b.store.get(p["id"])["status"] == "proposed"
    out = t_withdraw_order(Ctx(b.cfg, bridge=b), {"id": p["id"], "why": "the owner wants to hold it", "reason": "other"})
    assert "WITHDRAWN" in out["result"]


def test_exit_withdrawal_needs_a_stated_reason(tmp_path):
    b, _ = bridge(tmp_path)
    _state(tmp_path)
    p = _exit(b)
    out = t_withdraw_order(Ctx(b.cfg, bridge=b), {"id": p["id"], "why": "oversized vs position"})
    assert "error" in out and "reason" in out["error"] and b.store.get(p["id"])["status"] == "proposed"


def test_size_withdrawal_allowed_when_it_really_is_too_big(tmp_path):
    b, _ = bridge(tmp_path)
    _state(tmp_path, fill_after=False)            # the buy is already in the snapshot: 1 held, exit for 2
    p = _exit(b)
    out = t_withdraw_order(Ctx(b.cfg, bridge=b), {"id": p["id"], "why": "wrong size, only 1 contract held",
                                                  "reason": "size"})
    assert "WITHDRAWN" in out["result"]


def test_portfolio_shows_qty_now_after_newer_fills(tmp_path):
    b, _ = bridge(tmp_path)
    _state(tmp_path)
    out = agent._portfolio_full(Ctx(b.cfg, bridge=b), {})
    spy = next(p for p in out["positions"] if p["symbol"] == "SPY")
    assert spy["qty"] == 1 and spy["qtyNow"] == 2 and spy["fillsSinceSnapshot"]
    assert "qtyNow" in out["snapshotWarning"]
    slim = agent.slim_portfolio(out)
    assert next(p for p in slim["positions"] if p["symbol"] == "SPY")["qtyNow"] == 2


def test_fills_count_only_in_their_own_account(tmp_path):
    """A fill in the main account doesn't make another account's exit look right-sized."""
    b, _ = bridge(tmp_path)
    _state(tmp_path)                                   # snapshot: 1 in U1; fill: +1 in U1 after the snapshot
    q, lines = agent.held_now(tmp_path, json.loads((tmp_path / "ibkr_live_snapshot.json").read_text()),
                              dict(type="option_close", symbol="SPY", expiry="2026-11-30", strike=600, right="C"),
                              "U2")
    assert q == 0 and lines == []
    p = b.store.add(dict(type="option_close", symbol="SPY", qty=2, expiry="20261130", strike=600.0, right="C",
                         limit=4.5, account="live", purpose="sleeve", ibkr_account="U2",
                         meta={"rule": "plan_exit"}), [])
    out = t_withdraw_order(Ctx(b.cfg, bridge=b), {"id": p["id"], "why": "U2 holds none", "reason": "size"})
    assert "WITHDRAWN" in out["result"]


def test_snapshot_read_time_and_odd_rows_dont_break_the_view(tmp_path):
    b, _ = bridge(tmp_path)
    _state(tmp_path)
    snap = json.loads((tmp_path / "ibkr_live_snapshot.json").read_text())
    snap["read_at"] = (AT + timedelta(minutes=5)).isoformat()        # positions read after the fill -> it's in them
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(snap))
    f = json.loads((tmp_path / "journal" / "fills.json").read_text())
    f["e2"] = dict(book="real", t="2026-11-20T19:40:00", sec="OPT", sym="SPY", side="BOT", qty=1, px=4.0, acct="U1")
    (tmp_path / "journal" / "fills.json").write_text(json.dumps(f))  # naive time, no strike/expiry: no crash
    out = agent._portfolio_full(Ctx(b.cfg, bridge=b), {})
    spy = next(p for p in out["positions"] if p["symbol"] == "SPY")
    assert "qtyNow" not in spy and "?" in out["snapshotWarning"]


def test_each_account_is_judged_from_its_own_read_time(tmp_path):
    """Accounts are read one after another: a fill before U1's own read is already in U1's positions."""
    b, _ = bridge(tmp_path)
    _state(tmp_path)                                    # fill at AT+2 min; snapshot read_at/at = AT
    snap = json.loads((tmp_path / "ibkr_live_snapshot.json").read_text())
    snap["all_positions"][0]["qty"] = 2                 # U1 was read at AT+3 min: the buy is in its 2
    snap["all_positions"][0]["read_at"] = (AT + timedelta(minutes=3)).isoformat()
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(snap))
    q, lines = agent.held_now(tmp_path, snap, dict(type="option_close", symbol="SPY", expiry="20261130",
                                                   strike=600, right="C"), "U1")
    assert q == 2 and lines == []
