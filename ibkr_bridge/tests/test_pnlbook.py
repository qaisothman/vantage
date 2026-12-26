"""P&L so far: every real fill, one basis, booked on the New York day of each closing fill."""
from datetime import datetime, timezone

from ibkr_bridge import pnlbook as pb

NOW = datetime(2026, 11, 20, 18, 0, tzinfo=timezone.utc)        # Fri 20 Nov, 13:00 New York


def F(i, t, side, qty, px, sym="AAPL", sec="STK", acct="U1", ref=None, comm=0.0, realized=None, exp=None, k=None,
      right=None, book="real", perm=None):
    return dict(id=f"e{i}", acct=acct, book=book, t=t, sec=sec, sym=sym, exp=exp, k=k, right=right, side=side,
                qty=qty, px=px, mult=100.0 if sec in ("OPT", "BAG") else 1.0, ref=ref, comm=comm, realized=realized,
                perm=perm)


def own(store_ids=("sys1",)):
    def owner_of(ref):
        if not ref:
            return ("yours", None)
        return ("system", "swingdesk") if ref in store_ids else ("system", None)
    return owner_of


def sym(doc, s):
    return next(r for r in doc["symbols"] if r["symbol"] == s)


def test_scale_out_over_two_days_lands_on_two_new_york_days():
    fills = [F(1, "2026-11-16T15:00:00+00:00", "BOT", 10, 100),
             F(2, "2026-11-18T15:00:00+00:00", "SLD", 4, 110),          # +40 on Wed 18
             F(3, "2026-11-20T15:00:00+00:00", "SLD", 6, 105)]          # +30 on Fri 20
    d = pb.build(fills, own(), now=NOW)
    days = {r["d"]: r["total"] for r in d["days"]}
    assert days["2026-11-18"] == 40 and days["2026-11-20"] == 30 and days["2026-11-19"] == 0
    assert d["windows"]["today"]["realized"] == 30 and d["windows"]["week"]["realized"] == 70
    a = sym(d, "AAPL")
    assert a["realized"] == {"today": 30, "week": 70, "month": 70, "all": 70} and a["trades"] == 1 and a["wins"] == 1
    assert d["windows"]["today"]["stocks"]["n"] == 1 and d["windows"]["week"]["stocks"]["wins"] == 1


def test_evening_fill_lands_on_that_new_york_day_not_the_next_utc_day():
    fills = [F(1, "2026-11-17T15:00:00+00:00", "BOT", 1, 100),
             F(2, "2026-11-19T00:30:00+00:00", "SLD", 1, 90)]           # 19:30 ET Wed 18 Nov = UTC Thu 19
    d = pb.build(fills, own(), now=NOW)
    days = {r["d"]: r["total"] for r in d["days"]}
    assert days["2026-11-18"] == -10 and days["2026-11-19"] == 0
    assert pb.ny_date("2026-11-19T00:30:00+00:00").isoformat() == "2026-11-18"


def test_stocks_and_options_split_and_fees_subtracted():
    fills = [F(1, "2026-11-20T14:40:00+00:00", "BOT", 2, 50, sym="F", comm=-1.0),     # IBKR reports fees negative
             F(2, "2026-11-20T15:00:00+00:00", "SLD", 2, 55, sym="F", comm=-1.0),
             F(3, "2026-11-20T14:45:00+00:00", "BOT", 1, 2.0, sym="SPY", sec="OPT", exp="20261218", k=600.0,
               right="C", comm=0.5),
             F(4, "2026-11-20T15:10:00+00:00", "SLD", 1, 3.0, sym="SPY", sec="OPT", exp="20261218", k=600.0,
               right="C", comm=0.5)]
    t = pb.build(fills, own(), now=NOW)["windows"]["today"]
    assert t["stocks"]["realized"] == 10 - 2 and t["options"]["realized"] == 100 - 1
    assert t["fees"] == 3 and t["realized"] == 8 + 99
    assert t["stocks"]["n"] == 1 and t["options"]["n"] == 1 and t["options"]["wins"] == 1


