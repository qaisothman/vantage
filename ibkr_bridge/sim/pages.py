"""The documents behind the app's pages, written by the server's own code from the made-up market.

On a server these jobs run on a schedule. Here the slow ones run once at the start, and the others again whenever an
order, a fill or a switch changed something. Claude's part of a page is a scripted answer (claude.py).
"""
from __future__ import annotations

import contextlib
import io
from importlib import import_module

from .claude import scripted
from .market import ET

SOURCE = "Simulated IBKR"


def owner_data(tables: dict) -> None:
    """What the owner would have typed in the app."""
    tables["money_settings"] = [dict(sleeve_targets=None, updated_at="2026-01-15T09:00:00+00:00")]


def _job(module: str, call):
    return module, lambda day, log: call(import_module(f"ibkr_bridge.{module}"), day, log)


def _chain(m, day, log, symbol="SPY", expiry=None):
    doc = m.read_yahoo(symbol.upper(), (expiry or "").replace("-", "") or None, day.clock.now().astimezone(ET).date())
    m.save(day.state, {**doc, "source": SOURCE}, day.app)


def _results(m, day, log):
    """The scorecards and the day-close brief."""
    from .. import brief
    close_on, last = m.yahoo_prices()
    now = day.clock.now()
    out = m.run(day.store, day.state, close_on, lambda *_: None, last, now.astimezone(ET).date(), live=True)
    brief.build(day.bridge, out["trades"], out["live_trades"], now)


def _claude(m, day, log):
    m.brief(day.cfg, day.app, "am", log=log, post=scripted)
    m.weekly(day.cfg, day.app, log=log, post=scripted)
    m.publish_status(day.cfg, day.app)


def _live_prices(m, day, log):
    import json
    quotes = json.loads((day.state / "stream" / "quotes.json").read_text())["quotes"]
    doc = m.build(day.state, quotes, day.clock.now())
    day.app.publish("quotes", {**doc, "source": SOURCE})


EVENING = (_job("scorecard", _results),)                 # after the close of the day before
ONCE = (
    _job("pulse", lambda m, d, log: m.run(d.app, d.state, log=log)),
    _job("events", lambda m, d, log: m.run(d.cfg, d.app, d.store, log=log)),
    _job("newsfeed", lambda m, d, log: m.run(d.state, d.app, log=log, alert=False, store=d.store)),
    _job("chainview", _chain),
    _job("analysis_run", lambda m, d, log: m.run(d.cfg, d.app, log=log)),
    _job("overnight", lambda m, d, log: m.run(d.bridge, d.app, d.clock.now(), alert=False, log=log)),
    _job("indicators", lambda m, d, log: m.run(d.cfg, d.app, log=log, alert=False)),
    _job("tradecheck", lambda m, d, log: m.publish(d.state, d.app)),
    _job("universe", lambda m, d, log: m.run(d.state, d.app, log=log)),
    _job("ai", _claude),
)
LAST = (_job("jobhealth", lambda m, d, log: m.run(d.cfg, d.app, d.store, log=log, quiet=True)),)   # it checks the others
OFTEN = (
    _job("remote", lambda m, d, log: m.publish_docs(d.bridge, d.app, now=d.clock.now())),      # records the fills
    _job("liveview", _live_prices),
    _job("report", lambda m, d, log: m.run(d.state, [], [], d.clock.now().date(), remote=d.app, log=log)),
    _job("partscore", lambda m, d, log: m.run(d.state, d.store, d.app)),
    _job("sleeves", lambda m, d, log: m.publish(d.state, d.store, d.app, log=log)),
    _job("widgetdoc", lambda m, d, log: m.publish(d.state, d.store, d.app)),
)


def answer(day, row: dict, lock) -> None:
    """The app asked for a page about one symbol."""
    with lock, contextlib.redirect_stdout(io.StringIO()):
        try:
            _chain(import_module("ibkr_bridge.chainview"), day, day.log, row["symbol"], row["note"])
            row.update(status="done", message="Ready.")
        except Exception as e:  # noqa: BLE001 - the app shows the reason
            row.update(status="error", message=f"{row['symbol']}: {e}")


def write(day, jobs, lock) -> None:
    """The lock is free between two jobs, so the app gets answers meanwhile."""
    for name, job in jobs:
        with lock, contextlib.redirect_stdout(io.StringIO()):          # the jobs print for a server's log
            try:
                job(day, day.log)
            except Exception as e:  # noqa: BLE001 - one page must not stop the others
                day.trouble.append(f"page {name}: {e!r}")
