"""Decision rounds (rounds.py): every holding gets a decision, carried out through the same door as everything else."""
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest

from ibkr_bridge import agent, ai, chatops, decisions, handsoff, mind, rounds, sysctl, tempo, trust

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 1, 10, 12, tzinfo=ET)


def at(h, m, day=1):
    return datetime(2026, 12, day, h, m, tzinfo=ET)


# ---------------------------------------------------------------- when
def test_three_rounds_a_day_each_in_its_window(tmp_path):
    assert [(n, t.strftime("%H:%M")) for n, t in rounds.slots(NOW)] == [("open", "10:10"), ("mid", "12:45"),
                                                                        ("late", "15:05")]
    assert rounds.due(tmp_path, at(10, 9)) is None and rounds.due(tmp_path, at(10, 10)) == "open"
    assert rounds.due(tmp_path, at(10, 50)) is None and rounds.due(tmp_path, at(15, 6)) == "late"


def test_half_days_and_holidays():
    assert [n for n, _ in rounds.slots(datetime(2026, 11, 27, 10, tzinfo=ET))] == ["open", "late"]
    assert rounds.slots(datetime(2026, 11, 27, 10, tzinfo=ET))[1][1].strftime("%H:%M") == "12:05"
    assert rounds.slots(datetime(2026, 11, 26, 10, tzinfo=ET)) == []
    assert rounds.slots(datetime(2026, 12, 5, 10, tzinfo=ET)) == []


def test_a_round_is_started_at_most_three_times_ten_minutes_apart(tmp_path):
    rounds.start(tmp_path, "open", at(10, 10))
    assert rounds.due(tmp_path, at(10, 15)) is None and rounds.due(tmp_path, at(10, 21)) == "open"
    rounds.start(tmp_path, "open", at(10, 21))
    rounds.start(tmp_path, "open", at(10, 32))
    assert rounds.due(tmp_path, at(10, 48)) is None                       # third start was the last


def test_a_finished_round_is_not_started_again_and_the_switch_stops_them(tmp_path):
    rounds._mark(tmp_path, NOW, "open").write_text(json.dumps(dict(tries=1, ok=True)))
    assert rounds.due(tmp_path, at(10, 30)) is None
    sysctl.set_switch(tmp_path, "rounds", False, "Owner (app)")
    assert rounds.due(tmp_path, at(12, 50)) is None and rounds.missed(tmp_path, at(18, 0)) == []


def test_missed_rounds_are_named_but_not_from_before_the_first_start(tmp_path):
    assert rounds.missed(tmp_path, at(18, 0)) == []                       # never ran here: nothing was due
    rounds.due(tmp_path, at(11, 0))                                       # rounds start to exist at 11:00
    assert rounds.missed(tmp_path, at(18, 0)) == ["mid", "late"]
    rounds._mark(tmp_path, NOW, "mid").write_text(json.dumps(dict(ok=True, done=True)))
    assert rounds.missed(tmp_path, at(15, 0)) == []
    from ibkr_bridge import jobhealth
    assert "late" in jobhealth.rounds_check(tmp_path, at(18, 0))


# ---------------------------------------------------------------- what may be decided
def snap(tmp_path, *pos, orders=()):
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(dict(
        all_positions=[dict(symbol=s, qty=q, avg_cost=a, market_price=p, account=ac, sec_type="STK")
                       for s, q, a, p, ac in pos], open_orders=list(orders), at=NOW.isoformat())))


class Store:
    def __init__(self, rows=()):
        self.rows = {p["id"]: p for p in rows}

    def list(self, statuses=None, limit=0):
        return [p for p in self.rows.values() if not statuses or p["status"] in statuses]

    def get(self, i):
        return self.rows.get(i)

    def events_for(self, pid=None, kind=None, *a, **k):
        return [dict(detail="confirmed by Owner")] if kind == "approved" and pid in self.by_owner else []

    by_owner = ()

    def set_status(self, i, s, msg=""):
        self.rows[i].update(status=s, message=msg)


def bridge(tmp_path, rows=()):
    from ibkr_bridge.config import AIConfig
    return NS(cfg=NS(state_path=tmp_path, ai=AIConfig()), store=Store(rows))


@pytest.fixture
def door(monkeypatch, tmp_path):
    """ai.place_orders -> proposals in the store, with what the round asked for."""
    asked = []

    def place(br, orders, question, state):
        lines = []
        for o in orders:
            asked.append(o)
            pid = f"p{len(br.store.rows)}"
            br.store.rows[pid] = dict(id=pid, status="proposed", created_at=NOW.isoformat(), updated_at=NOW.isoformat(),
                                      expires_at=(NOW + timedelta(hours=6)).isoformat(), message=None,
                                      intent=dict(type="stock_sell" if o["action"] == "sell" else "stock_buy",
                                                  account="live",
                                                  symbol=o["symbol"], qty=o.get("qty") or 1, limit=o.get("limit"),
                                                  meta=dict(strategy=o["strategy"], **(o.get("meta_extra") or {})),
                                                  **(o.get("intent_extra") or {})))
            lines.append(f"{o['action'].upper()} {o['symbol']}")
        return lines
    monkeypatch.setattr(ai, "place_orders", place)
    monkeypatch.setattr(rounds, "_last", lambda s, sym: {"AMZN": 100.0, "GOOGL": 600.0}.get(sym))
    monkeypatch.setattr(rounds, "ownership", lambda *a: (False, False))
    return asked


HOLD = [dict(symbol="AMZN", qty=10.0, last=100.0, by_owner=False, newPosition=False, accounts=["U1"]),
        dict(symbol="GOOGL", qty=1.5, last=600.0, by_owner=False, newPosition=False, accounts=["U1"])]


def h(sym, action, **k):
    return dict(symbol=sym, action=action, why="because", confidence=0.6, **k)


def test_clean_keeps_only_real_holdings_and_real_numbers():
    d = rounds.clean(dict(holdings=[h("AMZN", "trim", qty=4, limit=100.0), h("HD", "sell"), h("amzn", "sell"),
                                    h("GOOGL", "sell")]), HOLD)
    assert [(r["symbol"], r["action"], r.get("qty")) for r in d["holdings"]] == [("AMZN", "trim", 4), ("GOOGL", "sell", 1)]
    assert d["holdings"][0]["limit"] == 99.5 and d["missing"] == []


@pytest.mark.parametrize("row", [h("AMZN", "trim"), h("AMZN", "trim", qty=0), h("AMZN", "trim", qty=11),
                                 h("AMZN", "trim", qty="x"),
                                 h("AMZN", "raise_stop", stop=101), h("AMZN", "raise_stop"),
                                 h("AMZN", "raise_stop", stop=-3),
                                 h("AMZN", "short"), h("AMZN", None)])
def test_an_unusable_action_becomes_a_hold_never_a_guess(row):
    assert rounds.clean(dict(holdings=[row]), HOLD)["holdings"][0]["action"] == "hold"


def test_a_sell_limit_far_from_the_price_is_not_used():
    for lim in (50.0, 97.5, 100.0, 105.0, 140.0, None, "nan"):                  # never above what fills at once
        r = rounds.clean(dict(holdings=[h("AMZN", "sell", limit=lim)]), HOLD)["holdings"][0]
        assert r["limit"] == 99.5, lim
    assert rounds.clean(dict(holdings=[h("AMZN", "sell", limit=98.5)]), HOLD)["holdings"][0]["limit"] == 98.5
    nolast = [dict(HOLD[0], last=None)]
    assert rounds.clean(dict(holdings=[h("AMZN", "sell", limit=98.5)]), nolast)["holdings"][0]["action"] == "hold"