def test_system_buy_sold_by_the_owner_is_counted_once_as_system():
    fills = [F(1, "2026-11-18T15:00:00+00:00", "BOT", 5, 20, sym="CVX", ref="sys1"),
             F(2, "2026-11-19T15:00:00+00:00", "SLD", 5, 24, sym="CVX", ref=None)]     # sold in the IBKR app
    d = pb.build(fills, own(), now=NOW)
    w = d["windows"]["all"]
    assert w["realized"] == 20 and w["system"] == 20 and w["yours"] == 0
    assert sym(d, "CVX")["trades"] == 1 and sym(d, "CVX")["owners"] == ["system"]


def test_the_owners_buy_closed_by_a_system_sell_is_counted_not_lost():
    fills = [F(1, "2026-11-18T15:00:00+00:00", "BOT", 3, 100, sym="MSFT", ref=None),
             F(2, "2026-11-19T15:00:00+00:00", "SLD", 3, 95, sym="MSFT", ref="sys1")]  # the system's stop sold it
    w = pb.build(fills, own(), now=NOW)["windows"]["all"]
    assert w["realized"] == -15 and w["yours"] == -15 and w["system"] == 0 and w["stocks"]["n"] == 1


def test_expired_option_closed_at_intrinsic_or_zero():
    fills = [F(1, "2026-11-10T15:00:00+00:00", "BOT", 2, 1.0, sym="SPY", sec="OPT", exp="20261113", k=600.0,
               right="P"),
             F(2, "2026-11-10T15:00:00+00:00", "BOT", 1, 0.5, sym="AMZN", sec="OPT", exp="20261113", k=100.0,
               right="P")]
    snap = {"at": "2026-11-20T17:00:00+00:00", "all_positions": []}           # neither is held any more
    d = pb.build(fills, own(), snapshot=snap, closes={"SPY": {"2026-11-13": 599.0}}, now=NOW)
    spy, amzn = sym(d, "SPY"), sym(d, "AMZN")
    assert spy["realized"]["all"] == (1.0 - 1.0) * 200 and spy["trades"] == 1 and spy["lastClosed"] == "2026-11-13"
    assert amzn["realized"]["all"] == -50 and any("worthless" in g for g in d["gaps"])
    assert {r["d"]: r["options"] for r in d["days"]}["2026-11-13"] == -50
    # still held (stale or not) -> not expired
    snap2 = {"at": "2026-11-20T17:00:00+00:00", "all_positions": [
        dict(account="U1", symbol="AMZN", sec_type="OPT", qty=1, avg_cost=0.5, market_price=0.0, expiry="20261113",
             strike=100.0, right="P")]}
    assert sym(pb.build(fills, own(), snapshot=snap2, now=NOW), "AMZN")["trades"] == 0


def test_owner_tags_windows_sum_and_open_pnl():
    fills = [F(1, "2026-11-02T15:00:00+00:00", "BOT", 10, 10, sym="KO", ref="sys1"),
             F(2, "2026-11-03T15:00:00+00:00", "SLD", 10, 9, sym="KO", ref="sys1"),          # -10 system (Nov)
             F(3, "2026-10-28T15:00:00+00:00", "BOT", 1, 100, sym="MSFT"),
             F(4, "2026-10-29T15:00:00+00:00", "SLD", 1, 130, sym="MSFT"),                   # +30 yours (Oct)
             F(5, "2026-11-19T15:00:00+00:00", "BOT", 10, 100, sym="XOM")]                     # open
    snap = {"at": "2026-11-20T17:00:00+00:00", "all_positions": [
        dict(account="U1", symbol="XOM", sec_type="STK", qty=10, avg_cost=101.0, market_price=102.0),
        dict(account="U1", symbol="WMT", sec_type="STK", qty=10, avg_cost=50.0, market_price=54.0),   # bought before
        dict(account="U1", symbol="SPY", sec_type="OPT", qty=1, avg_cost=5.0, market_price=4.5, expiry="20261218",
             strike=600.0, right="C")]}
    quotes = {"XOM": {"last": 103.0}, "SPY 20261218 600C": {"bid": 3.5, "ask": 4.5}}
    d = pb.build(fills, own(), snapshot=snap, quotes=quotes, now=NOW)
    w = d["windows"]
    assert w["all"]["realized"] == 20 and w["all"]["system"] == -10 and w["all"]["yours"] == 30
    assert w["month"]["realized"] == -10 and w["week"]["realized"] == 0
    assert w["all"]["system"] + w["all"]["yours"] == w["all"]["realized"]
    assert d["open"]["stocks"] == 30 + 40 and d["open"]["options"] == (4 - 5) * 100
    assert d["open"]["total"] == 70 - 100
    assert sym(d, "XOM")["open"] == 30 and any("WMT" in g for g in d["gaps"])
    assert d["since"] == "2026-10-28"


