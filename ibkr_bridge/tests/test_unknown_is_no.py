"""A check that can't run: no new trade goes out, and sales, closes and stops still do. A damaged file is never read as
"nothing is set"."""
from datetime import timedelta

import pytest

from ibkr_bridge import (brake, control, corrisk, files, mind, overlimit, regime, report, standing, sysctl, yourcall)
from ibkr_bridge.models import Position
from ibkr_bridge.tests.test_control import BUY, NOW, R, bridge

REAL = dict(BUY, account="live", purpose="sleeve")
SELL = dict(type="stock_sell", symbol="AAPL", qty=10, limit=99, account="live", purpose="sleeve",
            meta={"asked": True}, rationale="t")
HELD = [Position("AAPL", "STK", 10, 90, 100)]


def boom(*a, **k):
    raise RuntimeError("boom")


CHECKS = [(control, "violation", "whether new trades are paused"), (sysctl, "violation", "what is switched off"),
          (regime, "violation", "the market status"), (report, "cut_reason", "the report card"),
          (corrisk, "violation", "the one-bet rule"), (mind, "conflict", "the thesis")]


@pytest.mark.parametrize("module, name, what", CHECKS)
def test_a_check_that_fails_stops_the_buy_not_the_sale(tmp_path, monkeypatch, module, name, what):
    b, _, live = bridge(tmp_path, live_positions=HELD)
    monkeypatch.setattr(module, name, boom)
    p = b.propose(REAL, now=NOW)
    assert p["status"] == "rejected" and f"couldn't check {what} (boom)" in p["message"]
    s = b.propose(SELL, now=NOW)
    assert s["status"] == "proposed", s["message"]
    assert b.approve(s["id"], lambda *_: True, now=NOW, by="Owner")["status"] == "submitted"


@pytest.mark.parametrize("module, name, what", CHECKS)
def test_at_the_tap_the_order_waits_until_it_can_be_checked(tmp_path, monkeypatch, module, name, what):
    b, _, live = bridge(tmp_path, live_positions=[])
    p = b.propose(REAL, now=NOW)
    with monkeypatch.context() as m:
        m.setattr(module, name, boom)
        with pytest.raises(ValueError, match=f"couldn't check {what}.*still waits in Orders"):
            b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")
    assert b.store.get(p["id"])["status"] == "proposed" and not live.orders
    assert b.approve(p["id"], lambda *_: True, now=NOW, by="Owner")["status"] == "submitted"


@pytest.mark.parametrize("name", ["control.json", "ai/sysctl.json", "pulse/regime.json",
                                  "evidence/cut.json", "ibkr_live_snapshot.json", "mind/minds.json"])
@pytest.mark.parametrize("text", ['{"live": {"pau', "", "[]"])
def test_a_damaged_file_stops_the_buy_not_the_sale(tmp_path, name, text):
    b, _, live = bridge(tmp_path, live_positions=HELD)
    path = mind._path(tmp_path) if name.startswith("mind/") else tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    p = b.propose(dict(REAL, meta={"strategy": "swingdesk"}), now=NOW)
    assert p["status"] == "rejected", p
    s = b.propose(SELL, now=NOW)
    assert s["status"] == "proposed", s["message"]


def test_neither_a_tap_nor_a_good_score_sends_a_buy_that_was_not_checked():
    line = overlimit.unknown("the one-bet rule", "too much of one bet")
    assert yourcall.is_hard(line) and not overlimit.is_soft(line)


def test_pause_resume_and_the_kill_switch_work_with_a_damaged_file(tmp_path):
    b, broker, _ = bridge(tmp_path, HELD)
    (tmp_path / "control.json").write_text('{"paper": {"pau')
    assert control.paused(tmp_path, True) and control.paused(tmp_path, False)
    r = R()
    status, msg = control.process(b, r, dict(id="r1", kind="close_all", symbol="paper"), NOW)
    assert status == "done" and "sent 1 close(s)" in msg and len(broker.orders) == 1
    control.set_pause(tmp_path, "paper", False, NOW)
    assert not control.paused(tmp_path, False)
    assert control.paused(tmp_path, True)    # the other side: paused until the owner resumes it


def test_a_damaged_brake_is_on_until_the_owner_resumes_it(tmp_path):
    b, _, _ = bridge(tmp_path, live_positions=HELD)
    (tmp_path / "live_brake.json").write_text("{")
    assert brake.on(tmp_path)
    assert "live_brake.json can't be read" in str(b.propose(REAL, now=NOW)["intent"]["meta"])     # as for any brake
    assert b.propose(SELL, now=NOW)["status"] == "proposed"
    assert brake.update(tmp_path, 100_000, 0.3, NOW)["on"]
    brake.resume(tmp_path, 100_000, NOW)
    assert not brake.on(tmp_path)


def test_a_damaged_switch_file_is_not_overwritten_and_the_controls_still_show(tmp_path):
    path = sysctl._path(tmp_path)
    path.write_text('{"switches": {"crash": ')
    with pytest.raises(files.Unreadable):
        sysctl.set_switch(tmp_path, "stop_check", False, "Owner (app)")
    assert path.read_text() == '{"switches": {"crash": '
    control.set_pause(tmp_path, "live", True, NOW)
    doc = sysctl.controls_doc(tmp_path)
    assert doc["kill"]["live"]["paused"] and "can't be read" in doc["log"][0]["what"]


def test_a_damaged_budget_stops_automatic_buys_only(tmp_path, monkeypatch):
    b, _, _ = bridge(tmp_path)
    (tmp_path / "standing.json").write_text("{")
    monkeypatch.setattr(standing, "rule_for", lambda *a: "ladders")
    rule, why = standing.check(b.cfg, b.store, dict(id="x", intent=REAL), NOW)
    assert "can't be read" in why
    sale = dict(id="y", intent=SELL)
    assert standing.check(b.cfg, b.store, sale, NOW) == ("ladders", None)
    standing.record(b.cfg, sale, "exits", NOW)


def test_the_one_bet_rule_needs_prices(tmp_path, monkeypatch):
    b, _, _ = bridge(tmp_path, live_positions=[])
    monkeypatch.setattr(corrisk, "_fetch", lambda symbols: {})
    p = b.propose(REAL, now=NOW)
    assert p["status"] == "rejected" and "no prices for MSFT" in p["message"]
    monkeypatch.setattr(corrisk, "_fetch", boom)
    assert corrisk.closes(tmp_path, ["MSFT"], NOW.date()) == {"MSFT": {}}       # a slow Yahoo doesn't hold up every tap
    monkeypatch.setattr(corrisk, "ASK_AGAIN_S", 0)
    monkeypatch.setattr(corrisk, "_fetch", lambda symbols:
                        {s: {f"2026-09-{d:02d}": 100.0 for d in range(1, 30)} for s in symbols})
    a = corrisk.assess(REAL, tmp_path, dict(account=dict(net_liq=100_000)), now=NOW + timedelta(minutes=1))
    assert a["groupPct"] == 0                                                  # a failed download is asked again