def test_a_trim_of_everything_is_a_sell():
    assert rounds.clean(dict(holdings=[h("AMZN", "trim", qty=10)]), HOLD)["holdings"][0]["action"] == "sell"


def test_missing_holdings_are_listed():
    assert rounds.clean({}, HOLD)["missing"] == ["AMZN", "GOOGL"] and rounds.clean("nonsense", HOLD)["missing"] == ["AMZN",
                                                                                                                    "GOOGL"]


def test_buys_are_limited_and_need_a_stop_under_the_lowest_bid():
    b = lambda s, l=(10, 9.5), st=9: dict(symbol=s, limits=list(l), stop=st, why="x")
    d = rounds.clean(dict(buys=[b("A"), b("B", st=9.6), b("C", l=()), b("A"), b("D"), b("E"), b("SPY 1")]), HOLD)
    assert [x["symbol"] for x in d["buys"]] == ["A", "D", "E"]          # every one the owner's call
    many = rounds.clean(dict(buys=[b(x) for x in "FGHJKLMNP"]), HOLD)
    assert len(many["buys"]) == rounds.MAX_BUYS == 5


def test_the_book_leaves_out_what_is_not_the_rounds(tmp_path):
    snap(tmp_path, ("AMZN", 10, 95, 100, "U1"), ("VTI", 10, 100, 101, "U1"), ("BND", 10, 50, 51, "U1"),
         ("CVX", 0.5, 100, 101, "U1"), ("KO", 5, 100, 101, "U1"))
    handsoff.set_symbol(tmp_path, "KO", True)
    mine, rest = rounds.book(bridge(tmp_path), tmp_path, NOW)
    assert [m["symbol"] for m in mine] == ["AMZN"]
    assert {r["symbol"]: r["what"] for r in rest if r["symbol"] != "KO"} == {
        "VTI": "long-term fund", "BND": "long-term fund", "CVX": "less than one share"}
    assert "KO" in {r["symbol"] for r in rest}


# ---------------------------------------------------------------- carrying it out
def go(tmp_path, door, dec, mine=None, rows=()):
    b = bridge(tmp_path, rows)
    d = rounds.clean(dec, mine or HOLD)
    return b, d, rounds.carry_out(b, None, d, mine or HOLD, "open", NOW, log=lambda *a: None)


def test_a_sale_leaves_the_stop_working_until_it_fills(tmp_path, door):
    go(tmp_path, door, dict(holdings=[h("AMZN", "sell"), h("GOOGL", "hold")]))
    assert door[0]["qty"] == 10 and door[0]["intent_extra"] == dict(ibkr_account="U1")
    door.clear()
    go(tmp_path, door, dict(holdings=[h("AMZN", "trim", qty=4), h("GOOGL", "hold")]))
    assert door[0]["qty"] == 4 and door[0]["intent_extra"] == dict(ibkr_account="U1")     # the stop stays until it fills
    assert door[0]["strategy"] == "claude" and door[0]["auto"] and door[0]["meta_extra"]["claude_decided"]
    assert "needs_tap" not in door[0]["meta_extra"]


@pytest.mark.parametrize("k", ["by_owner", "newPosition"])
def test_the_owners_own_and_brand_new_positions_get_no_order_at_all(tmp_path, door, k):
    """An order waiting for the owner's tap would stand in the way of the crash protocol and the rules' own exits."""
    mine = [dict(HOLD[0], **{k: True}), HOLD[1]]
    b, d, res = go(tmp_path, door, dict(holdings=[h("AMZN", "sell"), h("GOOGL", "hold")]), mine)
    assert door == [] and b.store.rows == {} and "I would sell 10" in res["yours"][0] and res["acted"] == []


def fill(sym, side, qty, t, ref=None):
    return dict(sym=sym, side=side, qty=qty, t=t, ref=ref, book="real", sec="STK")


OLD, NEW = "2026-11-10T15:00:00+00:00", "2026-11-30T15:00:00+00:00"


@pytest.mark.parametrize("fills,qty,want", [
    ([fill("AMZN", "BOT", 10, OLD, "sys")], 10, (False, False)),                              # the system's, old
    ([fill("AMZN", "BOT", 10, NEW, "sys")], 10, (False, True)),  # the system's, bought yesterday
    ([fill("AMZN", "BOT", 10, OLD)], 10, (True, False)),                                      # bought in the IBKR app
    ([fill("AMZN", "BOT", 5, OLD, "sys"), fill("AMZN", "BOT", 5, OLD)], 10, (True, False)),     # mixed lots
    ([fill("AMZN", "BOT", 9, "2026-10-01T15:00:00+00:00", "sys"), fill("AMZN", "SLD", 9, "2026-10-02T15:00:00+00:00"),
      fill("AMZN", "BOT", 10, OLD)], 10, (True, False)),  # an old system buy proves nothing
    ([fill("AMZN", "BOT", 9, "2026-10-01T15:00:00+00:00"), fill("AMZN", "SLD", 9, "2026-10-02T15:00:00+00:00"),
      fill("AMZN", "BOT", 10, OLD, "sys")], 10, (False, False)),
    ([fill("AMZN", "BOT", 10, OLD, "check")], 10, (True, False)), ([fill("AMZN", "BOT", 10, OLD, "ask")], 10, (True, False)),
    ([fill("AMZN", "BOT", 10, OLD, "buyback")], 10, (True, False)),
    ([fill("AMZN", "BOT", 10, OLD, "crashbb")], 10, (True, False)),
    ([fill("AMZN", "BOT", 10, OLD, "asknoflag")], 10, (True, False)),
    ([fill("AMZN", "BOT", 10, OLD, "paper")], 10, (True, False)),
    ([fill("AMZN", "BOT", 10, OLD, "word")], 10, (True, False)),
    # the LAST buy decides "new"
    ([fill("AMZN", "BOT", 5, OLD, "sys"), fill("AMZN", "BOT", 5, NEW, "sys")], 10, (False, True)),
    ([fill("AMZN", "BOT", 10, OLD, "sys"), dict(fill("AMZN", "BOT", 3, OLD), book="paper"),
      dict(fill("AMZN", "BOT", 1, OLD), sec="OPT"),
      fill("WMT", "BOT", 7, OLD)], 10, (False, False)),  # only the owner's real AMZN shares count
    ([fill("AMZN", "BOT", 10, OLD, "gone")], 10, (True, False)),
    ([fill("AMZN", "BOT", 10, OLD, "claudes")], 10, (False, False)),
    ([fill("AMZN", "BOT", 10, OLD, "sys")], 14, (True, True)),                                # a fill not read yet
    ([], 10, (True, True)), ([dict(sym="AMZN", side="BOT", qty="x", book="real", sec="STK")], 10, (True, True))])
def test_ownership_fails_closed(fills, qty, want):
    mk = lambda i, **m: dict(id=i, status="filled", intent=dict(type="stock_buy", account="live", symbol="AMZN", meta=m))
    store = Store([mk("sys", strategy="swingdesk"), mk("check", strategy="ask", check=True),
                   mk("ask", strategy="ask", asked=True), mk("claudes", strategy="ask", asked=True, auto=True),
                   mk("buyback", strategy="reentry"), mk("crashbb", strategy="claude", crash_buyback=True),
                   mk("asknoflag", strategy="ask"), mk("word", strategy="swingdesk", owner_word=True),
                   dict(id="paper", status="filled", intent=dict(type="stock_buy", account="paper", symbol="AMZN",
                                                                 meta={}))])
    assert rounds.ownership(store, fills, "AMZN", qty, NOW) == want


