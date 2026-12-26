"""The event calendar: expected and past moves, the macro window, the morning push, the run (offline)."""
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from ibkr_bridge import events as ev
from ibkr_bridge import universe
from ibkr_bridge.config import Config

ET = ZoneInfo("America/New_York")
TODAY = date(2026, 10, 21)


def test_implied_move_from_atm_straddle():
    calls = [dict(strike=k, bid=b, ask=b + .2, last=0) for k, b in ((90, 10.0), (100, 4.0), (110, 1.0))]
    puts = [dict(strike=k, bid=b, ask=b + .2, last=0) for k, b in ((90, 1.0), (100, 3.0), (110, 10.0))]
    assert ev.implied_move(101, calls, puts) == round((4.1 + 3.1) / 101, 4)
    assert ev.implied_move(100, [], puts) is None


def test_reaction_after_close_and_before_open():
    closes = [("2026-07-28", 100.0), ("2026-07-29", 110.0), ("2026-07-30", 99.0), ("2026-07-31", 100.0)]
    assert round(ev.reaction(closes, "2026-07-29", True), 3) == -0.1          # reported after the close
    assert round(ev.reaction(closes, "2026-07-29", False), 3) == 0.1         # before the open
    avg, moves = ev.avg_move(closes, [("2026-07-29", True), ("2026-07-30", False)])
    assert moves == [-0.1, -0.1] and avg == 0.1


def test_the_macro_window_and_the_options_expiry():
    m = ev.macro_events(date(2027, 2, 24))
    assert [(x["kind"], x["title"]) for x in m] == [("pce", "US PCE (January)"), ("jobs", "US jobs report (February)"),
                                                    ("cpi", "US CPI (February)"), ("fomc", "FOMC decision + projections")]
    assert m[-1]["impact"] == "high"
    assert ev.options_expiry(2026, 11) == date(2026, 11, 20) and ev.options_expiry(2027, 1) == date(2027, 1, 15)
    dec = [x for x in ev.macro_events(date(2026, 12, 10)) if x["kind"] == "opex"]
    assert [(x["date"], x["title"]) for x in dec] == [("2026-12-18", "Quarterly options expiry")]


def test_near_and_morning_alert():
    doc = dict(macro=[dict(date="2026-10-28", time="14:00", kind="fomc", title="FOMC decision", impact="high")], earnings=[
        dict(symbol="MSFT", date="2026-10-28", when="after close", held=True, impliedMove=0.05, avgMove=0.08),
        dict(symbol="CAT", date="2026-10-29", when="before open", held=False, impliedMove=0.04)])
    hits = ev.near(doc, "MSFT", date(2026, 10, 27), date(2026, 10, 30))
    assert {h.get("kind") or h.get("symbol") for h in hits} == {"fomc", "MSFT"}
    title, body = ev.morning_alert(doc, date(2026, 10, 28))
    assert "FOMC" in title and "MSFT★ ±5.0% (avg 8.0%)" in body and "CAT ±4.0%" in body


def test_run_builds_the_page(tmp_path, monkeypatch):
    monkeypatch.setattr(universe, "members", lambda: ["MSFT", "KO", "SPY"])
    monkeypatch.setattr(ev, "WATCHLIST", ("KO",))
    cfg = Config(state_dir=str(tmp_path))
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({"account": {"positions": [
        dict(symbol="CAT", sec_type="STK", qty=1), dict(symbol="VTI", sec_type="STK", qty=1)]}}))
    dates = {"MSFT": dict(symbol="MSFT", date="2026-10-21", afterClose=True, epsEst=1.0, past=[]),
             "CAT": dict(symbol="CAT", date="2026-10-22", afterClose=True, epsEst=2.0, past=[]), "KO": None}
    asked, moves = [], []

    def run(hour, move):
        return ev.run(cfg, now=datetime(2026, 10, 21, hour, 30, tzinfo=ET), log=lambda *a: None,
                      fetch=lambda s, t: asked.append(s) or dates[s], moves=lambda s, i, t: moves.append(s) or move)
    d = run(8, {"impliedMove": 0.05})
    assert sorted(asked) == ["CAT", "KO", "MSFT"]        # funds have no report
    assert moves == ["CAT", "MSFT"]                      # the names of the account first
    assert [e["symbol"] for e in d["earnings"]] == ["MSFT", "CAT"] and d["earnings"][0]["impliedMove"] == 0.05
    assert d["earnings"][1]["held"] and d["earnings"][1]["why"] == ["held"] and d["earnings"][0]["why"] == ["list"]
    assert ev.load(tmp_path)["earnings"] == d["earnings"]
    run(9, {"reported": True})
    assert len(asked) == 3 and moves == ["CAT", "MSFT", "MSFT"]     # dates from the cache; a report due today is read again


def test_a_recent_order_puts_its_symbol_on_the_calendar(tmp_path):
    now = datetime.now(ET)

    class Store:
        def list(self, limit):
            return [dict(created_at=(now - timedelta(days=d)).isoformat(), intent=dict(symbol=s))
                    for d, s in ((1, "ADBE"), (ev.ORDER_DAYS + 1, "ORCL"))]
    names = ev.universe(tmp_path, store=Store())
    assert names["ADBE"] == {"order"} and "ORCL" not in names
