"""The option-bet cap: MAX_BET ($500) of premium a bet, a week's option result of at least -WEEK_LOSS ($1,000)."""
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from ibkr_bridge import optcap

ET = ZoneInfo("America/New_York")
MON = datetime(2026, 12, 14, 15, 0, tzinfo=ET)          # a Monday afternoon
WED = datetime(2026, 12, 16, 15, 0, tzinfo=ET)


def _fill(i, t, side, qty, px, ref=None, sym="SPY", k=600, right="C", exp="20261218", perm=None, comm=-1.0):
    return dict(id=f"e{i}", acct="U1", book="real", t=t.astimezone(timezone.utc).isoformat(), sec="OPT", sym=sym,
                exp=exp, k=k, right=right, side=side, qty=qty, px=px, mult=100.0, ref=ref, comm=comm, realized=None,
                perm=perm or i, otype="LMT")


def _state(tmp_path, fills):
    (tmp_path / "journal").mkdir(parents=True, exist_ok=True)
    (tmp_path / "journal" / "fills.json").write_text(json.dumps({f["id"]: f for f in fills}))
    optcap._CACHE.clear()
    return tmp_path


def _bet(qty, px, **meta):
    return dict(type="option_buy", symbol="SPY", qty=qty, limit=px, account="live", right="C", strike=600,
                expiry="20261218", meta=dict(strategy="ask", **meta))


def test_one_bet_has_a_cap_and_protection_is_not_a_bet(tmp_path):
    st = _state(tmp_path, [])
    assert optcap.violation(st, None, _bet(2, 2.50), now=WED) is None                  # $500: fits exactly
    v = optcap.violation(st, None, _bet(1, 7.00), now=WED)
    assert v and v.startswith("option bet:") and "$700" in v
    assert optcap.violation(st, None, _bet(5, 7.00, hedge=True), now=WED) is None      # a hedge put protects
    assert optcap.violation(st, None, {**_bet(5, 7.00), "account": "paper"}, now=WED) is None   # paper
    spread = dict(type="debit_spread_open", symbol="QQQ", qty=3, limit=2.50, account="live", meta={})
    assert optcap.violation(st, None, spread, now=WED)                                  # $750 debit spread


def test_the_cap_is_hard_the_owners_tap_cant_waive_it():
    from ibkr_bridge import overlimit
    msg = "option bet: $700 of premium is over the $500 cap for one bet"
    assert not any(s in msg for s in overlimit.SOFT)
    msg2 = ("option bet: this week's options are at $-800 realized with $0 of bets still open — $400 more could "
            "take the week past the $1,000 weekly limit; no new option bets until Monday")
    assert not any(s in msg2 for s in overlimit.SOFT)


def test_adjust_shrinks_to_the_room_and_never_grows(tmp_path):
    st = _state(tmp_path, [])
    out, note = optcap.adjust(st, None, _bet(5, 2.00), now=WED)                         # $1,000 -> 2 contracts
    assert out["qty"] == 2 and out["meta"]["optcap"]["shrunkFrom"] == 5 and "500" in note
    same, n2 = optcap.adjust(st, None, _bet(2, 2.00), now=WED)
    assert same["qty"] == 2 and n2 is None
    one, n3 = optcap.adjust(st, None, _bet(1, 9.00), now=WED)                           # 1 contract over the cap: refused
    assert one["qty"] == 1 and n3 is None and optcap.violation(st, None, one, now=WED)


def test_the_week_counts_realized_option_results_and_bets_still_open(tmp_path):
    fills = [_fill(1, datetime(2026, 12, 9, 10, 0, tzinfo=ET), "BOT", 2, 10.00),         # last week: -$2,000
             _fill(2, datetime(2026, 12, 10, 10, 0, tzinfo=ET), "SLD", 2, 0.00),
             _fill(3, MON.replace(hour=10), "BOT", 1, 4.00, k=610),                       # this week: -$400
             _fill(4, MON.replace(hour=11), "SLD", 1, 0.01, k=610),
             _fill(5, WED.replace(hour=10), "BOT", 1, 3.00, k=620, ref="p9"),            # open, opened this week
             _fill(6, datetime(2026, 12, 11, 10, 0, tzinfo=ET), "BOT", 1, 9.00, k=630)]   # open since last week: its
    # loss lands in the week it is closed, not before
    st = _state(tmp_path, fills)
    w = optcap.week(st, None, now=WED)
    assert w["start"] == "2026-12-14"
    assert -403 < w["realized"] < -397                                                   # last week's loss not in it
    assert w["openRisk"] == 300.0
    assert abs(optcap.room(st, None, now=WED) - 298.0) < 0.01                            # -401 - 300 - $1 fee = -702
    assert optcap.violation(st, None, _bet(1, 2.90), now=WED) is None
    v = optcap.violation(st, None, _bet(1, 3.00), now=WED)
    assert v and "weekly limit" in v
    out, _ = optcap.adjust(st, None, _bet(3, 2.00), now=WED)                            # room $298 -> 1 contract
    assert out["qty"] == 1