def test_ownership_is_read_again_right_before_the_sale(tmp_path, door, monkeypatch):
    monkeypatch.setattr(rounds, "ownership", lambda *a: (True, False))  # the owner bought more while Claude was thinking
    b, d, res = go(tmp_path, door, dict(holdings=[h("AMZN", "sell"), h("GOOGL", "hold")]))
    assert door == [] and res["yours"]


def test_the_sale_is_priced_from_now_not_from_before_claude_thought(tmp_path, door, monkeypatch):
    monkeypatch.setattr(rounds, "_last", lambda s, sym: 97.0)                 # it fell while Claude was thinking
    go(tmp_path, door, dict(holdings=[h("AMZN", "sell"), h("GOOGL", "hold")]))
    assert door[0]["limit"] == round(97 * rounds.SELL_AT, 2)
    door.clear()
    monkeypatch.setattr(rounds, "_last", lambda s, sym: 110.0)                # it rose: never above what Claude meant
    go(tmp_path, door, dict(holdings=[h("AMZN", "sell"), h("GOOGL", "hold")]))
    assert door[0]["limit"] == 99.5
    door.clear()
    monkeypatch.setattr(rounds, "_last", lambda s, sym: None)
    b, d, res = go(tmp_path, door, dict(holdings=[h("AMZN", "sell"), h("GOOGL", "hold")]))
    assert door == [] and "no fresh price" in d["holdings"][0]["result"]


def test_no_stop_is_raised_on_the_owners_own_or_new_positions(tmp_path, door):
    snap(tmp_path, ("AMZN", 10, 95, 100, "U1"), orders=[dict(symbol="AMZN", action="SELL", type="STP LMT", stop=90.0,
                                                             order_id=1, sec_type="STK")])
    b, d, res = go(tmp_path, door, dict(holdings=[h("AMZN", "raise_stop", stop=94), h("GOOGL", "hold")]),
                   [dict(HOLD[0], by_owner=True), HOLD[1]])
    assert not (tmp_path / chatops.FILE).exists() and res["yours"] == [] and "left where it is" in d["holdings"][0]["result"]


def test_a_finished_round_does_not_run_twice_whoever_starts_it(tmp_path, door, quiet_question):
    b = bridge(tmp_path)
    say = lambda q: (ans(h("AMZN", "hold"), h("GOOGL", "hold")), .1)
    rounds.run(b, None, "open", log=lambda *a: None, now=NOW, decide=say)
    assert json.loads(rounds._mark(tmp_path, NOW, "open").read_text())["done"] is True and rounds.missed(tmp_path,
                                                                                                         at(18, 0)) == []
    assert "already ran" in rounds.run(b, None, "open", log=lambda *a: None, now=NOW, decide=lambda q: 1 / 0)["skipped"]


def test_the_owners_positions_alone_make_the_report_ring(tmp_path, door, quiet_question, monkeypatch):
    monkeypatch.setattr(rounds, "ownership", lambda *a: (True, False))
    r = Remote()
    rounds.run(bridge(tmp_path), r, "open", log=lambda *a: None, now=NOW,
               decide=lambda q: (ans(h("AMZN", "sell"), h("GOOGL", "hold")), .1))
    assert r.sent[0][2]["must"] and "YOURS TO DECIDE" in r.sent[0][1]


def test_the_round_asks_the_strongest_model_with_its_own_rules(tmp_path, door, quiet_question, monkeypatch):
    got = {}
    monkeypatch.setattr(agent, "run", lambda cfg, q, **k: got.update(k)
                        or dict(answer=ans(h("AMZN", "hold"), h("GOOGL", "hold")), usd=.1))
    rounds.run(bridge(tmp_path), None, "open", log=lambda *a: None, now=NOW)
    assert got["job"] == "round" and got["system_extra"] == rounds.ROUND and got["model"] == "claude-opus-5-6"


def test_a_wire_is_armed_and_orders_carry_their_labels(tmp_path, door):
    from ibkr_bridge import tripwires
    b, d, res = go(tmp_path, door, dict(buys=[dict(symbol="AAPL", limits=[200], stop=190)],
                                        wires=[dict(symbol="SPY", above=600, why="w", plan="p")]))
    assert [t["symbol"] for t in tripwires.armed(tmp_path)] == ["SPY"]
    assert door[0]["auto"] is True and door[0]["tif"] == "DAY" and door[0]["by"] == "claude (round)"


def test_a_stale_stream_price_is_not_used(tmp_path):
    (tmp_path / "stream").mkdir()
    q = tmp_path / "stream" / "quotes.json"
    q.write_text(json.dumps(dict(ts=time.time(), quotes=dict(AMZN=dict(last=101)))))
    assert rounds._last(tmp_path, "AMZN") == 101
    q.write_text(json.dumps(dict(ts=time.time() - rounds.QUOTE_MAX_S - 5, quotes=dict(AMZN=dict(last=101)))))
    assert rounds._last(tmp_path, "AMZN") is None


def test_the_book_uses_ownership(tmp_path, monkeypatch):
    snap(tmp_path, ("AMZN", 10, 95, 100, "U1"), ("WMT", 2, 95, 100, "U1"), ("OPT", 1, 1, 1, "U2"))
    (tmp_path / "journal").mkdir()
    (tmp_path / "journal" / "fills.json").write_text(json.dumps([fill("AMZN", "BOT", 10, OLD, "sys"),
                                                                 fill("WMT", "BOT", 2, NEW)]))
    s = json.loads((tmp_path / "ibkr_live_snapshot.json").read_text())
    s["all_positions"][2]["sec_type"] = "OPT"
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps(s))
    b = bridge(tmp_path, [dict(id="sys", status="filled", intent=dict(type="stock_buy", account="live", symbol="AMZN",
                                                                      meta=dict(strategy="swingdesk")))])
    mine, rest = rounds.book(b, tmp_path, NOW)
    by = {m["symbol"]: m for m in mine}
    assert (by["AMZN"]["by_owner"], by["AMZN"]["newPosition"]) == (False, False) and by["AMZN"]["accounts"] == ["U1"]
    assert (by["WMT"]["by_owner"], by["WMT"]["newPosition"]) == (True, True) and rest[0]["what"] == "option"


def test_no_second_sale_of_the_same_name(tmp_path, door):
    w = dict(id="w", status="submitted", intent=dict(type="stock_sell", account="live", symbol="AMZN", qty=10, meta={}))
    b, d, res = go(tmp_path, door, dict(holdings=[h("AMZN", "sell"), h("GOOGL", "hold")]), rows=[w])
    assert door == [] and "already" in d["holdings"][0]["result"]


def test_a_holding_in_two_accounts_is_not_sold_by_a_round(tmp_path, door):
    mine = [dict(HOLD[0], accounts=["U1", "U2"]), HOLD[1]]
    go(tmp_path, door, dict(holdings=[h("AMZN", "sell"), h("GOOGL", "hold")]), mine)
    assert door == []


