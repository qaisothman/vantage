import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

from ibkr_bridge import appview
from ibkr_bridge import remote as rm
from ibkr_bridge.broker import FakeBroker
from ibkr_bridge.config import Config
from ibkr_bridge.exits import ExitRules
from ibkr_bridge.models import AccountState, Position
from ibkr_bridge.service import Bridge
from ibkr_bridge.store import Store

TODAY = date(2026, 10, 12)
EXP = "20261113"                                  # 32 DTE
CLOSES = {"SPY": [600.0] * 49 + [625.0], "KO": [110.0] * 49 + [100.0], "MSFT": [100.0] * 49 + [120.0]}


def acct(*pos):
    return AccountState("DU1", 30_000, 20_000, 20_000, list(pos))


def build(state, swing=None, orders=None, quote=lambda *a: None):
    return appview.build_account(state, swing or {}, orders or [], quote, lambda s: CLOSES.get(s, []),
                                 TODAY, ExitRules(), 30_000, 15_000, "2026-10-12T14:00:00Z")


def test_spread_view_has_everything_the_card_needs():
    a = build(acct(Position("SPY", "OPT", -1, 2.50, 1.60, EXP, 600.0, "P"),
                   Position("SPY", "OPT", 1, 0.50, 0.50, EXP, 590.0, "P")))
    i = a["income"][0]
    assert i["kind"] == "spread" and i["credit"] == 2.00 and i["value"] == 1.10
    assert i["captured"] == 0.45 and i["maxLoss"] == 800.0 and i["pnl"] == 90.0
    assert i["dte"] == 32 and i["expiry"] == "2026-11-13" and i["distancePct"] == 4.0
    assert "near profit target" in i["flags"] and a["premiumOpen"] == 200.0


def test_csp_below_strike_is_flagged():
    i = build(acct(Position("KO", "OPT", -1, 1.00, 2.00, EXP, 105.0, "P")))["income"][0]
    assert i["kind"] == "csp" and i["capital"] == 10_500.0 and "price BELOW short strike" in i["flags"]


def test_option_price_falls_back_to_quote():
    i = build(acct(Position("KO", "OPT", -1, 1.00, 0.0, EXP, 90.0, "P")), quote=lambda *a: 0.40)["income"][0]
    assert i["value"] == 0.40 and i["captured"] == 0.6


def test_swing_and_other_positions_are_separated():
    a = build(acct(Position("MSFT", "STK", 10, 100, 120), Position("AAPL", "STK", 10, 100, 110)),
              swing={"MSFT": 10}, orders=[dict(symbol="MSFT", action="SELL", type="STP", stop=90.0)])
    s = a["swing"][0]
    assert s["symbol"] == "MSFT" and s["stop"] == 90.0 and s["pnl"] == 200.0 and s["r"] == 2.0 and s["hasStop"]
    assert [o["symbol"] for o in a["other"]] == ["AAPL"] and a["other"][0]["value"] == 1100.0


def test_scorecard_doc():
    sc = {"as_of": "2026-11-20", "summary": {"enough": False, "groups": {"Put spreads": dict(
        closed=2, open=0, wins=1, pnl=-300.0, spy=50.0, open_pnl=0.0, week_pnl=0, week_spy=0, week_n=0)},
        "total": dict(closed=2, open=0, wins=1, pnl=-300.0, spy=50.0, open_pnl=0.0, week_pnl=0, week_spy=0, week_n=0)},
        "trades": [dict(id="a", status="closed", type="put_spread_open", symbol="QQQ", qty=1, entry=2.0,
                        entry_date="2026-10-12", label="Put spreads", days=32, pnl=-400.0, R=-0.5,
                        edge=-450.0, intent=dict(expiry=EXP, short_strike=600, long_strike=590),
                        exit=dict(how="expired ITM", px=6.0))]}
    d = appview.build_scorecard(sc)
    assert d["edge"] == -350.0 and d["trades"][0]["desc"] == "QQQ 20261113 600/590P @ 2.00"


def test_publish_docs_end_to_end(tmp_path):
    class Pub:
        def __init__(self): self.docs = {}
        def publish(self, kind, doc): self.docs[kind] = json.loads(json.dumps(doc))   # must be JSON-safe
    fake = FakeBroker(acct(Position("SPY", "OPT", -1, 2.50, 1.60, EXP, 600.0, "P"),
                           Position("SPY", "OPT", 1, 0.50, 0.50, EXP, 590.0, "P")))
    b = Bridge(Config(state_dir=str(tmp_path)), Store(tmp_path / "t.db"), lambda ro: fake)
    pub = Pub()
    done = rm.publish_docs(b, pub, quote=lambda *a: None, closes=lambda s: CLOSES.get(s, []),
                           now=datetime(2026, 10, 12, 10, tzinfo=ZoneInfo("America/New_York")))
    assert "account" in done and pub.docs["account"]["income"][0]["symbol"] == "SPY"


def test_covered_call_row():
    a = build(acct(Position("KO", "STK", 100, 100, 100), Position("KO", "OPT", -1, 1.00, 0.50, EXP, 110.0, "C")))
    i = a["income"][0]
    assert i["kind"] == "cc" and i["captured"] == 0.5 and i["capital"] == 0.0 and i["distancePct"] == 10.0
