"""Earnings watch: the owner hears about a report on a name they follow before the close, not after."""
import json
from datetime import datetime

from ibkr_bridge import earnwatch as ew
from ibkr_bridge.store import ET

NOW = datetime(2026, 11, 11, 13, 12, tzinfo=ET)


class _Rem:
    def __init__(self):
        self.sent = []

    def alert(self, title, body, ticker="MARKET", priority="high", kind=None, **kw):
        self.sent.append(dict(title=title, body=body, ticker=ticker, kind=kind, **kw))


def setup(tmp, earnings, answers=()):
    (tmp / "events").mkdir(exist_ok=True)
    (tmp / "events" / "doc.json").write_text(json.dumps(dict(earnings=earnings)))
    (tmp / "ai").mkdir(exist_ok=True)
    (tmp / "ai" / "answers.json").write_text(json.dumps(list(answers)))


HD = dict(symbol="HD", date="2026-11-12", when="before open", why=["order", "watchlist"], held=False, impliedMove=0.10,
          avgMove=0.08, lastMoves=[0.20, 0.10, 0.05, -0.05], price=100.0)


def test_a_followed_name_reporting_before_the_next_open_rings_once(tmp_path):
    setup(tmp_path, [HD,
                     dict(symbol="CSCO", date="2026-11-11", when="after close", why=["list"], impliedMove=0.05),
                     dict(symbol="DIS", date="2026-11-12", when="after close", why=["watchlist"]),
                     dict(symbol="CVX", date="2026-11-11", when="after close", why=["held"], held=True, reported=True)])
    rem = _Rem()
    d = ew.run(tmp_path, rem, NOW, log=lambda *_: None)
    assert [r["symbol"] for r in d["rows"]] == ["HD"]              # CSCO not followed, DIS reports tomorrow NIGHT
    m = rem.sent[0]
    assert "HD" in m["title"] and m["kind"] == "market" and m["push"] is True and m["route"] is False
    b = m["body"]
    assert "before the next open" in b and "±10%" in b and "+20%" in b
    assert "on your watchlist" in b and "in a recent order" in b
    ew.run(tmp_path, rem, NOW, log=lambda *_: None)
    assert len(rem.sent) == 1                                          # once a day


def test_names_asked_about_and_holdings_count_and_a_quiet_day_is_silent(tmp_path):
    setup(tmp_path, [dict(symbol="CAT", date="2026-11-11", when="after close", why=["list"], impliedMove=0.07),
                     dict(symbol="KO", date="2026-11-11", when="after close", why=["held"], held=True)],
          answers=[dict(symbol="CAT", at="2026-11-09T10:00:00-05:00", question="buy CAT?"),
                   dict(symbol="GENERAL", at="2026-11-10T10:00:00-05:00")])
    rows = ew.reporters(tmp_path, NOW.date())
    assert [r["symbol"] for r in rows] == ["KO", "CAT"]              # the holding first
    assert rows[1]["why"] == ["you asked about it"] and rows[0]["when"] == "tonight after the close"
    setup(tmp_path, [dict(symbol="CSCO", date="2026-11-11", when="after close", why=["list"])])
    rem = _Rem()
    d = ew.run(tmp_path, rem, NOW, log=lambda *_: None)
    assert not d["rows"] and not rem.sent
    assert (tmp_path / "earnwatch" / "sent-2026-11-11.json").exists()  # nothing to say today: don't re-check all afternoon


def test_a_dry_run_sends_nothing(tmp_path):
    setup(tmp_path, [HD])
    rem = _Rem()
    out = []
    ew.run(tmp_path, rem, NOW, log=out.append, dry=True)
    assert not rem.sent and "HD" in out[0] and not (tmp_path / "earnwatch").exists()
