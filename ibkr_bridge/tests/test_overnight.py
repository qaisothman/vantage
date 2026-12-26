"""24h watch (overnight.py): sessions, triggers once per night, severe trims, outside-RTH orders."""
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ibkr_bridge import overnight as ov
from ibkr_bridge.broker import describe
from ibkr_bridge.config import Config, OvernightConfig

ET = ZoneInfo("America/New_York")
CFG = OvernightConfig()


def at(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=ET)


def test_sessions_and_weekend():
    assert ov.session(at(2026, 10, 21, 3)) == "overnight"       # Wed 03:00
    assert ov.session(at(2026, 10, 21, 5)) == "pre"
    assert ov.session(at(2026, 10, 21, 10)) == "regular"
    assert ov.session(at(2026, 10, 21, 17)) == "after"
    assert ov.session(at(2026, 10, 21, 21)) == "overnight"
    assert ov.session(at(2026, 10, 23, 20, 30)) == "closed"      # Friday night
    assert ov.session(at(2026, 10, 24, 12)) == "closed"          # Saturday
    assert ov.session(at(2026, 10, 25, 17)) == "closed"          # Sunday before futures reopen
    assert ov.session(at(2026, 10, 25, 18, 30)) == "overnight"   # Sunday evening: futures trade
    # one night = 16:00 -> next open; Friday after-hours leads into Monday
    assert ov.night_key(at(2026, 10, 21, 17)) == ov.night_key(at(2026, 10, 22, 8)) == "2026-10-22"
    assert ov.night_key(at(2026, 10, 25, 19)) == "2026-10-26"
    assert ov.last_us_close(at(2026, 10, 26, 2)) == at(2026, 10, 23, 16)


def _board(es, nq=None, **extra):
    rows = [dict(symbol="ES=F", name="S&P 500 futures", region="US", chg=es, last=6000.0),
            dict(symbol="NQ=F", name="Nasdaq futures", region="US", chg=nq if nq is not None else es, last=20000.0)]
    for s, c in extra.items():
        sym = {"N225": "^N225", "BTC": "BTC-USD"}[s]
        rows.append(dict(symbol=sym, name=sym, region="Japan" if s == "N225" else "Crypto", chg=c, last=1.0))
    return rows


def test_levels_and_triggers():
    lv, tr = ov.assess(_board(-0.004), [], CFG)
    assert lv == "none" and not tr
    lv, tr = ov.assess(_board(-0.015), [], CFG)
    assert lv == "watch" and tr[0]["key"] == "fut-watch"
    lv, tr = ov.assess(_board(-0.025, N225=-0.03), [], CFG)
    assert lv == "shock" and {t["key"] for t in tr} == {"fut-shock", "idx-^N225"}
    lv, tr = ov.assess(_board(-0.04), [], CFG)
    assert lv == "severe"
    held = [dict(symbol="CAT", book="live", qty=10, chg=-0.06, ext=94.0, close=100.0, session="after"),
            dict(symbol="GOOGL", book="paper", qty=10, chg=0.06, ext=106.0, close=100.0, session="after")]
    lv, tr = ov.assess(_board(-0.002), held, CFG)
    keys = {t["key"] for t in tr}
    assert lv == "none" and "held-shock-CAT" in keys and "held-up-GOOGL-paper" in keys   # books kept apart


