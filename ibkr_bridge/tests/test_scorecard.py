from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from ibkr_bridge.broker import FakeBroker
from ibkr_bridge.config import Config
from ibkr_bridge.models import AccountState, Position
from ibkr_bridge.scorecard import build_trades, grade, render, run, summarize
from ibkr_bridge.service import Bridge
from ibkr_bridge.store import Store

ET = ZoneInfo("America/New_York")
D1 = datetime(2026, 10, 12, 10, 0, tzinfo=ET)    # open
D2 = datetime(2026, 10, 20, 10, 0, tzinfo=ET)    # close
TODAY = date(2026, 11, 24)                       # after the expiry
EXP = "20261120"


def spy(d):                                       # SPY +1% between the open and the close
    return 600.0 if d < D2.date() else 606.0


@pytest.fixture
def env(tmp_path):
    fake = FakeBroker(AccountState("DU1", 50_000, 50_000, 50_000, [Position("KO", "STK", 0, 0, 0)]))
    b = Bridge(Config(state_dir=str(tmp_path)), Store(tmp_path / "t.db"), lambda ro: fake)
    return b, fake, tmp_path


def trade(b, fake, intent, when, price=None):
    p = b.propose(intent, now=when)
    assert p["status"] == "proposed", p["message"]
    b.approve(p["id"], lambda *_: True, now=when, by="Owner")
    fake.fill(p["id"], price)
    b.refresh(now=when)
    return p["id"]


def scored(b, close_on, option_mid=lambda *a: None, last=lambda s: None):
    return {g["symbol"] + g["type"]: g for g in grade(build_trades(b.store), close_on, option_mid, last, TODAY)}


def test_closed_put_graded_against_same_money_in_spy(env):
    b, fake, _ = env
    trade(b, fake, dict(type="csp_open", symbol="KO", qty=1, limit=1.0, expiry=EXP, strike=100), D1, 1.0)
    fake.state.positions.append(Position("KO", "OPT", -1, 1.0, 0.5, EXP, 100.0, "P"))
    trade(b, fake, dict(type="option_close", symbol="KO", qty=1, limit=0.5, expiry=EXP, strike=100, right="P"),
          D2, 0.5)
    g = scored(b, lambda s, d: spy(d))["KOcsp_open"]
    assert g["status"] == "closed" and g["exit"]["how"] == "closed"
    assert g["pnl"] == 50.0 and g["capital"] == 10_000 and g["spy"] == 100.0 and g["edge"] == -50.0


def test_spread_expiring_worthless_and_itm(env):
    b, fake, _ = env
    sp = dict(type="put_spread_open", qty=1, limit=1.0, expiry=EXP, short_strike=600, long_strike=595)
    trade(b, fake, {**sp, "symbol": "SPY"}, D1, -1.0)               # IBKR reports combo credits negative
    trade(b, fake, {**sp, "symbol": "QQQ"}, D1, -1.0)
    prices = {"SPY": 610.0, "QQQ": 597.0}
    g = scored(b, lambda s, d: prices[s] if d == date(2026, 11, 20) else spy(d))
    win, loss = g["SPYput_spread_open"], g["QQQput_spread_open"]
    assert win["exit"]["how"] == "expired" and win["pnl"] == 100.0 and win["capital"] == 400.0
    assert loss["exit"]["how"] == "expired ITM" and loss["pnl"] == -200.0


def test_stop_out_detected_and_graded_in_R(env):
    b, fake, _ = env
    pid = trade(b, fake, dict(type="stock_buy", symbol="MSFT", qty=10, limit=100, stop=90), D1, 100.0)
    fake.fill_stop(pid, 85.0)
    assert b.refresh(now=D2)[0]["status"] == "stopped out"
    assert b.swing_positions() == {}
    g = scored(b, lambda s, d: spy(d))["MSFTstock_buy"]
    assert g["exit"]["how"] == "stopped" and g["pnl"] == -150.0 and g["R"] == -1.5
    graded = grade(build_trades(b.store), lambda s, d: spy(d), lambda *a: None, lambda s: None, TODAY)
    md = render(summarize(graded, TODAY), graded, TODAY)       # every trade type must render
    assert "10 MSFT @ 100.00" in md and "stopped" in md


def test_open_trade_marked_to_market_and_assumed_price_flagged(env):
    b, fake, _ = env
    trade(b, fake, dict(type="stock_buy", symbol="MSFT", qty=10, limit=100, stop=90), D1, None)   # no fill px
    g = scored(b, lambda s, d: spy(d), last=lambda s: 110.0)["MSFTstock_buy"]
    assert g["status"] == "open" and g["assumed"] and g["pnl"] == 100.0


def test_summary_says_small_samples_are_noise(env):
    b, fake, tmp = env
    trade(b, fake, dict(type="csp_open", symbol="KO", qty=1, limit=1.0, expiry=EXP, strike=100), D1, 1.0)
    r = run(b.store, tmp, lambda s, d: 100.0 if s == "KO" else spy(d), lambda *a: None, lambda s: None, TODAY)
    assert r["summary"]["total"]["closed"] == 1 and not r["summary"]["enough"]
    assert "noise, not evidence" in r["md"]
    assert (tmp / "scorecard.md").exists() and (tmp / "scorecard.json").exists()


def test_empty_scorecard():
    assert "No trades yet" in render(summarize([], TODAY), [], TODAY)



def _journal(tmp, b, rows):
    import json as _j
    b._journal_seen = None                          # the pass skips an unchanged file for 10 minutes
    (tmp / "journal").mkdir(exist_ok=True)
    (tmp / "journal" / "fills.json").write_text(_j.dumps({str(i): r for i, r in enumerate(rows)}))