def test_a_stop_raise_goes_through_the_queue_and_only_up(tmp_path, door):
    snap(tmp_path, ("AMZN", 10, 95, 100, "U1"),
         orders=[dict(symbol="AMZN", action="SELL", type="STP LMT", stop=90.0, order_id=1, sec_type="STK")])
    b, d, res = go(tmp_path, door, dict(holdings=[h("AMZN", "raise_stop", stop=94), h("GOOGL", "hold")]))
    q = json.loads((tmp_path / chatops.FILE).read_text())
    assert q[0]["kind"] == "raise_stop" and q[0]["stop"] == 94.0 and q[0]["by"] == "claude (round)"
    from ibkr_bridge.owner import is_owner
    assert not is_owner(q[0]["by"])
    (tmp_path / chatops.FILE).unlink()
    _, d, res = go(tmp_path, door, dict(holdings=[h("AMZN", "raise_stop", stop=89), h("GOOGL", "hold")]))
    assert not (tmp_path / chatops.FILE).exists() and res["acted"] == []
    snap(tmp_path, ("AMZN", 10, 95, 100, "U1"))                              # no stop at IBKR: nothing to raise
    _, d, res = go(tmp_path, door, dict(holdings=[h("AMZN", "raise_stop", stop=94), h("GOOGL", "hold")]))
    assert "no working stop" in d["holdings"][0]["result"]


def test_a_hold_never_touches_the_thesis_line(tmp_path, door):
    mind.upsert(tmp_path, "AMZN", "claude (alert)", status="open", invalidation={"below": 95.0, "or": "loses the contract"})
    before = mind.get(tmp_path, "AMZN")
    b, d, res = go(tmp_path, door, dict(holdings=[h("AMZN", "hold", wrong_below=92.5), h("GOOGL", "hold", wrong_below=10)]))
    after = mind.get(tmp_path, "AMZN")
    assert after["invalidation"] == before["invalidation"]
    assert after["lastTouch"]["why"].endswith("(wrong below 92.5)") and d["holdings"][0]["wrong_below"] == 92.5
    assert "wrong_below" not in d["holdings"][1]                            # 10 under a 600 price is not a line


def test_every_decision_is_recorded_for_grading(tmp_path, door):
    go(tmp_path, door, dict(holdings=[h("AMZN", "sell"), h("GOOGL", "hold")],
                            buys=[dict(symbol="AAPL", limits=[200], stop=190)],
                            passes=[dict(symbol="HD", why="report tonight")]))
    rows = {(r["symbol"], r["verdict"], r["view"]): r for r in decisions.load(tmp_path)}
    assert set(rows) == {("AMZN", "sell", "avoid"), ("GOOGL", "hold", "long"), ("AAPL", "buy", "long"),
                         ("HD", "skip", "avoid")}
    assert all(r["role"] == "round" for r in rows.values()) and rows[("AAPL", "buy", "long")]["refs"]
    it = dict(type="stock_buy", account="live", symbol="AAPL", meta=dict(strategy="claude", claude_decided=True, auto=True))
    assert trust.buy_calls([dict(rows[("AAPL", "buy", "long")])], lambda i: it, "2026-01-01")[0]["role"] == "round"


def test_only_orders_this_round_made_are_marked_reviewed(tmp_path, door):
    other = dict(id="other", status="proposed", created_at=NOW.isoformat(), intent=dict(type="stock_buy", account="live",
                 symbol="X", meta=dict(strategy="swingdesk")))
    b, d, res = go(tmp_path, door, dict(buys=[dict(symbol="AAPL", limits=[200], stop=190)]), rows=[other])
    rv = json.loads((tmp_path / "ai" / "reviews.json").read_text())
    assert list(rv) == res["made"] and "other" not in rv and rv[res["made"][0]]["verdict"] == "ok"


def test_round_buys_always_wait_for_the_owners_tap(tmp_path, door):
    b, d, res = go(tmp_path, door, dict(buys=[dict(symbol="AAPL", limits=[200], stop=190)]))
    assert door[0]["meta_extra"]["needs_tap"] is True and b.store.get(res["made"][0])["status"] == "proposed"
    assert res["acted"] == ["buy AAPL (your tap)"]


def test_one_round_order_per_name_and_day(tmp_path, door):
    old = [dict(id="o1", status="filled", created_at=NOW.isoformat(),
                intent=dict(type="stock_sell", account="live", symbol="AMZN", meta=dict(round="r"))),
           dict(id="o2", status="proposed", created_at=NOW.isoformat(),
                intent=dict(type="stock_buy", account="live", symbol="AAPL", meta=dict(round="r")))]
    b, d, res = go(tmp_path, door, dict(holdings=[h("AMZN", "trim", qty=2), h("GOOGL", "hold")],
                                        buys=[dict(symbol="AAPL", limits=[200], stop=190)]), rows=old)
    assert door == [] and res["made"] == []
    old[1]["status"] = "expired"
    go(tmp_path, door, dict(buys=[dict(symbol="AAPL", limits=[200], stop=190)]), rows=old)
    assert [o["symbol"] for o in door] == ["AAPL"]


def test_another_process_orders_are_not_claimed(tmp_path, door, monkeypatch):
    real = ai.place_orders

    def place(br, orders, *a):
        br.store.rows["strange"] = dict(id="strange", status="proposed", created_at=NOW.isoformat(),
                                        intent=dict(type="stock_buy", account="live", symbol="AAPL",
                                                    meta=dict(strategy="swingdesk")))
        return real(br, orders, *a)
    monkeypatch.setattr(ai, "place_orders", place)
    b, d, res = go(tmp_path, door, dict(buys=[dict(symbol="AAPL", limits=[200], stop=190)]))
    assert "strange" not in res["made"] and len(res["made"]) == 1


def test_one_broken_holding_does_not_stop_the_rest(tmp_path, door, monkeypatch):
    real = ai.place_orders
    monkeypatch.setattr(ai, "place_orders", lambda b, o, *a: (_ for _ in ()).throw(ValueError("boom"))
                        if o[0]["symbol"] == "AMZN" else real(b, o, *a))
    b, d, res = go(tmp_path, door, dict(holdings=[h("AMZN", "sell"), h("GOOGL", "sell")]))
    assert "boom" in d["holdings"][0]["result"] and [o["symbol"] for o in door] == ["GOOGL"]


# ---------------------------------------------------------------- one round end to end
@pytest.fixture
def quiet_question(monkeypatch):
    monkeypatch.setattr(rounds, "question", lambda *a, **k: ("the book", HOLD, []))


def ans(*rows, **k):
    return json.dumps(dict(holdings=list(rows), market=dict(stance="hold", why="x"), **k))


class Remote:
    def __init__(self):
        self.sent = []

    def alert(self, t, b, *a, **k):
        self.sent.append((t, b, k))

    def review_save(self, *a):
        pass

    def sync(self, rows):
        self.sent.append(("sync", rows, {}))


def test_a_left_out_holding_is_asked_about_once_more(tmp_path, door, quiet_question):
    qs = []

    def decide(q):
        qs.append(q)
        return (ans(h("AMZN", "hold")), .5) if len(qs) == 1 else (ans(h("GOOGL", "hold")), .1)
    e = rounds.run(bridge(tmp_path), None, "open", log=lambda *a: None, now=NOW, decide=decide)
    assert len(qs) == 2 and "GOOGL" in qs[1].rsplit("decision.", 1)[1] and e["missing"] == [] and e["usd"] == .6
    e = rounds.run(bridge(tmp_path), None, "mid", log=lambda *a: None, now=at(12, 50),
                   decide=lambda q: (ans(h("AMZN", "hold")), .1))
    assert e["missing"] == ["GOOGL"]