def test_a_win_this_week_gives_room_back_only_as_far_as_the_cap(tmp_path):
    fills = [_fill(1, MON.replace(hour=10), "BOT", 1, 3.00, sym="AAPL", k=400, right="C"),
             _fill(2, MON.replace(hour=11), "SLD", 1, 20.00, sym="AAPL", k=400, right="C")]
    st = _state(tmp_path, fills)
    assert optcap.week(st, None, now=WED)["realized"] > 1600
    assert optcap.room(st, None, now=WED) == optcap.MAX_BET                             # a win never lifts the cap
    assert optcap.violation(st, None, _bet(1, 6.00), now=WED)


def test_the_owners_app_bets_over_the_cap_ring_once(tmp_path):
    fills = [_fill(1, WED.replace(hour=10), "BOT", 5, 4.00, perm=77),                    # owner's app: $2,000
             _fill(2, WED.replace(hour=10, minute=1), "BOT", 1, 3.00, k=605, perm=78),   # owner's app: $300
             _fill(3, WED.replace(hour=10, minute=2), "BOT", 5, 3.00, k=610, ref="p1", perm=79)]   # the system's
    st = _state(tmp_path, fills)
    rang = []
    optcap.watch(st, None, lambda t, b: rang.append((t, b)), now=WED, log=lambda m: None)
    bets = [r for r in rang if "cap:" in r[0]]
    assert len(bets) == 1 and "$2,000" in bets[0][1] and "SPY" in bets[0][0]           # not the $300 / the system's
    week = [r for r in rang if "weekly" in r[0]]
    assert len(week) == 1 and "at risk" in week[0][1]                                    # $3,800 open, nothing lost yet
    optcap.watch(st, None, lambda t, b: rang.append((t, b)), now=WED, log=lambda m: None)
    assert len(rang) == 2                                                                # once per order, once a week


def test_a_failed_ring_is_tried_again(tmp_path):
    st = _state(tmp_path, [_fill(1, WED.replace(hour=10), "BOT", 5, 4.00, perm=77)])

    def boom(t, b):
        raise RuntimeError("push down")
    optcap.watch(st, None, boom, now=WED, log=lambda m: None)
    rang = []
    optcap.watch(st, None, lambda t, b: rang.append(t), now=WED, log=lambda m: None)
    assert len([t for t in rang if "cap:" in t]) == 1


def test_the_option_cap_is_a_warning_on_a_real_option_bet(tmp_path):
    """The bet keeps its size and the cap is written on it as a warning."""
    from ibkr_bridge.tests.test_accounts import setup
    b, _ = setup(tmp_path)
    _state(b.cfg.state_path, [])
    now = datetime(2026, 12, 16, 11, 0, tzinfo=ET)
    p = b.propose(_bet(5, 2.00), now=now)
    m = p["intent"]["meta"]
    assert p["intent"]["qty"] == 5 and any("option-bet cap" in w and "2 of 5" in w for w in m["warnings"]), m
    q = b.propose(_bet(1, 7.00), now=now)
    assert "option bet:" not in (q.get("message") or "")
    assert any("option bet:" in w for w in q["intent"]["meta"].get("warnings") or []), q["intent"]["meta"]


# ---- spreads, working orders and repeated rings
def test_a_debit_spread_counts_its_net_debit_not_the_long_leg(tmp_path):
    t = MON.replace(hour=10)
    st = _state(tmp_path, [_fill(1, t, "BOT", 1, 10.00, ref="sp1", k=600, perm=7),
                           _fill(2, t, "SLD", 1, 6.00, ref="sp1", k=610, perm=7)])
    w = optcap.week(st, None, now=WED)
    assert w["openRisk"] == 400.0                                       # 1000 - 600, not 1000
    assert optcap.room(st, None, now=WED) == optcap.MAX_BET


