"""Real money is off by default, the two accounts never mix, and every request from the app gets one answer."""
import json
import os
import time
from datetime import datetime
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest

from ibkr_bridge import brake, live, risk, sending
from ibkr_bridge.broker import FakeBroker, LiveAccountRefused, describe
from ibkr_bridge.config import Config, LiveConfig, load_config
from ibkr_bridge.models import AccountState, Position
from ibkr_bridge.service import Bridge
from ibkr_bridge.store import Store

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 10, 14, 10, 0, tzinfo=ET)
REAL = "U7654321"
BUY = dict(type="stock_buy", symbol="MSFT", qty=10, limit=480.0, stop=470.0, account="live", purpose="sleeve",
           meta={"strategy": "swingdesk"})


@pytest.fixture
def desk(tmp_path):
    """A bridge with a paper account and a real one that holds 10 KO."""
    cfg = Config(state_dir=str(tmp_path))
    cfg.live = LiveConfig(enabled=True, sleeve_enabled=True, account=REAL)
    paper = FakeBroker(AccountState("DU1", 100_000, 100_000, 100_000, []))
    real = FakeBroker(AccountState(REAL, 50_000, 40_000, 40_000, [Position("KO", "STK", 10, 60, 70)]), live=True)
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(
        {"all_positions": [dict(symbol="KO", sec_type="STK", qty=10, account=REAL)]}))
    return NS(bridge=Bridge(cfg, Store(tmp_path / "t.db"), lambda ro: paper, lambda ro, acct=None: real),
              paper=paper, real=real, state=tmp_path)


class App:
    """The app's requests and the answers it gets."""

    def __init__(self, *rows):
        self.rows, self.answers = list(rows), {}

    def requests_pending(self):
        return [r for r in self.rows if r["id"] not in self.answers]

    def request_done(self, rid, status, message, pid):
        assert rid not in self.answers, "answered twice"
        self.answers[rid] = (status, message)

    def publish(self, kind, doc):
        pass


def quotes(bid):
    return lambda syms: {s: {"bid": bid, "last": bid} for s in syms}


# ---------------------------------------------------------------- the switch
def test_real_money_is_off_by_default(tmp_path):
    cfg = Config(state_dir=str(tmp_path))
    assert not cfg.live.enabled and not cfg.live.sleeve_enabled and cfg.live.account is None
    assert "live trading is off" in risk.check_live(BUY, AccountState(REAL, 1, 1, 1), cfg.live, "swingdesk", 0,
                                                    NOW.date())[0]


def test_the_state_folder_cannot_switch_it_on(tmp_path):
    (tmp_path / "overrides.json").write_text(json.dumps({"live": {"enabled": True, "account": "U1"}}))
    settings = tmp_path / "ibkr.json"
    settings.write_text(json.dumps({"state_dir": str(tmp_path)}))
    assert load_config(str(settings)).live.enabled is False


def test_it_needs_the_id_of_a_real_account(tmp_path):
    settings = tmp_path / "ibkr.json"
    settings.write_text(json.dumps({"state_dir": str(tmp_path), "live": {"enabled": True, "account": "DU123"}}))
    with pytest.raises(SystemExit):
        load_config(str(settings))


def test_the_two_accounts_never_mix(desk):
    with pytest.raises(LiveAccountRefused):
        desk.paper.place(BUY, "x")
    with pytest.raises(LiveAccountRefused):
        desk.real.place({**BUY, "account": "paper"}, "y")
    assert risk.check(BUY, AccountState("DU1", 100_000, 100_000, 100_000), desk.bridge.cfg.risk, 0, NOW.date())
    assert describe(BUY)[0].startswith("LIVE ACCOUNT")


# ---------------------------------------------------------------- Sell now
def test_sell_now_sells_the_position_just_under_the_bid(desk):
    msg = live.sell_now(desk.bridge, "ko", quotes=quotes(70.0), rid="r1")
    (p,) = desk.bridge.store.list(limit=10)
    it = p["intent"]
    assert (it["type"], it["symbol"], it["qty"], it["limit"], it["ibkr_account"]) == ("stock_sell", "KO", 10, 69.86, REAL)
    assert it["cancel_stops"] and list(desk.real.orders) == [p["id"]] and not desk.paper.orders and "SELL 10 KO" in msg


def test_one_request_makes_one_sale(desk):
    """The server stopped before it could answer: the app's request is still there after the restart."""
    for _ in range(2):
        live.sell_now(desk.bridge, "KO", quotes=quotes(70.0), rid="r1")
    assert len(desk.bridge.store.list(limit=10)) == len(desk.real.orders) == 1


def test_sell_now_can_sell_a_part_and_keeps_the_stops(desk):
    live.sell_now(desk.bridge, "KO", "4", quotes=quotes(70.0))
    it = desk.bridge.store.list(limit=10)[0]["intent"]
    assert it["qty"] == 4 and it["keep_qty"] == 6 and not it["cancel_stops"]


@pytest.mark.parametrize("sym,note,bid,why", [("MSFT", None, 480.0, "no MSFT shares"), ("KO", "0", 70.0, "nothing to sell"),
                                              ("KO", None, 0, "no live price")])