def test_dry_changes_nothing(tmp_path, door, quiet_question):
    e = rounds.run(bridge(tmp_path), Remote(), "open", log=lambda *a: None, now=NOW, dry=True,
                   decide=lambda q: (ans(h("AMZN", "sell"), h("GOOGL", "hold")), .1))
    assert door == [] and e["decided"][0]["action"] == "sell" and decisions.load(tmp_path) == []
    assert rounds.last_round(tmp_path) is None and not rounds._mark(tmp_path, NOW, "open").exists()


def test_nothing_happens_when_the_market_is_closed_or_claude_fails(tmp_path, door, quiet_question):
    b = bridge(tmp_path)
    assert "closed" in rounds.run(b, None, "late", log=lambda *a: None, now=at(17, 0), decide=lambda q: 1 / 0)["skipped"]
    with pytest.raises(Exception):
        rounds.run(b, None, "open", log=lambda *a: None, now=NOW, decide=lambda q: ("I think we should wait.", .1))
    assert door == [] and not rounds._mark(tmp_path, NOW, "open").exists()


def test_the_report_rings_only_when_something_was_sold_or_the_owner_is_needed(tmp_path, door, quiet_question):
    r1 = Remote()
    rounds.run(bridge(tmp_path), r1, "open", log=lambda *a: None, now=NOW,
               decide=lambda q: (ans(h("AMZN", "hold"), h("GOOGL", "hold")), .1))
    assert [(k["must"], k["hold"]) for t, b, k in r1.sent if t.startswith("Open")] == [(False, True)]
    r2 = Remote()
    rounds.run(bridge(tmp_path), r2, "mid", log=lambda *a: None, now=at(12, 50),
               decide=lambda q: (ans(h("AMZN", "sell"), h("GOOGL", "hold")), .1))
    assert [(k["must"], k["hold"]) for t, b, k in r2.sent if t.startswith("Mid")] == [(True, False)] and any(t == "sync"
                                                                                                             for t,
                                                                                                             *_ in r2.sent)
    r3 = Remote()
    rounds.run(bridge(tmp_path), r3, "late", log=lambda *a: None, now=at(15, 10),
               decide=lambda q: (ans(h("AMZN", "hold"), h("GOOGL", "hold"), needsOwner="Decide the waiting order."), .1))
    assert [(k["must"], k["hold"]) for t, b, k in r3.sent if t.startswith("Late")] == [(True, False)]


def test_the_next_round_sees_what_the_last_one_decided_and_what_happened(tmp_path, door, quiet_question, monkeypatch):
    rounds.run(bridge(tmp_path), None, "open", log=lambda *a: None, now=NOW,
               decide=lambda q: (ans(h("AMZN", "hold", wrong_below=92), h("GOOGL", "hold")), .1))
    monkeypatch.setattr(rounds, "_last", lambda s, sym: {"AMZN": 90.0}.get(sym))
    s = {x["symbol"]: x for x in rounds.since(tmp_path, rounds.last_round(tmp_path))}
    assert s["AMZN"].get("wrongBelow") == 92.0 and s["AMZN"]["movedPct"] == -10.0 and "movedPct" not in s["GOOGL"]


def test_only_one_round_at_a_time(tmp_path, door, quiet_question):
    import fcntl
    with open(rounds._dir(tmp_path) / "run.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        assert "another" in rounds.run(bridge(tmp_path), None, "open", now=NOW, log=lambda *a: None,
                                       decide=lambda q: 1 / 0)["skipped"]


def test_the_last_failed_try_rings_once(tmp_path):
    r = Remote()
    for i, m in enumerate((10, 21, 32)):
        rounds.start(tmp_path, "open", at(10, m))
        rounds.failed(bridge(tmp_path), r, "open", "credit", at(10, m + 1))
    assert len(r.sent) == 1 and "failed" in r.sent[0][0]


def test_a_round_that_breaks_while_acting_is_never_run_again(tmp_path, door, quiet_question, monkeypatch):
    monkeypatch.setattr(rounds, "_mark_ok", lambda *a: None)
    monkeypatch.setattr(decisions, "record", lambda *a, **k: 1 / 0)          # dies after the sale was made
    rounds.start(tmp_path, "open", NOW)
    b, r = bridge(tmp_path), Remote()
    with pytest.raises(ZeroDivisionError):
        rounds.run(b, r, "open", log=lambda *a: None, now=NOW,
                   decide=lambda q: (ans(h("AMZN", "sell"), h("GOOGL", "hold")), .1))
    assert len(door) == 1 and rounds.due(tmp_path, at(10, 30)) is None
    rounds.failed(b, r, "open", "boom", NOW)
    assert "broke off" in r.sent[-1][0] and "may have been carried out" in r.sent[-1][1].replace("\n", " ")
    rounds.due(tmp_path, at(9, 35))
    (tmp_path / "rounds" / "since").write_text(at(9, 35).isoformat())
    assert "open" in rounds.missed(tmp_path, at(11, 30))                     # the system check names it too


def test_the_question_survives_an_unreadable_part(tmp_path, monkeypatch):
    snap(tmp_path, ("AMZN", 10, 95, 100, "U1"))
    monkeypatch.setitem(agent.HANDLERS, "get_market", lambda c, a: 1 / 0)
    monkeypatch.setitem(agent.HANDLERS, "get_portfolio", lambda c, a: {"cash": 1})
    monkeypatch.setitem(agent.HANDLERS, "get_positions", lambda c, a: {})
    from ibkr_bridge import agentic
    agentic.enqueue(tmp_path, dict(title="News: X", body="b", kind="market"))
    agentic.enqueue(tmp_path, dict(title="Guard: AMZN", body="no close needed", kind="guard", defer=True))
    q, mine, held = rounds.question(bridge(tmp_path), tmp_path, "open", NOW)
    assert "division by zero" in q and [m["symbol"] for m in mine] == ["AMZN"] and "News: X" in q
    assert [e["title"] for e in held] == ["News: X"]                         # guard / system events are never taken
    assert len(json.loads((tmp_path / "agentic" / "queue.json").read_text())) == 2   # reading doesn't remove them
    agentic.drop_held(tmp_path, held)
    assert [e["title"] for e in json.loads((tmp_path / "agentic" / "queue.json").read_text())] == ["Guard: AMZN"]


def test_background_stays_in_the_queue_when_the_round_fails(tmp_path, door, monkeypatch):
    from ibkr_bridge import agentic
    agentic.enqueue(tmp_path, dict(title="News: X", body="b", kind="market"))
    held = agentic.held_background(tmp_path)
    monkeypatch.setattr(rounds, "question", lambda *a, **k: ("the book", HOLD, held))
    with pytest.raises(Exception):
        rounds.run(bridge(tmp_path), None, "open", log=lambda *a: None, now=NOW, decide=lambda q: ("no", .1))
    assert agentic.held_background(tmp_path) == held
    rounds.run(bridge(tmp_path), None, "open", log=lambda *a: None, now=NOW,
               decide=lambda q: (ans(h("AMZN", "hold"), h("GOOGL", "hold")), .1))
    assert agentic.held_background(tmp_path) == []