def test_closed_before_the_log_uses_ibkr_realized_and_bags_not_doubled():
    fills = [F(1, "2026-11-20T15:00:00+00:00", "SLD", 10, 100, sym="JPM", realized=120.0, comm=1.0),
             F(2, "2026-11-20T15:00:00+00:00", "BOT", 1, 4.0, sym="QQQ", sec="BAG", perm=7),
             F(3, "2026-11-20T15:00:00+00:00", "BOT", 1, 6.0, sym="QQQ", sec="OPT", exp="20261204", k=600.0,
               right="C", perm=7),
             F(4, "2026-11-20T15:00:00+00:00", "SLD", 1, 2.0, sym="QQQ", sec="OPT", exp="20261204", k=610.0,
               right="C", perm=7),
             F(5, "2026-11-20T15:00:00+00:00", "BOT", 100, 1.0, sym="USD", sec="CASH"),
             F(6, "2026-11-19T15:00:00+00:00", "BOT", 1, 1.0, sym="X", book="paper"),
             F(7, "2026-11-20T15:00:00+00:00", "SLD", 1, 3.0, sym="X", book="paper")]
    d = pb.build(fills, own(), now=NOW)
    assert d["windows"]["today"]["realized"] == 120.0 and d["windows"]["today"]["fees"] == 1.0
    assert all(r["symbol"] not in ("USD", "X") for r in d["symbols"])
    assert sym(d, "JPM")["trades"] == 1 and any("JPM" in g for g in d["gaps"])
    assert all(r["symbol"] != "QQQ" for r in d["symbols"])  # nothing closed yet, no price: no money on it
    _, open_pos, _, _ = pb.replay(fills, own())
    assert sorted(p.sec for p in open_pos if p.sym == "QQQ") == ["OPT", "OPT"]


def test_average_cost_and_flip():
    fills = [F(1, "2026-11-16T15:00:00+00:00", "BOT", 10, 100),
             F(2, "2026-11-16T16:00:00+00:00", "SLD", 5, 110),          # +50, avg stays 100
             F(3, "2026-11-17T15:00:00+00:00", "BOT", 5, 120),          # avg (500 + 600) / 10 = 110
             F(4, "2026-11-18T15:00:00+00:00", "SLD", 13, 115)]         # +50 on 10, then 3 short @ 115
    d = pb.build(fills, own(), now=NOW)
    assert d["windows"]["all"]["realized"] == 100
    _, open_pos, closed, _ = pb.replay(fills, own())
    assert len(closed) == 1 and open_pos[0].side == "short" and open_pos[0].qty == 3 and open_pos[0].avg == 115


def test_publish_reads_files_and_labels_the_owner(tmp_path):
    import json
    (tmp_path / "journal").mkdir()
    (tmp_path / "journal" / "fills.json").write_text(json.dumps({f["id"]: f for f in [
        F(1, "2026-11-18T15:00:00+00:00", "BOT", 2, 10, sym="GOOGL", ref="order001"),
        F(2, "2026-11-19T15:00:00+00:00", "SLD", 2, 12, sym="GOOGL", ref="order001")]}))

    class S:
        def get(self, pid):
            return {"intent": {"type": "stock_buy", "meta": {"strategy": "swingdesk"}}} if pid == "order001" else None

    class R:
        docs = {}

        def publish(self, kind, doc):
            self.docs[kind] = doc
    r = R()
    d = pb.publish(tmp_path, S(), r, NOW)
    assert r.docs["pnl"] is d and d["windows"]["all"]["system"] == 4
    assert pb.owner_lookup(S())("order001") == ("system", "swingdesk") and pb.owner_lookup(S())(None)[0] == "app"