def test_sell_now_says_why_it_cannot_sell(desk, sym, note, bid, why):
    with pytest.raises(ValueError, match=why):
        live.sell_now(desk.bridge, sym, note, quotes=quotes(bid))
    assert not desk.real.orders


# ---------------------------------------------------------------- requests
def test_every_request_is_answered_also_after_one_that_fails(desk, monkeypatch):
    monkeypatch.setattr("ibkr_bridge.analysis_run.request", lambda cfg, remote, sym: f"{sym}: up")
    app = App(dict(id="old", kind="deep", symbol="KO"), dict(id="none", symbol="KO"),
              dict(id="sell", kind="sell_now", symbol="CAT"), dict(id="read", kind="analyze", symbol="MSFT"))
    assert dict(live.process_requests(desk.bridge, app, now=NOW)) == dict(old="error", none="error", sell="error",
                                                                          read="analyze")
    assert app.answers["old"] == ("error", "this version of the server doesn't know the request 'deep'")
    assert "no CAT shares" in app.answers["sell"][1] and app.answers["read"] == ("done", "MSFT: up")


def test_protect_takes_the_urgent_requests_and_the_watcher_the_rest(desk, monkeypatch):
    monkeypatch.setattr(live, "_handle", lambda bridge, remote, r, now: r["kind"])
    kinds = [*live.OWN_PROCESS, *live.AT_ONCE, *live.KILL_SWITCH]
    rows = [dict(id=k, kind=k) for k in kinds]
    urgent = live.process_requests(desk.bridge, App(*rows), now=NOW, only=live.URGENT_KINDS)
    rest = live.process_requests(desk.bridge, App(*rows), now=NOW, skip=live.URGENT_KINDS)
    assert {k for k, _ in urgent} == set(live.URGENT_KINDS) and sorted(k for k, _ in urgent + rest) == sorted(kinds)


def test_a_sale_that_is_being_looked_up_is_answered_later(desk, monkeypatch):
    def unknown(*a, **k):
        raise sending.Unconfirmed("being looked up at IBKR")
    monkeypatch.setattr(live, "sell_now", unknown)
    app = App(dict(id="r1", kind="sell_now", symbol="KO"))
    assert live.process_requests(desk.bridge, app, now=NOW) == [] and app.answers == {}


@pytest.mark.parametrize("row,args", [
    (dict(kind="ask", symbol="KO", note="why?"), ["ai", "ask", "KO", "why?"]),
    (dict(kind="ask", has_image=True), ["ai", "ask", "GENERAL", "--image"]),
    (dict(kind="chain", symbol="KO", note="2026-11-20"), ["chain", "KO", "--expiry", "2026-11-20"]),
    (dict(kind="check_trade", symbol="KO", note="long|buy 5|now"), ["tradecheck", "KO", "--horizon", "long", "--note",
                                                                    "buy 5|now"])])
def test_slow_requests_get_one_process_that_answers_itself(desk, monkeypatch, row, args):
    started = []
    monkeypatch.setattr(live.subprocess, "Popen", lambda cmd, **k: started.append(cmd))
    app = App(dict(row, id="r1"))
    for _ in range(2):                                   # the request stays open while the process works
        live.process_requests(desk.bridge, app, now=NOW)
    assert [c[3:] for c in started] == [[*args, "--rid", "r1"]] and app.answers == {}


def test_a_scan_that_never_answers_ends_with_an_error(desk, monkeypatch):
    started = []
    monkeypatch.setattr("ibkr_bridge.scan.start", lambda cfg, rid: started.append(rid) or ("pending", ""))
    app = App(dict(id="r1", kind="scan"))
    live.process_requests(desk.bridge, app, now=NOW)
    live.process_requests(desk.bridge, app, now=NOW)
    assert started == ["r1"] and app.answers == {}
    mark = desk.state / "swingdesk" / "scanning" / "r1"
    old = time.time() - live.SCAN_MAX_S - 1
    os.utime(mark, (old, old))
    live.process_requests(desk.bridge, app, now=NOW)
    assert app.answers["r1"][0] == "error" and "tap Scan now again" in app.answers["r1"][1] and not mark.exists()


def test_only_a_request_lifts_the_loss_brake(desk):
    limit = desk.bridge.cfg.live.brake_drawdown
    brake.update(desk.state, 100_000, limit, NOW)
    brake.update(desk.state, 100_000 * (1 - limit) - 1, limit, NOW)
    assert brake.on(desk.state)
    app = App(dict(id="r1", kind="resume_live"))
    live.process_requests(desk.bridge, app, now=NOW)
    assert app.answers["r1"][0] == "done" and not brake.on(desk.state)


def test_the_controls_page_is_shown_again_after_a_refused_change(desk, monkeypatch):
    from ibkr_bridge import sysctl
    shown = []
    monkeypatch.setattr(sysctl, "publish_controls", lambda *a: shown.append(1))
    app = App(dict(id="r1", kind="control", note=json.dumps(dict(what="limit", name="newNames", value=99))))
    live.process_requests(desk.bridge, app, now=NOW)
    assert app.answers["r1"][0] == "error" and shown == [1]