# ---------------------------------------------------------------- a round can only read
def test_a_round_has_no_tool_that_acts():
    names = {t["name"] for t in agent.tools_for("round")}
    assert names == agent.ROUND_TOOLS and names <= agent.READ_TOOLS
    assert not names & {"propose_order", "manage_stop", "set_stop", "withdraw_order", "run_job", "set_switch", "team_review"}


def test_a_round_that_asks_for_an_acting_tool_is_refused(tmp_path, monkeypatch):
    c = agent.Ctx(bridge(tmp_path).cfg, bridge(tmp_path), None, "")
    c.job = "round"
    monkeypatch.setitem(agent.HANDLERS, "propose_order", lambda c, a: {"result": "did it"})
    assert "isn't available" in agent.execute(c, "propose_order", {"symbol": "AMZN"})["error"]


def test_rounds_and_urgent_alerts_use_the_strongest_model(tmp_path, monkeypatch):
    from ibkr_bridge import agentic
    from ibkr_bridge.config import AIConfig
    cfg = NS(state_path=tmp_path, ai=AIConfig())
    used = []
    monkeypatch.setattr(ai, "api_key", lambda cfg: "k")
    monkeypatch.setattr(ai, "spend", lambda *a, **k: None)
    post = lambda body, key: used.append(body["model"]) or dict(content=[dict(type="text", text="{}")],
                                                                stop_reason="end_turn", usage={})
    agent.run(cfg, "q", symbol="ROUND", job="round", post=post, model=cfg.ai.round_model, log=lambda *a: None)
    agent.run(cfg, "q", job="ask", post=post, log=lambda *a: None)
    agent.run(cfg, "q", symbol="ALERTS", job="agentic", post=post, log=lambda *a: None)
    assert used == ["claude-opus-5-6", "claude-opus-5-6", "claude-sonnet-5-6"]
    assert agentic.model_for(cfg, [dict(title="Market status: CRASH", kind="market")]) == "claude-opus-5-6"
    assert agentic.model_for(cfg, [dict(title="Check-in (tempo ACTIVE)", kind="market")]) is None


def test_the_dispatcher_rings_for_orders_and_real_problems_only():
    from ibkr_bridge.agentic import rings
    ci, crash = dict(title="Check-in (tempo STORM)", kind="market"), dict(title="Market status: CRASH", kind="market")
    news, wire = dict(title="News: X", kind="market"), dict(title="Tripwire: AMZN below 90", kind="market")
    hi, lo = dict(priority="high"), dict(priority="normal")
    assert not rings([ci], [], ["THESIS JPM updated"], hi) and not rings([ci], [], [], hi) and not rings([news], [], [], hi)
    assert rings([ci], [dict(id="x")], [], lo) and rings([crash], [], [], lo)
    for a in ("SELL 2 AMZN @ 100 — goes out", "STOP 10 HON @ 90", "CANCELLING working BUY 1 X", "RESTART watch"):
        assert rings([ci], [], [a], lo), a
    assert not rings([ci], [], ["ALERT LIN above 101 -> then prepare BUY 100"], lo)
    for kind in ("guard", "system"):                                         # whatever priority Claude picked
        assert rings([dict(title="Order problem: CAT", body="buys under the held stop", kind=kind)], [], [], lo)
    # a wire the owner armed rings at high priority; Claude's own re-look wire never rings by itself
    assert rings([dict(wire, by_owner=True)], [], [], hi) and not rings([dict(wire, by_owner=True)], [], [], lo)
    assert not rings([wire], [], [], hi) and rings([wire], [dict(id="x")], [], lo)
    assert rings([ci], [], [], dict(priority="normal", needs_owner=True))


def dispatch(tmp_path, monkeypatch, events, answer, actions=()):
    from ibkr_bridge import agentic, gate
    used = {}
    for e in events:
        agentic.enqueue(tmp_path, e)

    def run(cfg, q, **k):
        used.update(k)
        return dict(answer=answer, actions=list(actions), usd=.1, steps=1)
    monkeypatch.setattr(agent, "run", run)
    monkeypatch.setattr(gate, "mode", lambda *a: "off")
    monkeypatch.setattr(agentic, "quiet_now", lambda *a: None)
    r = Remote()
    agentic.dispatch(bridge(tmp_path), r, log=lambda *a: None)
    return r.sent, used


def test_dispatch_reports_ring_or_go_to_the_summary(tmp_path, monkeypatch):
    say = lambda **k: json.dumps(dict(events=[dict(dict(i=[1], title="t", body="b", priority="normal", push=True), **k)]))
    sent, used = dispatch(tmp_path, monkeypatch, [dict(title="System check: the gateway is down", body="x", kind="system",
                                                       priority="high")], say())
    assert (sent[0][2]["must"], sent[0][2]["hold"]) == (True, False) and used["model"] == "claude-opus-5-6"
    sent, used = dispatch(tmp_path, monkeypatch, [dict(title="Tripwire: AMZN below 90", body="x", kind="market",
                                                       priority="high")], say())
    assert (sent[0][2]["must"], sent[0][2]["hold"]) == (False, True) and used["model"] is None
    sent, _ = dispatch(tmp_path, monkeypatch, [dict(title="Tripwire: AMZN below 91", body="x", kind="market")],
                       say(push=False, needs_owner=True))
    assert sent and sent[0][2]["must"]
    sent, _ = dispatch(tmp_path, monkeypatch, [dict(title="Check-in (tempo STORM)", body="x", kind="market",
                                                    priority="high")], say(push=False), ["THESIS AMZN updated"])
    assert sent[0][0].startswith("Claude acted on") and sent[0][2]["hold"]


def test_when_claude_cannot_look_everything_real_rings(tmp_path):
    from ibkr_bridge import agentic
    r = Remote()
    agentic._plain(r, [dict(title=t, body="b", kind=k) for t, k in (
        ("Guard: AMZN down 6%", "guard"), ("Tripwire: AMZN below 90", "market"), ("Thesis broken: AMZN", "guard"),
        ("Market status: CRASH", "market"),
        ("News: X", "market"), ("VIX crossed 20", "market"), ("Check-in (tempo STORM)", "market"))], "Claude is off")
    # Claude's own tripwire (no `by_owner`) goes to the inbox even when Claude can't look
    assert [k["must"] for _, _, k in r.sent] == [True, False, True, True, False, False, False]
    assert r.sent[1][2]["push"] is False


# ---------------------------------------------------------------- labels: Claude's orders are not the owner's
@pytest.mark.parametrize("job,want", [("agentic", "claude"), ("desk", "claude"), ("ask", None)])
def test_claudes_own_buys_carry_their_own_name(tmp_path, monkeypatch, job, want):
    got = []
    monkeypatch.setattr(ai, "place_orders", lambda b, o, q, s: got.extend(o) or [])
    c = agent.Ctx(bridge(tmp_path).cfg, bridge(tmp_path), None, "")
    c.job = job
    agent.t_propose_order(c, dict(action="buy", symbol="AMZN", limits=[100], stop=90, why="x"))
    assert got[0].get("strategy") == want
    assert bool((got[0].get("meta_extra") or {}).get("claude_decided")) == (job == "agentic")
    assert got[0].get("by") == {"agentic": "claude (alert)", "desk": "claude (desk)"}.get(job)


