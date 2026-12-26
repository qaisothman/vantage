"""Claude decides the crash / shock protocol and plans later trims and buy-backs."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace as NS

from ibkr_bridge import agent, crash, crashmind
from ibkr_bridge.config import CrashConfig, LiveConfig
from ibkr_bridge.stops import MAX_PCT


class FakeBridge:
    def __init__(self, tmp):
        self.made = []
        self.store = NS(list=lambda statuses=None, limit=0: [], db=None)
        self.cfg = NS(state_path=str(tmp), crash=CrashConfig(), live=LiveConfig(), ai=NS(review_model="m"))

    def propose(self, it, now=None):
        p = dict(id=f"p{len(self.made)}", status="proposed", intent=it, created_at=datetime.now(timezone.utc).isoformat())
        self.made.append(p)
        return p


PLAN = {"confirmed": True, "summary": "QQQ -5%, futures confirm. Cut leverage, trim KO, hold LIN.",
        "positions": [
            {"symbol": "TQQQ", "action": "sell", "sell_now": 10, "limit": 89.0, "why": "3x leverage in a crash",
             "buy_back": [{"qty": 5, "when": "above", "level": 95, "limit": 96.0}]},
            {"symbol": "KO", "action": "trim", "sell_now": 5, "limit": 98.0, "why": "defensive, keep most",
             "then_sell": [{"below": 95, "qty": 2, "limit": 94.0}],
             "buy_back": [{"qty": 5, "when": "below", "level": 90, "limit": 90},
                          {"qty": 10, "when": "above", "level": 105, "limit": 106.0}],
             "buy_back_stop": 70},
            {"symbol": "LIN", "action": "hold", "why": "1 share, its stop at 90 protects it"}]}
HELD = [dict(symbol="TQQQ", qty=10, account="U1"), dict(symbol="KO", qty=10, account="U1"),
        dict(symbol="LIN", qty=1, account="U1")]
QS = {"TQQQ": {"last": 90.0, "prevClose": 100.0}, "KO": {"last": 99.0, "prevClose": 100.0},
      "LIN": {"last": 97.0, "prevClose": 100.0}}


def test_execute_sells_now_and_sets_scale_alerts(tmp_path):
    b = FakeBridge(tmp_path)
    made, lines = crashmind.execute(b, tmp_path, PLAN, HELD, QS, "regular", CrashConfig(), "crash", "QQQ -5%")
    its = {p["intent"]["symbol"]: p["intent"] for p in made}
    assert set(its) == {"TQQQ", "KO"}                                    # LIN held
    assert its["TQQQ"]["cancel_stops"] and its["TQQQ"]["qty"] == 10
    assert its["KO"]["qty"] == 5 and its["KO"]["keep_qty"] == 5 and its["KO"]["limit"] == 98.0
    assert all(i["meta"]["claude_decided"] and i["meta"]["rule"] == "crash" for i in its.values())
    al = json.loads((tmp_path / "alerts.json").read_text())
    sells = [a for a in al if a["then"]["action"] == "sell"]
    buys = [a for a in al if a["then"]["action"] == "buy"]
    assert len(sells) == 1 and sells[0]["below"] == 95 and sells[0]["then"]["scale"]
    ko = [a for a in buys if a["symbol"] == "KO"]
    assert [a["then"]["keep_qty"] for a in ko] == [5, 2]                # capped at what was / will be sold (7)
    assert ko[0]["then"]["stop"] == round(90 * (1 - MAX_PCT), 2)         # the 15% cap beats Claude's 70
    assert all(a["expires"] for a in al) and any("HOLD LIN" in ln for ln in lines)


def test_unconfirmed_trigger_sells_nothing(tmp_path, monkeypatch):
    b = FakeBridge(tmp_path)
    pushes = []
    monkeypatch.setattr(crashmind, "facts", lambda *a, **k: {})
    monkeypatch.setattr(crashmind, "decide", lambda *a, **k: {"confirmed": False, "summary": "QQQ is only -3%",
                                                            "positions": []})
    rm = NS(alert=lambda *a, **k: pushes.append(a[0]))
    qf = lambda syms: {"SPY": {"last": 96.0, "prevClose": 100.0}, "QQQ": {"last": 95.0, "prevClose": 100.0},
                       **{s: QS[s] for s in syms if s in QS}}
    now = datetime(2026, 10, 30, 15, 0, tzinfo=timezone.utc)              # 11:00 ET, regular hours
    r = crash.run(b, rm, now, log=lambda m: None, quotes_fn=qf, held=[dict(h, book="live") for h in HELD])
    assert r.get("unconfirmed") and not b.made and "not confirmed" in pushes[0]


def test_claude_down_rules_act(tmp_path, monkeypatch):
    b = FakeBridge(tmp_path)
    monkeypatch.setattr(crashmind, "facts", lambda *a, **k: {})

    def boom(*a, **k):
        raise RuntimeError("no key")
    monkeypatch.setattr(crashmind, "decide", boom)
    qf = lambda syms: {"SPY": {"last": 96.0, "prevClose": 100.0}, "QQQ": {"last": 95.0, "prevClose": 100.0},
                       **{s: QS[s] for s in syms if s in QS}}
    now = datetime(2026, 10, 30, 15, 0, tzinfo=timezone.utc)
    crash.run(b, None, now, log=lambda m: None, quotes_fn=qf, held=[dict(h, book="live") for h in HELD])
    assert b.made and all(p["intent"]["rationale"].startswith("Claude unavailable") for p in b.made)


def test_buyback_alert_keeps_claudes_qty_and_scale_trim_shrinks_stop(tmp_path, monkeypatch):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({"all_positions": [
        {"symbol": "KO", "qty": 5, "sec_type": "STK"}]}))
    calls = []
    import ibkr_bridge.ai as ai
    monkeypatch.setattr(ai, "place_orders", lambda bridge, os_, q, st, made=None:
                        calls.append((dict(os_[0]), bridge.keep_qty)) or ["ok"])
    br = NS(keep_qty=False, store=NS(list=lambda statuses=None, limit=0: []))
    x = dict(symbol="KO", by="crash", then=dict(action="buy", limits=[90], keep_qty=5, stop=80,
                                               crash_buyback=True, why="w"))
    agent._fire_plan(br, tmp_path, x, 90.0, 90)
    o, kq = calls[-1]
    assert kq is True and o["qty"] == 5 and o["limit"] == 90 and o["meta_extra"]["crash_buyback"]
    assert br.keep_qty is False                                           # restored
    y = dict(symbol="KO", by="crash", then=dict(action="sell", qty=2, limit=94.0, scale=True, level="crash"))
    agent._fire_plan(br, tmp_path, y, 94.5, 95)
    o, _ = calls[-1]
    assert o["qty"] == 2 and o["intent_extra"] == {"keep_qty": 3} and o["meta_extra"]["rule"] == "crash"


def test_a_crash_buyback_waits_for_the_owner_and_passes_the_sure_gate_in_a_selloff(tmp_path, monkeypatch):
    from ibkr_bridge import regime, standing
    it = {"type": "stock_buy", "symbol": "KO", "qty": 5, "limit": 90, "account": "live",
          "meta": {"strategy": "reentry", "crash_buyback": True, "claude_decided": True}}
    assert standing.risk_tier(it) == "approve"                            # buy-backs wait for the owner's tap
    assert standing.risk_tier({**it, "symbol": "TQQQ"}) == "approve"
    (tmp_path / "ai").mkdir()
    (tmp_path / "ai" / "reviews.json").write_text(json.dumps({"p1": {"verdict": "ok",
                                                                     "at": datetime.now().isoformat()}}))
    monkeypatch.setattr(regime, "current", lambda s: "SELLOFF")
    assert standing.sure_gate(tmp_path, {"id": "p1", "intent": it}, datetime.now(timezone.utc)) is None


def test_a_sell_the_checks_refuse_is_not_recorded_as_sold_and_is_tried_again(tmp_path, monkeypatch):
    """bridge.propose returns 'rejected', it does not raise. A rejected sell must not mark the name as sold or the
    level as decided, so it is tried again in the same session."""
    b = FakeBridge(tmp_path)
    b.propose = lambda it, now=None: (b.made.append(1), dict(id="r", status="rejected", intent=it, message="no"))[1]
    monkeypatch.setattr(crashmind, "facts", lambda *a, **k: {})

    def boom(*a, **k):
        raise RuntimeError("no key")
    monkeypatch.setattr(crashmind, "decide", boom)                         # the rules act
    qf = lambda syms: {"SPY": {"last": 96.0, "prevClose": 100.0}, "QQQ": {"last": 95.0, "prevClose": 100.0},
                       **{s: QS[s] for s in syms if s in QS}}
    now = datetime(2026, 10, 30, 15, 0, tzinfo=timezone.utc)
    crash.run(b, None, now, log=lambda m: None, quotes_fn=qf, held=[dict(h, book="live") for h in HELD])
    st = json.loads((tmp_path / "crash.json").read_text())
    assert b.made and st["sold"] == [] and st["retries"] == 1 and not st["decided"]     # still open: next pass retries