def _sld(ref, qty, px, t, book="paper", side="SLD"):
    return dict(sec="STK", side=side, sym="KO", qty=qty, px=px, ref=ref, book=book, t=t)


def test_stop_fill_found_in_the_journal_closes_the_trade(env):
    """A paper bracket stop that fills while the watcher isn't watching must close the trade, not leave it 'open'
    at today's price. The journal keeps every execution, so the fill is found there."""
    b, fake, tmp = env
    pid = trade(b, fake, dict(type="stock_buy", symbol="KO", qty=10, limit=100.0, stop=90.0), D1, 100.0)
    _journal(tmp, b, [_sld(pid, 6, 90.0, "2026-10-15T15:00:00+00:00"), _sld(pid, 4, 89.0, "2026-10-15T15:00:01+00:00"),
                      _sld("someone-else", 10, 120.0, "2026-10-16T15:00:00+00:00")])
    out = b.reconcile_from_journal(now=D2)
    assert [o["id"] for o in out] == [pid]
    b._journal_seen = None
    assert b.reconcile_from_journal(now=D2) == []                    # logged once
    t = next(x for x in build_trades(b.store) if x["id"] == pid)
    assert t["exit"]["how"] == "stopped" and t["exit"]["px"] == round((6 * 90.0 + 4 * 89.0) / 10, 4)
    assert t["exit"]["ts"].startswith("2026-10-15")                  # dated at the fill, not at the reconcile


def test_journal_partial_stop_or_earlier_system_sell_is_left_alone(env):
    b, fake, tmp = env
    a = trade(b, fake, dict(type="stock_buy", symbol="KO", qty=10, limit=100.0, stop=90.0), D1, 100.0)
    _journal(tmp, b, [_sld(a, 10, 100.0, "2026-10-12T14:00:00+00:00", side="BOT"),  # the buy's own fill, same id
                      _sld(a, 4, 90.0, "2026-10-15T15:00:00+00:00")])
    assert b.reconcile_from_journal(now=D2) == []                    # only part sold by its stop
    _journal(tmp, b, [_sld(a, 10, 90.0, "2026-10-15T15:00:00+00:00", book="real")])
    assert b.reconcile_from_journal(now=D2) == []                    # a real-account fill never closes paper
    fake.state.positions[0] = Position("KO", "STK", 10, 100.0, 100.0)
    trade(b, fake, dict(type="stock_sell", symbol="KO", qty=10, limit=110.0), datetime(2026, 10, 13, 10, 0, tzinfo=ET),
          110.0)
    _journal(tmp, b, [_sld(a, 10, 90.0, "2026-10-15T15:00:00+00:00")])
    assert b.reconcile_from_journal(now=D2) == []                    # the system's sale filled first


def test_journal_sell_proposed_before_but_filled_after_the_stop(env):
    """Judged by when the system sell FILLED (New York proposal times vs UTC journal times), not when it was made."""
    b, fake, tmp = env
    a = trade(b, fake, dict(type="stock_buy", symbol="KO", qty=10, limit=100.0, stop=90.0), D1, 100.0)
    fake.state.positions[0] = Position("KO", "STK", 10, 100.0, 100.0)
    s = b.propose(dict(type="stock_sell", symbol="KO", qty=10, limit=110.0), now=datetime(2026, 10, 13, 10, 0, tzinfo=ET))
    b.approve(s["id"], lambda *_: True, now=datetime(2026, 10, 13, 10, 0, tzinfo=ET), by="Owner")
    fake.fill(s["id"], 110.0)
    b.refresh(now=datetime(2026, 10, 16, 10, 0, tzinfo=ET))           # fills after the stop below
    _journal(tmp, b, [_sld(a, 10, 90.0, "2026-10-15T15:00:00+00:00")])
    assert [o["id"] for o in b.reconcile_from_journal(now=D2)] == [a]


def test_journal_real_stop_fill_rings_only_when_recent(env):
    b, fake, tmp = env
    rang = []
    b.notify = lambda title, body, sym=None: rang.append(title)
    a = trade(b, fake, dict(type="stock_buy", symbol="KO", qty=10, limit=100.0, stop=90.0), D1, 100.0)
    c = trade(b, fake, dict(type="stock_buy", symbol="KO", qty=5, limit=100.0, stop=90.0), D1, 100.0)
    b.is_live = lambda it: True                                       # now treat the buys as real money
    _journal(tmp, b, [_sld(a, 10, 90.0, "2026-10-15T15:00:00+00:00", book="real"),
                      _sld(c, 5, 90.0, "2026-10-20T13:30:00+00:00", book="real")])
    out = b.reconcile_from_journal(now=datetime(2026, 10, 20, 14, 0, tzinfo=timezone.utc))
    assert {o["id"] for o in out} == {a, c}
    assert rang == ["Stop filled: KO 5 @ 90.00"]                      # the older one is corrected quietly


def test_journal_pass_skips_an_unchanged_file(env):
    b, fake, tmp = env
    a = trade(b, fake, dict(type="stock_buy", symbol="KO", qty=10, limit=100.0, stop=90.0), D1, 100.0)
    (tmp / "journal").mkdir(exist_ok=True)
    (tmp / "journal" / "fills.json").write_text("{}")
    assert b.reconcile_from_journal(now=D2) == []
    import json as _j, os
    fp = tmp / "journal" / "fills.json"
    st = fp.stat()
    fp.write_text(_j.dumps({"1": _sld(a, 10, 90.0, "2026-10-15T15:00:00+00:00")}))
    os.utime(fp, (st.st_atime, st.st_mtime))                         # same mtime: skipped for 10 minutes
    assert b.reconcile_from_journal(now=D2) == []
    assert [o["id"] for o in b.reconcile_from_journal(now=D2 + timedelta(minutes=11))] == [a]