def orders(tmp_path, monkeypatch, *os):
    """The real ai.place_orders against a store that accepts everything."""
    monkeypatch.setattr(ai, "quotes", lambda syms: {s: dict(last=100.0) for s in syms})
    monkeypatch.setattr(ai, "_goes", lambda b, p: "x")
    b = bridge(tmp_path)
    b.keep_qty = True
    b.propose = lambda it, **k: b.store.rows.setdefault(f"p{len(b.store.rows)}",
                                                        dict(id=f"p{len(b.store.rows)}", status="proposed", message="",
                                                             intent=it))
    for o in os:
        ai.place_orders(b, [dict(dict(action="buy", symbol="JPM", qty=2, stop=90, why="x", strategy="claude", auto=True),
                                 **o)], "q", tmp_path)
    return [p["intent"]["meta"] for p in b.store.rows.values()]


@pytest.mark.parametrize("strategy", ["swingdesk", "claude"])
def test_every_named_strategy_has_its_own_ladder_key(tmp_path, monkeypatch, strategy):
    a, b = orders(tmp_path, monkeypatch, dict(limits=[99], strategy=strategy, auto=False),
                  dict(limits=[98], strategy=strategy, auto=False))
    assert a["ladder"] != b["ladder"] and "rung" not in a


def test_the_owners_tap_on_one_claude_order_does_not_send_the_next_one(tmp_path, monkeypatch):
    a, b = orders(tmp_path, monkeypatch, dict(limits=[99]), dict(limits=[98]))
    assert a["ladder"] != b["ladder"]
    x, y = orders(tmp_path, monkeypatch, dict(limits=[99, 98]))
    assert x["ladder"] == y["ladder"] and (x["rung"], y["rung"]) == (1, 2)


def test_the_bids_of_one_plan_are_one_entry_but_two_plans_are_not(tmp_path):
    from ibkr_bridge.models import AccountState
    from ibkr_bridge import risk
    from ibkr_bridge.config import RiskLimits
    mk = lambda lim, ladder, rung: dict(type="stock_buy", symbol="JPM", qty=1, limit=lim, stop=90, account="paper",
                                        purpose="sleeve",
                                        meta=dict(strategy="claude", ladder=ladder, rung=rung))
    st = AccountState("DU1", 100000.0, 100000.0, 100000.0)
    say = lambda it, pending: " ".join(risk.check(it, st, RiskLimits(), 0, NOW.date(), pending=pending))
    assert "one entry per name" not in say(mk(98, "L1", 2), [mk(100.0, "L1", 1)])
    assert "one entry per name" in say(mk(98, "L2", 1), [mk(100.0, "L1", 1)])


def test_claude_is_a_known_real_strategy():
    from ibkr_bridge import scorecard
    from ibkr_bridge.config import LiveConfig
    assert "claude" in LiveConfig().strategies
    assert scorecard.strategy_of(dict(type="stock_buy", meta=dict(strategy="claude"))) == "claude"
    assert not handsoff._owner_entry(dict(meta=dict(strategy="claude")))


# ---------------------------------------------------------------- check-ins make room for the rounds
def test_rounds_replace_the_quiet_days_check_ins(tmp_path):
    for lvl, due in (("calm", None), ("active", None), ("stressed", "every 30 min"), ("storm", "every 15 min")):
        tempo._save(tmp_path, {"key": tempo.session_key(at(12, 31)), "level": lvl, "phase": "regular",
                               "lastCheckin": at(11, 0).isoformat()})
        got = tempo.checkin_due(tmp_path, at(12, 31))
        assert (got is None) if due is None else due in got
    tempo._save(tmp_path, {"key": tempo.session_key(at(8, 51)), "level": "calm", "phase": "pre"})
    assert "08:50" in tempo.checkin_due(tmp_path, at(8, 51))                # outside regular hours nothing changes
    sysctl.set_switch(tmp_path, "rounds", False, "Owner (app)")
    tempo._save(tmp_path, {"key": tempo.session_key(at(12, 31)), "level": "calm", "phase": "regular"})
    assert "12:30" in tempo.checkin_due(tmp_path, at(12, 31))


# ---------------------------------------------------------------- wiring
def test_the_command_line_runs_dry_and_reports_a_failure(tmp_path, monkeypatch, capsys):
    import inspect
    from ibkr_bridge import cli
    src = inspect.getsource(cli)
    i = src.index('a.cmd == "round"')
    block = src[i:i + 900]
    assert "dry=a.dry" in block and "rd_.failed(bridge, rem_, a.slot, str(e))" in block and "if not a.dry:" in block


def test_the_dispatcher_does_not_adopt_a_rounds_orders(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc) + timedelta(seconds=5)
    mk = lambda i, **m: dict(id=i, status="proposed", created_at=now.isoformat(), updated_at=now.isoformat(),
                             expires_at=(now + timedelta(hours=5)).isoformat(), message=None,
                             intent=dict(type="stock_buy", account="live", symbol="AMZN", qty=1, limit=1, stop=0.9,
                                         meta=dict(claude_decided=True, **m)))
    from ibkr_bridge import agentic, gate, remote as rm_
    monkeypatch.setattr(agent, "run", lambda *a, **k: dict(answer="{}", actions=[], usd=.1, steps=1))
    monkeypatch.setattr(gate, "mode", lambda *a: "off")
    monkeypatch.setattr(agentic, "quiet_now", lambda *a: None)
    monkeypatch.setattr(rm_, "push", lambda *a, **k: None)
    agentic.enqueue(tmp_path, dict(title="Tripwire: AMZN", body="x", kind="market"))
    agentic.dispatch(bridge(tmp_path, [mk("own"), mk("rounds", round="r")]), Remote(), log=lambda *a: None)
    assert list(json.loads((tmp_path / "ai" / "reviews.json").read_text())) == ["own"]


def test_a_storm_check_in_does_not_use_the_strongest_model(tmp_path):
    from ibkr_bridge import agentic
    from ibkr_bridge.config import AIConfig
    ci = dict(title="Check-in (tempo STORM)", kind="market", priority="high")
    assert agentic.emergency(ci) and agentic.model_for(NS(ai=AIConfig()), [ci]) is None


def test_pulled_orders_ring():
    from ibkr_bridge.agentic import rings
    assert rings([dict(title="News: X", kind="market")], [], ["WITHDRAWN stock_buy AMZN (a1)"], dict(priority="normal"))


def test_needs_the_owner_on_a_check_in_rings_once_in_two_hours_per_subject(tmp_path, monkeypatch):
    from ibkr_bridge import agentic
    say = lambda title: json.dumps(dict(events=[dict(i=[1], title=title, body="b", priority="normal", push=True,
                                                     needs_owner=True)]))
    got = []
    for m, title in ((0, "AMZN has no stop: set it in IBKR"), (15, "AMZN has no stop: set it in IBKR"),
                     (16, "Approve the IBKR login"), (121, "AMZN has no stop: set it in IBKR")):
        base = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc) + timedelta(minutes=m)
        monkeypatch.setattr(agentic, "datetime", type("D", (datetime,),
                                                      {"now": classmethod(lambda c, tz=None: base.astimezone(tz)
                                                                          if tz else base)}))
        sent, _ = dispatch(tmp_path, monkeypatch, [dict(title="Check-in (tempo STORM)", body="x", kind="market",
                                                        priority="high")], say(title))
        got.append(sent[0][2]["must"])
    assert got == [True, False, True, True]