def test_week_starts_monday_new_york():
    fills = [F(1, "2026-11-12T15:00:00+00:00", "BOT", 1, 100), F(2, "2026-11-13T20:00:00+00:00", "SLD", 1, 90),
             F(3, "2026-11-16T15:00:00+00:00", "BOT", 1, 100), F(4, "2026-11-16T16:00:00+00:00", "SLD", 1, 105)]
    mon = datetime(2026, 11, 16, 20, 0, tzinfo=timezone.utc)
    w = pb.build(fills, own(), now=mon)["windows"]
    assert w["week"]["realized"] == 5 and w["month"]["realized"] == -5 and w["today"]["realized"] == 5


# ---- sales the fills don't explain, and expiries
def test_sell_larger_than_the_fills_explain_uses_ibkr_figure_not_a_short():
    fills = [F(1, "2026-11-18T15:00:00+00:00", "BOT", 5, 100),
             F(2, "2026-11-19T15:00:00+00:00", "SLD", 15, 110, realized=250.0, comm=1.0)]   # 10 bought before the log
    d = pb.build(fills, own(), now=NOW)
    assert d["windows"]["all"]["realized"] == 250.0            # IBKR's figure for the fill is already after fees
    _, open_pos, closed, gaps = pb.replay(fills, own())
    assert open_pos == [] and len(closed) == 1 and any("AAPL" in g for g in gaps)
    # no IBKR figure: the rest really opens the other way (a short that may be intended)
    _, open2, _, _ = pb.replay([fills[0], dict(fills[1], realized=None)], own())
    assert open2[0].side == "short" and open2[0].qty == 10


def test_combo_without_legs_uses_100_multiplier_its_own_key_and_expires():
    fills = [F(1, "2026-11-10T15:00:00+00:00", "BOT", 1, 2.0, sym="QQQ", sec="BAG", exp="20261113", perm=1),
             F(2, "2026-11-11T15:00:00+00:00", "SLD", 1, 3.0, sym="QQQ", sec="BAG", exp="20261218", perm=2)]
    for f in fills:
        f["mult"] = 1.0                                          # how journal.fill_row records a combo
    fills[0].update(k=600.0, right="C")                          # a single strike on a combo means nothing
    d = pb.build(fills, own(), snapshot={"at": "2026-11-20T17:00:00+00:00", "all_positions": []},
                 closes={"QQQ": {"2026-11-13": 620.0}}, now=NOW)
    q = sym(d, "QQQ")
    assert q["realized"]["all"] == -200                          # the expired combo (2.00 x 100 lost)
    _, open_pos, _, _ = pb.replay(fills, own())
    assert len(open_pos) == 2 and all(p.mult == 100 for p in open_pos)   # two combos, not one netted line


def test_exercised_option_is_not_counted_twice():
    opt = F(1, "2026-11-10T15:00:00+00:00", "BOT", 1, 2.0, sym="AMZN", sec="OPT", exp="20261113", k=100.0, right="C")
    closes = {"AMZN": {"2026-11-13": 120.0}}
    held_shares = {"at": "2026-11-20T17:00:00+00:00", "all_positions": [
        dict(account="U1", symbol="AMZN", sec_type="STK", qty=100, avg_cost=102.0, market_price=130.0)]}
    d = pb.build([opt], own(), snapshot=held_shares, closes=closes, now=NOW)
    amzn = sym(d, "AMZN")
    assert amzn["realized"]["all"] == 0 and amzn["open"] == (130 - 102) * 100   # value lives in the shares, once
    assert any("Exercised" in g for g in d["gaps"])
    # shares already sold (IBKR's figure) -> also not booked again
    sold = F(2, "2026-11-16T15:00:00+00:00", "SLD", 100, 125.0, sym="AMZN", realized=2300.0)
    d2 = pb.build([opt, sold], own(), snapshot={"at": "2026-11-20T17:00:00+00:00", "all_positions": []},
                  closes=closes, now=NOW)
    assert sym(d2, "AMZN")["realized"]["all"] == 2300.0
    # no shares anywhere -> intrinsic booked as before
    d3 = pb.build([opt], own(), snapshot={"at": "2026-11-20T17:00:00+00:00", "all_positions": []}, closes=closes,
                  now=NOW)
    assert sym(d3, "AMZN")["realized"]["all"] == (20 - 2) * 100