def test_a_buy_back_of_a_sold_option_is_not_a_bet_and_app_spreads_ring_their_net(tmp_path):
    t = MON.replace(hour=10)
    st = _state(tmp_path, [
        _fill(1, t, "SLD", 1, 6.00, k=550, right="P", perm=11),                     # the owner sold a put (app)
        _fill(2, t.replace(hour=11), "BOT", 1, 6.00, k=550, right="P", perm=12),    # ... and bought it back
        _fill(3, t.replace(hour=12), "BOT", 1, 10.00, k=600, perm=13),              # an app call spread, net $500
        _fill(4, t.replace(hour=12), "SLD", 1, 5.00, k=610, perm=13),
        dict(_fill(5, t.replace(hour=12), "BOT", 1, 5.00, perm=13), sec="BAG", mult=1.0)])   # the combo row
    rang = []
    optcap.watch(st, None, lambda title, body: rang.append((title, body)), now=MON.replace(hour=13),
                 log=lambda *a: None)
    assert rang == []                                                   # $500 net: within the cap; no buy-back ring


def test_working_and_approved_bets_count_before_their_fills_arrive(tmp_path):
    from types import SimpleNamespace as NS
    st = _state(tmp_path, [])
    rows = [dict(id=f"w{i}", status="submitted", created_at=MON.astimezone(timezone.utc).isoformat(),
                 submitted_at=MON.astimezone(timezone.utc).isoformat(), intent=_bet(2, 2.00)) for i in range(2)]
    store = NS(list=lambda statuses=None, limit=0: [r for r in rows if r["status"] in statuses], get=lambda i: None)
    w = optcap.week(st, store, now=WED)
    assert w["pending"] == 800.0 and w["worst"] == -800.0
    assert optcap.room(st, store, now=WED) == 200.0                     # 1,000 - 800
    assert optcap.violation(st, store, _bet(2, 1.50), now=WED)          # $300 more would pass the week
    assert optcap.week(st, store, now=WED, skip="w0")["pending"] == 400.0    # its own row is skipped


def test_adds_this_week_to_an_older_position_count(tmp_path):
    fri = datetime(2026, 12, 11, 10, 0, tzinfo=ET)
    st = _state(tmp_path, [_fill(1, fri, "BOT", 1, 5.00, ref="a"),
                           _fill(2, MON.replace(hour=10), "BOT", 2, 5.00, ref="b")])
    assert optcap.week(st, None, now=WED)["openRisk"] == 1000.0         # Monday's 2 contracts, not Friday's


def test_an_unreadable_journal_is_unknown_not_zero(tmp_path):
    (tmp_path / "journal").mkdir()
    optcap._CACHE.clear()
    assert "can't be read" in optcap.violation(tmp_path, None, _bet(1, 2.00), now=WED)       # missing
    (tmp_path / "journal" / "fills.json").write_text('{"x": {"sym"')
    optcap._CACHE.clear()
    assert "can't be read" in optcap.violation(tmp_path, None, _bet(1, 2.00), now=WED)       # half written


def test_a_failed_ring_never_makes_an_earlier_one_ring_again(tmp_path):
    t = MON.replace(hour=10)
    st = _state(tmp_path, [_fill(1, t, "BOT", 1, 7.00, perm=21), _fill(2, t.replace(hour=11), "BOT", 1, 8.00, perm=22)])
    rang, calls = [], {"n": 0}

    def alert(title, body):
        calls["n"] += 1
        if calls["n"] == 2:
            raise TimeoutError()
        rang.append(body)
    optcap.watch(st, None, alert, now=MON.replace(hour=13), log=lambda *a: None)
    optcap.watch(st, None, lambda title, body: rang.append(body), now=MON.replace(hour=13, minute=5),
                 log=lambda *a: None)
    bets = [b for b in rang if b.startswith("You bought")]
    assert len(bets) == 2 and "$700" in bets[0] and "$800" in bets[1]   # the $700 one rang once, the $800 one retried
    assert sum("weekly limit" in b for b in rang) == 1                  # $1,500 open: the week's ring, once


def test_an_option_the_owner_sold_this_week_adds_no_bet_risk(tmp_path):
    t = MON.replace(hour=10)
    st = _state(tmp_path, [_fill(1, t, "SLD", 1, 8.00, k=550, right="P", perm=31)])      # a sold put, still open
    w = optcap.week(st, None, now=WED)
    assert w["openRisk"] == 0.0                                          # premium received, not premium at risk


