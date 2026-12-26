from datetime import datetime
from zoneinfo import ZoneInfo

from ibkr_bridge.broker import FakeBroker
from ibkr_bridge.config import Config
from ibkr_bridge.exits import ExitRules, plan_exits
from ibkr_bridge.models import AccountState, Position
from ibkr_bridge.service import Bridge
from ibkr_bridge.store import Store

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 10, 12, 10, 0, tzinfo=ET)
TODAY = NOW.date()
EXP_FAR, EXP_NEAR = "20261120", "20261030"     # 39 DTE / 18 DTE
no_quote = lambda *a: None


def st(*positions, cash=30_000.0):
    return AccountState("DU1", 30_000.0, cash, cash, list(positions))


def put(sym, exp, strike, qty, avg, mkt):
    return Position(sym, "OPT", qty, avg, mkt, exp, float(strike), "P")


def plan(state, orders=None, existing=None, quote=no_quote):
    return plan_exits(state, orders or [], existing or [], quote, TODAY, ExitRules())


def spread(short, long, exp=EXP_FAR):
    return st(put("SPY", exp, 600, -1, 2.50, short), put("SPY", exp, 590, 1, 0.50, long))       # credit 2.00


def test_a_spread_is_taken_at_half_its_credit():
    i = plan(spread(1.50, 0.50))[0][0]
    assert i["type"] == "put_spread_close" and (i["short_strike"], i["long_strike"]) == (600, 590)
    assert i["limit"] == 1.00 and i["meta"]["rule"] == "take"


def test_a_spread_is_closed_at_its_loss_line_and_near_expiry():
    assert plan(spread(7.00, 0.50))[0][0]["meta"]["rule"] == "loss"              # 6.50 against 2.00
    assert "18 DTE" in plan(spread(2.00, 0.50, EXP_NEAR))[0][0]["rationale"]


def test_spread_holds_when_no_rule_hit():
    s = spread(2.00, 0.50)
    intents, notes = plan(s)
    assert intents == [] and any("hold" in n for n in notes)


def test_naked_put_closed_at_21_dte():
    intents, _ = plan(st(put("KO", EXP_NEAR, 100, -1, 1.00, 0.80)))
    assert intents[0]["type"] == "option_close" and "DTE" in intents[0]["rationale"]


def test_naked_put_loss_stop_at_2x_credit():
    intents, _ = plan(st(put("KO", EXP_FAR, 100, -1, 1.00, 3.00)))   # loss 2.00 >= 2 x 1.00
    assert intents[0]["meta"]["rule"] == "loss"


def test_uses_quote_when_ibkr_has_no_price():
    s = st(put("KO", EXP_FAR, 100, -1, 1.00, 0.0))
    intents, _ = plan(s, quote=lambda *a: 0.40)
    assert intents and intents[0]["limit"] == 0.40
    _, notes = plan(s)                                     # and says so when neither has one
    assert any("no quote" in n for n in notes)


def test_shares_are_never_sold_by_these_rules():
    assert plan(st(Position("MSFT", "STK", 10, 100, 50)))[0] == []


def test_no_duplicate_close_while_one_is_pending():
    s = st(put("KO", EXP_NEAR, 100, -1, 1.00, 0.80))
    first, _ = plan(s)
    again, notes = plan(s, existing=first)
    assert again == [] and any("already pending" in n for n in notes)


# ---------------------------------------------------------- end to end
def test_the_swing_book_holds_what_the_system_bought_until_it_is_sold(tmp_path):
    fake = FakeBroker(st(Position("AAPL", "STK", 10, 100, 110)))                 # bought by the owner
    b = Bridge(Config(state_dir=str(tmp_path)), Store(tmp_path / "t.db"), lambda ro: fake)
    p = b.propose(dict(type="stock_buy", symbol="MSFT", qty=10, limit=100, stop=90), now=NOW)
    b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")
    fake.fill(p["id"]); b.refresh(now=NOW)
    fake.state.positions.append(Position("MSFT", "STK", 10, 100, 95))
    assert b.swing_positions() == {"MSFT": 10} and any(o["type"] == "STP" for o in fake.open_orders())
    assert b.exits(no_quote, now=NOW)["proposals"] == []                         # the desk or the stop ends it
    sell = b.propose(dict(type="stock_sell", symbol="MSFT", qty=10, limit=95, cancel_stops=True), now=NOW)
    b.approve(sell["id"], lambda *_: True, now=NOW, by="Owner")
    assert not any(o["type"] == "STP" for o in fake.open_orders())               # the stop left with the sale
    fake.fill(sell["id"]); b.refresh(now=NOW)
    assert b.swing_positions() == {}


# ---------------------------------------------------------- covered calls
from ibkr_bridge import risk as _risk
from ibkr_bridge.broker import describe as _describe
from ibkr_bridge.config import RiskLimits as _RL


def test_covered_call_must_be_fully_covered():
    cc = dict(type="cc_open", symbol="KO", qty=1, limit=1.0, expiry=EXP_FAR, strike=110)
    held = st(Position("KO", "STK", 150, 100, 102))
    assert _risk.check(cc, held, _RL(), 0, TODAY) == []
    assert any("not covered" in x for x in _risk.check({**cc, "qty": 2}, held, _RL(), 0, TODAY))   # 200 > 150
    assert any("not covered" in x for x in _risk.check(cc, held, _RL(), 0, TODAY, pending=[cc]))   # already pending
    assert any("not covered" in x for x in _risk.check(cc, st(), _RL(), 0, TODAY))                 # no shares = naked
    assert "covered by 100 shares" in _describe(cc)[0]


def test_covered_call_take_profit_and_no_loss_stop():
    short_call = Position("KO", "OPT", -1, 1.00, 0.40, EXP_FAR, 110.0, "C")
    intents, _ = plan(st(Position("KO", "STK", 100, 100, 108), short_call))
    assert intents[0]["type"] == "option_close" and intents[0]["right"] == "C"
    rallied = Position("KO", "OPT", -1, 1.00, 5.00, EXP_FAR, 110.0, "C")          # stock ran: no "loss stop"
    intents, notes = plan(st(Position("KO", "STK", 100, 100, 114), rallied))
    assert intents == [] and any("covered call" in n and "hold" in n for n in notes)