def test_each_period_keeps_its_own_biggest_names(monkeypatch):
    monkeypatch.setattr(pb, "TOP_SYMBOLS", 2)
    fills = []
    for i, (s, day, pnl) in enumerate([("AAA", "02", 900), ("BBB", "03", -800), ("CCC", "04", 700),
                                       ("TDY", "20", 5)]):
        fills += [F(2 * i, f"2026-10-{day}T15:00:00+00:00" if s != "TDY" else "2026-11-20T14:00:00+00:00",
                    "BOT", 1, 100, sym=s),
                  F(2 * i + 1, f"2026-10-{day}T16:00:00+00:00" if s != "TDY" else "2026-11-20T15:00:00+00:00",
                    "SLD", 1, 100 + pnl, sym=s)]
    names = {r["symbol"] for r in pb.build(fills, own(), now=NOW)["symbols"]}
    assert "TDY" in names and {"AAA", "BBB"} <= names and "CCC" not in names


def test_expiry_uses_completed_closes_only(tmp_path):
    import os
    (tmp_path / "corr").mkdir()
    f13 = tmp_path / "corr" / "closes-2026-11-13.json"
    f13.write_text('{"SPY": {"2026-11-12": 600.0, "2026-11-13": 604.0}}')
    noon = datetime(2026, 11, 13, 17, 0, tzinfo=timezone.utc).timestamp()          # 12:00 New York, mid-session
    os.utime(f13, (noon, noon))
    c = pb._local_closes(tmp_path)
    assert c["SPY"] == {"2026-11-12": 600.0}                    # the 13th was written on the 13th: maybe intraday
    (tmp_path / "corr" / "closes-2026-11-16.json").write_text('{"SPY": {"2026-11-13": 605.0}}')
    assert pb._local_closes(tmp_path)["SPY"]["2026-11-13"] == 605.0


def test_cache_written_after_the_close_keeps_that_days_bar(tmp_path):
    import os
    (tmp_path / "corr").mkdir()
    f = tmp_path / "corr" / "closes-2026-11-13.json"
    f.write_text('{"SPY": {"2026-11-13": 604.0}}')
    evening = datetime(2026, 11, 13, 22, 30, tzinfo=timezone.utc).timestamp()      # 17:30 New York, after the close
    os.utime(f, (evening, evening))
    assert pb._local_closes(tmp_path)["SPY"]["2026-11-13"] == 604.0


def test_oversized_sell_does_not_count_the_logged_buy_fee_twice():
    fills = [F(1, "2026-11-18T15:00:00+00:00", "BOT", 5, 100, comm=1.0),
             F(2, "2026-11-19T15:00:00+00:00", "SLD", 15, 110, realized=150.0, comm=1.0)]
    assert pb.build(fills, own(), now=NOW)["windows"]["all"]["realized"] == 150.0


def test_real_flip_to_short_opens_the_short_when_ibkr_shows_it():
    fills = [F(1, "2026-11-03T20:00:00+00:00", "BOT", 10, 100, sym="AMZN", ref="sys1"),
             F(2, "2026-11-03T22:00:00+00:00", "SLD", 30, 99, sym="AMZN", realized=-10)]
    snap = {"at": "2026-11-03T22:20:00+00:00", "all_positions": [
        dict(account="U1", symbol="AMZN", sec_type="STK", qty=-20, avg_cost=99, market_price=100)]}
    d = pb.build(fills, own(), snapshot=snap, now=NOW)
    assert d["windows"]["all"]["realized"] == -10
    assert d["open"]["stocks"] == -20 and not any("not explained" in g for g in d["gaps"])
    _, open_pos, _, _ = pb.replay(fills, own(), {("U1", "STK", "AMZN", None, None, None)})
    assert open_pos[0].side == "short" and open_pos[0].qty == 20
    _, no_short, _, _ = pb.replay(fills, own())                 # IBKR doesn't show a short -> old shares, its figure
    assert no_short == []