def test_chat_can_make_a_working_bet_smaller_not_bigger(tmp_path):
    from types import SimpleNamespace as NS
    from ibkr_bridge import chatops
    from ibkr_bridge.store import Store
    st0 = _state(tmp_path, [])
    st = Store(tmp_path / "b.db")
    p = st.add(dict(type="option_buy", symbol="SPY", qty=2, limit=1.50, account="live", right="C", strike=600,
                    expiry="20261218", meta={"strategy": "ask"}), [])
    st.set_status(p["id"], "submitted", "ids [1]")
    calls = []

    class B:
        cfg = NS(state_path=st0)
        store = st

        def _with_broker(self, ro, fn, live=False, account=None):
            class Br:
                def modify_working(s, ref, limit=None, qty=None):
                    calls.append((limit, qty)); return 1
            return fn(Br())
    chatops.queue(st0, "modify", p["id"], qty=3)                         # inside the $500 cap, and still not approved
    r = chatops.process(B())
    assert calls == [] and "more than the owner approved" in r[0], r
    chatops.queue(st0, "modify", p["id"], qty=1)
    r = chatops.process(B())
    assert calls == [(None, 1)], r


# ---- part fills
def _store(rows):
    from types import SimpleNamespace as NS
    return NS(list=lambda statuses=None, limit=0: [r for r in rows if r["status"] in statuses], get=lambda i: None)


def test_two_bets_approved_within_a_minute_both_count(tmp_path):
    st = _state(tmp_path, [_fill(1, MON.replace(hour=10), "SLD", 1, 1.0, k=500, right="P", perm=40)])
    rows = []
    store = _store(rows)
    assert optcap.violation(st, store, _bet(2, 2.00), now=WED) is None
    rows.append(dict(id="w1", status="submitted", created_at=WED.isoformat(), submitted_at=WED.isoformat(),
                     intent=_bet(2, 2.00)))
    rows.append(dict(id="w2", status="approved", created_at=WED.isoformat(), submitted_at=WED.isoformat(),
                     intent=_bet(2, 2.00)))
    w = optcap.week(st, store, now=WED)                                   # same minute: the fills part is cached
    assert w["pending"] == 800.0


def test_a_partly_filled_or_last_weeks_working_bet_counts_its_rest(tmp_path):
    fri = datetime(2026, 12, 11, 10, 0, tzinfo=ET)
    st = _state(tmp_path, [_fill(1, MON.replace(hour=10), "BOT", 1, 2.00, ref="w1")])
    rows = [dict(id="w1", status="submitted", created_at=MON.isoformat(), submitted_at=MON.isoformat(),
                 intent=_bet(3, 2.00)),                                    # 1 of 3 filled: $400 still working
            dict(id="w2", status="submitted", created_at=fri.isoformat(), submitted_at=fri.isoformat(),
                 intent=_bet(1, 1.50))]                                    # a GTC bet from last week
    w = optcap.week(st, _store(rows), now=WED)
    assert w["pending"] == 550.0 and w["openRisk"] == 200.0


def test_a_short_from_another_order_never_hides_a_bought_bet(tmp_path):
    t = MON.replace(hour=10)
    st = _state(tmp_path, [_fill(1, t, "SLD", 1, 3.00, k=550, right="P", perm=51),     # the owner's credit spread
                           _fill(2, t, "BOT", 1, 1.50, k=540, right="P", perm=51),
                           _fill(3, t, "BOT", 1, 5.00, k=600, right="P", perm=52)])   # a separate bought put
    assert optcap.week(st, None, now=WED)["openRisk"] == 500.0


def test_the_cap_uses_the_fills_it_read_not_a_second_read(tmp_path, monkeypatch):
    from ibkr_bridge import pnlbook
    st = _state(tmp_path, [_fill(1, MON.replace(hour=10), "BOT", 2, 3.00, ref="x")])
    real = pnlbook.load_inputs
    monkeypatch.setattr(pnlbook, "load_inputs", lambda *a, **k: dict(real(*a, **k), fills=[]))   # a torn 2nd read
    assert optcap.week(st, None, now=WED)["openRisk"] == 600.0


def test_the_journal_is_written_whole_then_renamed(tmp_path, monkeypatch):
    import json as _j
    import pathlib
    from ibkr_bridge import journal
    f = tmp_path / "journal" / "fills.json"
    seen = []
    orig = pathlib.Path.write_text
    monkeypatch.setattr(pathlib.Path, "write_text", lambda self, *a, **k: (seen.append(self.name), orig(self, *a, **k))[1])
    journal.record(f, [dict(id="e1", sym="SPY")])
    journal.record(f, [dict(id="e2", sym="QQQ")])
    assert set(_j.loads(f.read_text())) == {"e1", "e2"} and not list(f.parent.glob("*.tmp"))
    assert seen and "fills.json" not in seen                              # never written in place
