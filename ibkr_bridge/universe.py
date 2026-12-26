"""The watch lists of the app, and the names whose earnings dates the calendar follows.

  strategy    the strategy's own watch list
  sectors     well-known stocks by sector
  index       Dow 30 · index funds
  funds       sector funds
  in focus    names of these lists, and names the account holds, that report within FOCUS_DAYS days

Lists -> .state/universe/lists.json and bridge_docs 'lists'.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

from . import strategy
from .sectors import STOCK_SECTORS, stock_sector
from .store import ET

FOCUS_DAYS = 7
DOW_30 = ("AAPL", "AMGN", "AMZN", "AXP", "BA", "CAT", "CRM", "CSCO", "CVX", "DIS", "GS", "HD", "HON", "IBM", "JNJ", "JPM",
          "KO", "MCD", "MMM", "MRK", "MSFT", "NKE", "NVDA", "PG", "SHW", "TRV", "UNH", "V", "VZ", "WMT")
INDEX_FUNDS = {"SPY": "S&P 500", "QQQ": "Nasdaq-100", "IWM": "Russell 2000", "DIA": "Dow 30", "VTI": "Total US market",
               "VXUS": "World without the US"}
SECTOR_FUNDS = {"XLK": "Technology", "XLF": "Financials", "XLE": "Energy", "XLV": "Health care", "XLI": "Industrials",
                "XLY": "Consumer discretionary", "XLP": "Consumer staples", "XLU": "Utilities", "XLB": "Materials",
                "XLRE": "Real estate", "XLC": "Communication services"}


def _load(p: Path, default):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return default


def build_lists() -> list[dict]:
    def stocks(key, title, group, symbols):
        return dict(key=key, title=title, group=group, symbols=[dict(symbol=s, sector=stock_sector(s)) for s in symbols])

    def funds(key, title, group, names):
        return dict(key=key, title=title, group=group, symbols=[dict(symbol=s, name=n) for s, n in names.items()])
    return [stocks("strategy", f"Strategy: {strategy.NAME}", "index", strategy.WATCHLIST),
            stocks("index:dow", "Dow 30", "index", DOW_30),
            funds("index:funds", "Index funds", "index", INDEX_FUNDS),
            *(stocks("sector:" + sector.lower().replace(" ", "_"), sector, "sector", sorted(symbols))
              for sector, symbols in sorted(STOCK_SECTORS.items())),
            funds("funds:sectors", "Sector funds", "funds", SECTOR_FUNDS)]


def in_focus(state: Path, today: date) -> list[dict]:
    """Names with a report in the next FOCUS_DAYS days, the first report first."""
    first, last = today.isoformat(), (today + timedelta(days=FOCUS_DAYS)).isoformat()
    rows = [e for e in _load(Path(state) / "events" / "doc.json", {}).get("earnings", []) if first <= e["date"] <= last]
    rows.sort(key=lambda e: (e["date"], e["symbol"]))
    return [dict(symbol=e["symbol"], why=[f"earnings {e['date'][5:]}"]) for e in rows]


def run(state: Path, remote=None, log=print) -> dict:
    today = datetime.now(ET).date()
    doc = dict(lists=build_lists(), inFocus=in_focus(state, today), focusOn=today.isoformat())
    p = Path(state) / "universe" / "lists.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc))
    if remote is not None:
        remote.publish("lists", doc)
    log(f"universe: {len(doc['lists'])} lists, {len(doc['inFocus'])} names in focus")
    return doc


def members() -> list[str]:
    """Every name of the lists, once."""
    return list(dict.fromkeys(x["symbol"] for lst in build_lists() for x in lst["symbols"]))


def priority(symbol: str) -> int:
    """Lower = looked at first: the strategy's names, the Dow, the rest."""
    return 0 if symbol in strategy.WATCHLIST else 1 if symbol in DOW_30 else 2