def test_option_open_pnl_ignores_a_stale_close_with_no_bid_or_ask():
    from ibkr_bridge.liveview import _mid
    assert _mid({"last": 5.0, "prevClose": 5.0, "bid": None, "ask": None}) is None          # old close only
    assert _mid({"last": 2.0, "prevClose": 5.0}) == 2.0                                     # a print today
    assert _mid({"last": 5.0, "prevClose": 5.0, "bid": 1.5, "ask": 2.5}) == 2.0             # live book wins


# ---- system and app results are split: who bought decides whose result it is
def own3(asked=("ask1",), system=("sys1",)):
    def owner_of(ref):
        if not ref:
            return ("app", None)
        if ref in asked:
            return ("asked", "ask")
        return ("system", "swingdesk" if ref in system else None)
    return owner_of


def test_system_sells_and_the_owners_rebuy_is_the_owners_result():
    # the crash protocol sells the system's 10, the owner buys 10 through Claude, the stop sells them
    fills = [F(1, "2026-11-17T15:00:00+00:00", "BOT", 10, 100, sym="MSFT", ref="sys1"),
             F(2, "2026-11-20T15:00:00+00:00", "SLD", 10, 90, sym="MSFT", ref="crash1"),
             F(3, "2026-11-20T16:00:00+00:00", "BOT", 10, 92, sym="MSFT", ref="ask1"),
             F(4, "2026-11-20T17:00:00+00:00", "SLD", 10, 91, sym="MSFT", ref="stop1")]
    w = pb.build(fills, own3(), now=NOW)["windows"]["today"]
    assert w["by"]["system"]["realized"] == -100 and w["by"]["asked"]["realized"] == -10
    assert w["by"]["app"]["realized"] == 0
    assert w["strategies"] == [{"key": "swingdesk", "label": w["strategies"][0]["label"], "realized": -100}]


def test_one_position_bought_by_both_is_split_by_quantity():
    # the system bought 4 at 100, the owner added 6 at 90 in the IBKR app, the stop sold all 10 at 80
    fills = [F(1, "2026-11-16T15:00:00+00:00", "BOT", 4, 100, sym="HD", ref="sys1", comm=-1.0),
             F(2, "2026-11-20T16:00:00+00:00", "BOT", 6, 90, sym="HD", comm=-1.0),
             F(3, "2026-11-20T17:00:00+00:00", "SLD", 10, 80, sym="HD", ref="stop1", comm=-1.0)]
    d = pb.build(fills, own3(), now=NOW)
    w = d["windows"]["week"]
    sysv = 4 * (80 - 100) - 1.0 - 1.0 * 4 / 10
    appv = 6 * (80 - 90) - 1.0 - 1.0 * 6 / 10
    assert w["by"]["system"]["realized"] == round(sysv, 2) and w["by"]["app"]["realized"] == round(appv, 2)
    assert w["realized"] == round(sysv + appv, 2)               # the split never changes the total
    assert w["yours"] == round(appv, 2) and w["system"] == round(sysv, 2)
    r = sym(d, "HD")
    assert set(r["by"]) == {"system", "app"} and r["owners"] == ["app", "system"]


def test_open_pnl_is_split_by_who_bought():
    fills = [F(1, "2026-11-19T15:00:00+00:00", "BOT", 10, 100, sym="AAA", ref="sys1"),
             F(2, "2026-11-20T15:00:00+00:00", "BOT", 10, 90, sym="AAA")]
    snap = {"at": "2026-11-20T17:00:00+00:00",
            "all_positions": [{"account": "U1", "symbol": "AAA", "sec_type": "STK", "qty": 20, "avg_cost": 95.0,
                               "market_price": 94.0}]}
    d = pb.build(fills, own3(), snapshot=snap, now=NOW)
    assert d["open"]["by"]["system"] == -60.0 and d["open"]["by"]["app"] == 40.0 and d["open"]["total"] == -20.0