def test_trims_only_severe_and_tradeable_sessions():
    held = [dict(symbol="TQQQ", book="live", qty=11, account="U1234567", chg=-0.07, ext=93.0, close=100.0, session="pre"),
            dict(symbol="CAT", book="paper", qty=10, chg=-0.10, ext=90.0, close=100.0, session="pre"),
            dict(symbol="KO", book="live", qty=20, chg=-0.02, ext=98.0, close=100.0, session="pre")]
    assert ov.trims(held, "shock", CFG, "pre")[0]["symbol"] == "CAT"          # stock already -10%: trim even on shock
    assert [t["symbol"] for t in ov.trims(held[:1], "shock", CFG, "pre")] == []  # leveraged only on severe
    t = ov.trims(held, "severe", CFG, "pre")
    assert [x["symbol"] for x in t] == ["TQQQ", "CAT"]                           # KO untouched
    tq = t[0]
    assert tq["outside_rth"] and tq["qty"] == 5 and tq["keep_qty"] == 6
    assert tq["limit"] == round(93 * (1 - ov.TRIM_SLIP), 2)
    assert tq["account"] == "live" and tq["purpose"] == "sleeve" and tq["ibkr_account"] == "U1234567"
    assert "account" not in t[1]                                                  # paper: autopilot
    night = ov.trims(held, "severe", CFG, "overnight")                          # IBKR OVERNIGHT venue 20:00-03:50
    assert night and all(i["overnight"] for i in night)
    lines = describe({k: v for k, v in tq.items() if k not in ("account", "purpose")})
    assert lines[0].startswith("SELL 5 TQQQ") and "extended hours" in lines[0] and "6 shares that stay" in lines[1]


def test_long_term_funds_and_inverse_funds_are_never_trimmed():
    held = [dict(symbol=s, book="live", qty=10, chg=c, ext=round(100 * (1 + c)), close=100.0, session="pre")
            for s, c in (("VTI", -0.12), ("SQQQ", 0.07), ("TQQQ", -0.07))]
    assert [t["symbol"] for t in ov.trims(held, "severe", CFG, "pre", core={"VTI"})] == ["TQQQ"]


def test_context_belongs_to_its_night(tmp_path):
    (tmp_path / "overnight.json").write_text(json.dumps(dict(night="2026-10-22", level="watch", futures=-0.015, why=[])))
    c = ov.context(tmp_path, at(2026, 10, 22, 6))
    assert c["text"] == "Futures -1.5% overnight" and c["level"] == "watch"
    assert ov.context(tmp_path, at(2026, 10, 23, 6)) is None


def test_board_futures_vs_cash_close_and_held_rows():
    now = at(2026, 10, 22, 6)
    close_t = at(2026, 10, 21, 15, 45)
    bars = [(close_t - timedelta(minutes=15), 5990.0), (close_t, 6000.0), (at(2026, 10, 21, 16), 6010.0),
            (at(2026, 10, 22, 5, 45), 5880.0)]
    rows = ov.board_rows({"ES=F": dict(bars=bars, prev=5980.0), "^N225": dict(bars=[(now, 39000.0)], prev=40000.0)}, now)
    es = next(r for r in rows if r["symbol"] == "ES=F")
    assert es["chg"] == -0.02                                                     # vs the 16:00 cash close, not settle
    nk = next(r for r in rows if r["symbol"] == "^N225")
    assert nk["chg"] == -0.025
    held = ov.held_rows([dict(symbol="CAT", qty=10, book="live")],
                        {"CAT": [(close_t, 100.0), (at(2026, 10, 22, 5, 30), 95.0)]}, now)
    assert held[0]["close"] == 100.0 and held[0]["chg"] == -0.05


class _Remote:
    def __init__(self):
        self.alerts, self.docs = [], {}

    def alert(self, title, body, ticker="MARKET", priority="high", kind=None, **kw):
        self.alerts.append((title, kind))

    def publish(self, kind, doc):
        self.docs[kind] = doc


class _Bridge:
    def __init__(self, tmp):
        self.cfg = Config(state_dir=str(tmp))
        self.proposed = []

    def propose(self, it, now=None):
        self.proposed.append(it)
        return {"intent": it, "status": "proposed"}