def test_a_trade_in_another_name_does_not_excuse_a_protection_event(tmp_path, monkeypatch):
    ev = [dict(title="AMZN still not sold — sell in IBKR", body="x", kind="guard", priority="high", ticker="AMZN"),
          dict(title="System check: the gateway is down", body="x", kind="system", priority="high", ticker="SYSTEM"),
          dict(title="Tripwire: SPY above 600", body="x", kind="market", ticker="SPY")]
    ans_ = '{"events":[{"i":[3],"title":"bought JPM","body":"b","push":true}]}'
    sent, _ = dispatch(tmp_path, monkeypatch, ev, ans_, ["BUY 2 JPM @ 100 — waits"])
    assert [t for t, b, k in sent if "reported nothing" in b] == [ev[0]["title"], ev[1]["title"]]
    other = dict(title="Check-in (tempo ACTIVE)", body="x", kind="market")
    only_2 = '{"events":[{"i":[2],"title":"check-in","body":"b","push":true}]}'
    sent, _ = dispatch(tmp_path, monkeypatch, [ev[0], other], only_2, ["SELL 3 AMZN @ 99 — goes out"])
    assert not any("reported nothing" in b for t, b, k in sent)
    sent, _ = dispatch(tmp_path, monkeypatch, [dict(ev[0], ticker="AMZ"), other], only_2, ["SELL 3 AMZN @ 99 — goes out"])
    assert any("reported nothing" in b for t, b, k in sent)                   # "AMZ" is not "AMZN"


@pytest.mark.parametrize("answer", ['{"events":[{"i":[1],"title":"t","body":"b","push":false}]}',
                                    '{"events":[{"i":[2],"title":"check-in","body":"b","push":false}]}'])
def test_a_protection_event_claude_skips_rings_plainly(tmp_path, monkeypatch, answer):
    ev = [dict(title="AMZN still not sold — sell in IBKR", body="x", kind="guard", priority="high", ticker="AMZN"),
          dict(title="Check-in (tempo ACTIVE)", body="x", kind="market")]
    sent, _ = dispatch(tmp_path, monkeypatch, ev, answer)
    assert [t for t, b, k in sent if k.get("must")] == ["AMZN still not sold — sell in IBKR"]
    sent, _ = dispatch(tmp_path, monkeypatch, [dict(ev[0])], answer, ["SELL 2 AMZN @ 99 — goes out"])
    assert not any("reported nothing" in b for t, b, k in sent)               # Claude acted: no second push


def test_passes_of_a_round_are_graded_but_never_an_index_fund():
    rows = [dict(role="round", symbol=s, verdict="skip", at=NOW.isoformat(), refs=None) for s in ("CAT", "BND")]
    c = trust.buy_calls(rows + [dict(role="desk", symbol="X", verdict="skip", at=NOW.isoformat(), refs=None)],
                        lambda i: None, "2026-01-01")
    assert [(x["symbol"], x["side"], x["role"]) for x in c] == [("CAT", "avoid", "round")]


def test_the_next_look_is_not_a_calm_check_in_while_rounds_are_on(tmp_path):
    tempo._save(tmp_path, {"key": tempo.session_key(at(12, 20)), "level": "calm", "phase": "regular"})
    assert tempo.next_checkin(tmp_path, at(12, 20)) is None
    tempo._save(tmp_path, {"key": tempo.session_key(at(12, 20)), "level": "stressed", "phase": "regular",
                           "lastCheckin": at(12, 10).isoformat()})
    assert tempo.next_checkin(tmp_path, at(12, 20)).astimezone(ET).strftime("%H:%M") == "12:40"


def test_rounds_are_a_switch_on_the_controls_screen():
    assert sysctl.MODULES["rounds"]["group"] == "claude" and "rounds" not in sysctl.PROTECTION


def test_system_check_replay_and_reviews_know_the_rounds(tmp_path, monkeypatch):
    import inspect
    from ibkr_bridge import decide, jobhealth, replay
    from ibkr_bridge.config import AIConfig
    assert '("rounds", lambda: rounds_check(state, now))' in inspect.getsource(jobhealth.run)
    assert replay._extra_for("round", {}) == rounds.ROUND
    cfg = NS(ai=AIConfig(), state_path=tmp_path)
    assert replay._model_for(cfg, "decide_review") == replay._model_for(cfg, "review") == "claude-opus-5-6"
    assert replay._model_for(cfg, "autojudge") == "claude-sonnet-5-6"
    used = []
    monkeypatch.setattr(agent, "run", lambda c, q, **k: used.append(k["model"]) or dict(answer="", intended=[], usd=0))
    for job in ("round", "agentic"):
        replay.rerun(cfg, dict(job=job, kind="agent", question="q"))
    assert used == ["claude-opus-5-6", None]
    models = []
    monkeypatch.setattr(ai, "call", lambda c, j, model, *a, **k: models.append((j, model))
                        or dict(text='{"verdict":"take","confidence":0.6,"why":"x"}', usd=0))
    for role in ("review", "autojudge"):
        decide.decide(cfg, role, "X", "facts")
    assert models == [("decide_review", "claude-opus-5-6"), ("decide_autojudge", "claude-sonnet-5-6")]


def test_the_old_review_path_uses_the_order_model():
    import inspect
    source = inspect.getsource(ai.review_pending)
    assert 'call(cfg, "review", getattr(cfg.ai, "order_model", None) or cfg.ai.review_model' in source


@pytest.mark.parametrize("kind,title", [("fit_stop", "Stop size NOT fixed: AMZN"),
                                        ("option_stop", "Option stop NOT set: AMZN"),
                                        ("raise_stop", "Couldn't raise stop: AMZN")])
def test_a_stop_that_could_not_be_fitted_or_set_has_a_title_that_rings(tmp_path, monkeypatch, kind, title):
    from ibkr_bridge import quiet, stopmove
    for f in ("raise_stop", "fit_to_held"):
        monkeypatch.setattr(stopmove, f, lambda *a, **k: (False, "no"))
    chatops.queue(tmp_path, kind, "", symbol="AMZN", stop=1, by="claude", expiry="20261218", strike=1, right="C")
    r, b = Remote(), bridge(tmp_path)
    b._with_broker = lambda *a, **k: 1 / 0
    chatops.process(b, r, log=lambda *a: None)
    assert r.sent[0][0] == title and (quiet.classify(title, "exits") == "strong") == (kind != "raise_stop")


def test_options_past_their_line_are_in_the_stop_checks_title():
    import inspect
    from ibkr_bridge import quiet, stopaudit
    src = inspect.getsource(stopaudit)
    assert 'option(s) past the line — yours to decide"\n' in src and "if opt_flags else \"\")" in src
    assert quiet.classify("Stop check: 0 to review, 1 option(s) past the line — yours to decide", "exits") == "strong"


def test_the_report_card_says_whether_an_ok_means_anything(tmp_path):
    from datetime import date
    from ibkr_bridge import grading
    (tmp_path / "ai").mkdir()
    (tmp_path / "ai" / "reviews.json").write_text(json.dumps({"p": dict(symbol="JPM", verdict="ok", at="2026-11-02T10:00")}))
    (tmp_path / "learned").mkdir()
    (tmp_path / "learned" / "trust.json").write_text(json.dumps(dict(at=datetime.now(timezone.utc).isoformat(),
                                                                     separation=0.01, long=dict(n=80), avoid=dict(n=50))))
    cl = {f"2026-11-{d:02d}": 100.0 + d for d in range(2, 25)}
    out = grading.grade_claude(tmp_path, date(2026, 12, 1), closes_of=lambda s: cl)
    assert out["n"] == 1 and "OK'd 80 vs refused 50 names: +1.0% apart (no real difference)" in out["line"]