def test_a_tapped_system_order_stays_the_systems_and_claudes_own_ask_is_the_system():
    class S:
        def __init__(self, rows):
            self.rows = rows

        def get(self, k):
            return self.rows.get(k)
    rows = {"a": {"intent": {"meta": {"strategy": "swingdesk"}}, "status": "filled"},          # tapped in Orders
            "b": {"intent": {"meta": {"strategy": "ask", "asked": True}}},                     # the chat
            "c": {"intent": {"meta": {"strategy": "ask", "asked": True, "auto": True}}},       # Claude's own
            "d": {"intent": {"meta": {"strategy": "reentry", "asked": True, "claude_decided": True}}},
            "e": {"intent": {"meta": {"strategy": "ask", "check": True}}}}               # an app button
    o = pb.owner_lookup(S(rows))
    assert [o(k)[0] for k in "abcde"] == ["system", "asked", "system", "system", "asked"]
    assert o(None) == ("app", None)


def test_a_split_missing_from_the_fills_is_neither_a_loss_nor_a_short():
    # 1 share bought at 1,000 in the IBKR app, a 10:1 split overnight, the stop sells 10 at 90
    fills = [F(1, "2026-11-19T17:00:00+00:00", "BOT", 1, 1000, sym="CAT"),
             F(2, "2026-11-20T15:00:00+00:00", "SLD", 10, 90, sym="CAT", ref="stop1", realized=-102),
             F(3, "2026-11-20T17:00:00+00:00", "BOT", 10, 88, sym="CAT")]
    d = pb.build(fills, own3(), now=NOW)
    w = d["windows"]["today"]
    assert w["realized"] == -102                                             # IBKR's own figure, not 90 - 1,000
    assert w["by"]["app"]["realized"] == w["realized"] and w["by"]["system"]["realized"] == 0
    # no IBKR figure on the sale: the split is detected (same money, 10x the shares)
    fills[1] = F(2, "2026-11-20T15:00:00+00:00", "SLD", 10, 90, sym="CAT", ref="stop1")
    d = pb.build(fills, own3(), now=NOW)
    assert d["windows"]["today"]["realized"] == -100
    assert any("CAT (10:1)" in g for g in d["gaps"])


def test_old_shares_sold_at_a_big_loss_or_a_flip_short_are_not_splits():
    # 1 logged buy + 1 from before the journal, sold at -50% with IBKR's figure: IBKR's number, no split
    fills = [F(1, "2026-11-19T15:00:00+00:00", "BOT", 1, 100, sym="AAA"),
             F(2, "2026-11-20T15:00:00+00:00", "SLD", 2, 50, sym="AAA", realized=-102)]
    d = pb.build(fills, own3(), now=NOW)
    assert d["windows"]["today"]["realized"] == -102 and not any("Split" in g for g in d["gaps"])
    # sold 2 of 1 at 60 and IBKR shows the account short: a real flip, not a split
    fills = [F(1, "2026-11-19T15:00:00+00:00", "BOT", 1, 100, sym="BBB"),
             F(2, "2026-11-20T15:00:00+00:00", "SLD", 2, 60, sym="BBB")]
    snap = {"at": "2026-11-20T17:00:00+00:00", "all_positions": [
        {"account": "U1", "symbol": "BBB", "sec_type": "STK", "qty": -1, "avg_cost": 60, "market_price": 60}]}
    d = pb.build(fills, own3(), snapshot=snap, now=NOW)
    assert d["windows"]["today"]["realized"] == -40 and not any("Split" in g for g in d["gaps"])


def test_a_real_crash_is_not_mistaken_for_a_split():
    fills = [F(1, "2026-11-19T15:00:00+00:00", "BOT", 2, 100, sym="AAA"),
             F(2, "2026-11-20T15:00:00+00:00", "SLD", 2, 50, sym="AAA")]       # -50%: same shares, no split
    assert pb.build(fills, own3(), now=NOW)["windows"]["today"]["realized"] == -100