def test_run_pushes_once_per_night_and_trims(tmp_path, monkeypatch):
    br, rm = _Bridge(tmp_path), _Remote()
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({"all_positions": [
        dict(symbol="UPRO", sec_type="STK", qty=10, account="U1234567")]}))
    now = at(2026, 10, 22, 7)
    close_t = at(2026, 10, 21, 15, 45)
    monkeypatch.setattr(ov, "fetch_board", lambda n: {"ES=F": dict(bars=[(close_t, 6000.0), (now, 5760.0)], prev=6000.0),
                                                      "NQ=F": dict(bars=[(close_t, 20000.0), (now, 19200.0)], prev=20000.0)})
    monkeypatch.setattr(ov, "fetch_ext", lambda syms: {"UPRO": [(close_t, 100.0), (now, 94.0)]})
    monkeypatch.setattr("ibkr_bridge.remote.push", lambda *a, **k: None)
    d = ov.run(br, rm, now, log=lambda *a: None)
    assert d["level"] == "severe" and rm.docs["global"]["session"] == "pre"
    assert [p["symbol"] for p in br.proposed] == ["UPRO"] and br.proposed[0]["outside_rth"]
    n = len(rm.alerts)
    ov.run(br, rm, now + timedelta(minutes=5), log=lambda *a: None)
    assert len(rm.alerts) == n and len(br.proposed) == 1                           # once per night


def test_stale_foreign_drop_is_not_a_shock():
    """A foreign index drop printed before Friday's US session is stale by Monday and does not set 'shock'."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from ibkr_bridge import overnight as ov
    from ibkr_bridge.config import OvernightConfig
    et = ZoneInfo("America/New_York")
    now = datetime(2026, 11, 2, 7, 30, tzinfo=et)                       # Monday pre-market
    fri_asia = datetime(2026, 10, 30, 2, 30, tzinfo=et)                  # before Friday's US close
    mon_asia = datetime(2026, 11, 2, 2, 30, tzinfo=et)
    data = {"^KS11": {"bars": [(fri_asia - timedelta(hours=1), 100.0), (fri_asia, 96.0)], "prev": 100.0}}
    rows = ov.board_rows(data, now)
    assert rows[0]["fresh"] is False
    assert ov.assess(rows, [], OvernightConfig())[0] == "none"
    data["^KS11"]["bars"].append((mon_asia, 92.0))
    data["^KS11"]["prev"] = 96.0
    rows = ov.board_rows(data, now)
    assert rows[0]["fresh"] is True and ov.assess(rows, [], OvernightConfig())[0] == "shock"


def test_paper_copies_never_use_the_nights_cap(tmp_path, monkeypatch):
    """Paper and real copies of a held stock have their own keys. Paper ones go to the inbox only and never use the
    night's push cap, so a real holding's alert is never crowded out."""
    br = _Bridge(tmp_path)
    br.cfg.overnight.max_pushes = 3                                  # 10 paper copies would use it up first
    sent = []
    rm = _Remote()
    rm.alert = lambda title, body, ticker="MARKET", priority="high", kind=None, **kw: sent.append((title, kw))
    syms = ["AA", "BB", "CC", "DD", "EE", "FF", "GG", "HH", "II", "JJ"]
    (tmp_path / "ibkr_snapshot.json").write_text(json.dumps({"account": {"positions": [
        dict(symbol=s, sec_type="STK", qty=10) for s in syms]}}))
    (tmp_path / "ibkr_live_snapshot.json").write_text(json.dumps({"all_positions": [
        dict(symbol="CAT", sec_type="STK", qty=10, account="U1")]}))
    now = at(2026, 10, 22, 7)
    close_t = at(2026, 10, 21, 15, 45)
    monkeypatch.setattr(ov, "fetch_board", lambda n: {"ES=F": dict(bars=[(close_t, 6000.0), (now, 5990.0)], prev=6000.0)})
    monkeypatch.setattr(ov, "fetch_ext", lambda ss: {s: [(close_t, 100.0), (now, 93.0)] for s in ss})
    monkeypatch.setattr("ibkr_bridge.remote.push", lambda *a, **k: None)
    ov.run(br, rm, now, log=lambda *a: None)
    cat = [k for t, k in sent if t.startswith("CAT ")]
    assert cat and cat[0].get("book") != "paper"                       # the real holding still gets its alert
    papers = [k for t, k in sent if t[:2] in syms]
    assert papers and all(k.get("book") == "paper" and k.get("push") is False and k.get("route") is False
                          for k in papers)
