"""The event calendar: what is scheduled, and how large a move the options market expects.

Earnings  for the names of the account, the watch lists and recent orders: the date and time of the next report, the EPS
          estimate, the move priced by options (the at-the-money call plus put on the first expiry after the report,
          divided by the price), the average move of the last reports, and the real move once it is out.
Macro     Fed decisions, inflation, jobs and growth data from the official calendars (MACRO: add the new dates every
          year), and the monthly options expiry.

Read by the score of an order, the positions page, the morning push, Claude's tool get_events and the app (document
'events').
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

from .sectors import is_fund
from .store import ET
from .strategy.rules import WATCHLIST

# The official calendars for 2027 (federalreserve.gov, bls.gov, bea.gov). A monthly report covers the month before.
FOMC = "01-27 03-17 04-28 06-09 07-28 09-15 11-17"
FOMC_PROJECTIONS = "03-17 06-09 09-15 11-17"
JOBS = "01-08 02-05 03-05 04-02 05-07 06-04 07-02 08-06 09-03 10-08 11-05 12-03"
CPI = "01-13 02-11 03-10 04-13 05-12 06-10 07-14 08-11 09-14 10-14 11-10 12-10"
PCE = "01-28 02-25 03-31 04-29 05-27 06-25 07-29 08-25 09-30 10-28 11-24 12-22"
MONTHS = "December January February March April May June July August September October November"


def _calendar() -> tuple:
    """(date, time in New York, kind, title, impact)"""
    rows = [(f"2027-{d}", "14:00", "fomc", "FOMC decision" + (" + projections" if d in FOMC_PROJECTIONS else ""), "high")
            for d in FOMC.split()]
    for days, kind, title, impact in ((JOBS, "jobs", "US jobs report", "high"), (CPI, "cpi", "US CPI", "high"),
                                      (PCE, "pce", "US PCE", "medium")):
        rows += [(f"2027-{d}", "08:30", kind, f"{title} ({m})", impact) for d, m in zip(days.split(), MONTHS.split())]
    return tuple(sorted(rows))


MACRO = _calendar()
PAST_DAYS, NEXT_DAYS = 2, 21        # the window of the page
SOON_DAYS = 7                       # reports this close get their expected move, and their date is checked every day
CALENDAR_DAYS = 7                   # other dates are read again after this many days
ORDER_DAYS = 5                      # an order this recent puts its symbol on the calendar
PAST_REPORTS = 8
LISTED = "list"                     # the tag of a name that is only on a watch list of the app


# ------------------------------------------------------------------ pure helpers
def implied_move(spot: float, calls: list[dict], puts: list[dict]) -> float | None:
    """ATM straddle mid ÷ spot (the move the options market prices to that expiry)."""
    def mid(r):
        b, a, l = r.get("bid") or 0, r.get("ask") or 0, r.get("last") or 0
        return (b + a) / 2 if b > 0 and a > 0 else l
    if not spot or not calls or not puts:
        return None
    k = min({c["strike"] for c in calls} & {p["strike"] for p in puts} or {0}, key=lambda x: abs(x - spot))
    if not k:
        return None
    c = next(r for r in calls if r["strike"] == k)
    p = next(r for r in puts if r["strike"] == k)
    s = mid(c) + mid(p)
    return round(s / spot, 4) if s > 0 else None


def reaction(closes: list[tuple[str, float]], day: str, after_close: bool) -> float | None:
    """Close-to-close move across a report. closes = [(YYYY-MM-DD, close)] oldest first."""
    ds = [d for d, _ in closes]
    if day not in ds:
        later = [i for i, d in enumerate(ds) if d > day]
        if not later:
            return None
        i = later[0]
        return closes[i][1] / closes[i - 1][1] - 1 if i > 0 else None
    i = ds.index(day)
    if after_close:
        return closes[i + 1][1] / closes[i][1] - 1 if i + 1 < len(closes) else None
    return closes[i][1] / closes[i - 1][1] - 1 if i > 0 else None


def avg_move(closes, past: list[tuple[str, bool]]) -> tuple[float | None, list[float]]:
    moves = [m for d, ac in past if (m := reaction(closes, d, ac)) is not None]
    return (round(sum(abs(m) for m in moves) / len(moves), 4) if moves else None), [round(m, 4) for m in moves]


def options_expiry(year: int, month: int) -> date:
    """The third Friday."""
    first = date(year, month, 1)
    return first + timedelta(days=(4 - first.weekday()) % 7 + 14)


def macro_events(today: date) -> list[dict]:
    first, last = today - timedelta(days=PAST_DAYS), today + timedelta(days=NEXT_DAYS)
    rows = [dict(date=d, time=t, kind=k, title=title, impact=impact) for d, t, k, title, impact in MACRO]
    for y, m in sorted({(d.year, d.month) for d in (first, last)}):
        rows.append(dict(date=options_expiry(y, m).isoformat(), time="", kind="opex", impact="medium",
                         title=f"{'Quarterly' if m % 3 == 0 else 'Monthly'} options expiry"))
    inside = [e for e in rows if first.isoformat() <= e["date"] <= last.isoformat()]
    return sorted(inside, key=lambda e: (e["date"], e["time"]))


def near(doc: dict, symbol: str | None, start: date, end: date) -> list[dict]:
    """High-impact macro events between two days (both included), and the report of the symbol."""
    s, e = start.isoformat(), end.isoformat()
    hits = [m for m in doc.get("macro", []) if s <= m["date"] <= e and m.get("impact") == "high"]
    if symbol:
        hits += [x for x in doc.get("earnings", []) if x["symbol"] == str(symbol).upper() and s <= x["date"] <= e
                 and not x.get("reported")]
    return hits


def load(state_dir) -> dict:
    p = Path(state_dir) / "events" / "doc.json"
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except Exception:  # noqa: BLE001
        return {}


# ------------------------------------------------------------------ network
def universe(state: Path, store=None, funds=()) -> dict[str, set]:
    """{symbol: why it is on the calendar}: held (real money), paper, watchlist, order, list. Funds don't report."""
    from . import universe as lists
    out: dict[str, set] = {}
    for f, tag in (("ibkr_live_snapshot.json", "held"), ("ibkr_snapshot.json", "paper")):
        try:
            snap = json.loads((state / f).read_text())
        except (OSError, ValueError):
            snap = {}
        for p in list((snap.get("account") or {}).get("positions", [])) + list(snap.get("all_positions") or []):
            if p.get("sec_type") in ("STK", "OPT") and float(p.get("qty") or 0) != 0:
                out.setdefault(str(p.get("symbol") or "").upper(), set()).add(tag)
    for s in WATCHLIST:
        out.setdefault(s, set()).add("watchlist")
    if store is not None:
        cut = (datetime.now(ET) - timedelta(days=ORDER_DAYS)).isoformat()
        for p in store.list(limit=800):
            if p["created_at"] >= cut and p["intent"].get("symbol"):
                out.setdefault(str(p["intent"]["symbol"]).upper(), set()).add("order")
    for s in lists.members():
        out.setdefault(s, set()).add(LISTED)
    return {s: tags for s, tags in out.items() if s.replace("-", "").isalpha() and not is_fund(s) and s not in funds}


def fetch_earnings(sym: str, today: date, horizon: int = 45) -> dict | None:
    """The next report within `horizon` days (or one of the last PAST_DAYS days) and the past ones."""
    import yfinance as yf
    t = yf.Ticker(sym)
    nxt = None
    try:
        cal = t.calendar or {}
        ds = cal.get("Earnings Date") or []
        nxt = ds[0] if ds else None
        eps = cal.get("Earnings Average")
    except Exception:  # noqa: BLE001
        eps = None
    past, timing = [], None
    try:
        ed = t.get_earnings_dates(limit=12)
        for ts, row in ed.iterrows():
            d = ts.date()
            ac = ts.hour >= 12
            if d < today - timedelta(days=PAST_DAYS) and row.get("Reported EPS") == row.get("Reported EPS"):
                past.append((d.isoformat(), ac))
            elif nxt and d == nxt:
                timing = ac
            elif nxt is None and today - timedelta(days=PAST_DAYS) <= d <= today + timedelta(days=horizon):
                nxt, timing = d, ac
    except Exception:  # noqa: BLE001
        pass
    if nxt is None or not (today - timedelta(days=PAST_DAYS) <= nxt <= today + timedelta(days=horizon)):
        return None
    if timing is None:                         # no time published: most companies report after the close
        timing = True
    return dict(symbol=sym, date=nxt.isoformat(), afterClose=timing, epsEst=eps, past=past[:PAST_REPORTS])


def fetch_moves(sym: str, info: dict, today: date) -> dict:
    """The past reactions from the price history, and the expected move from the option chain."""
    import yfinance as yf
    t = yf.Ticker(sym)
    out = {}
    try:
        h = t.history(period="3y", auto_adjust=False)["Close"].dropna()
        closes = [(i.date().isoformat(), float(v)) for i, v in h.items()]
        out["avgMove"], out["lastMoves"] = avg_move(closes, info["past"])
        out["price"] = round(closes[-1][1], 2) if closes else None
        d = info["date"]
        if d <= today.isoformat():             # already reported: the real move
            m = reaction(closes, d, info["afterClose"])
            if m is not None:
                out.update(reported=True, actualMove=round(m, 4))
    except Exception:  # noqa: BLE001
        pass
    if not out.get("reported"):
        try:
            report = date.fromisoformat(info["date"]) + timedelta(days=1 if info["afterClose"] else 0)
            exps = [e for e in (t.options or []) if date.fromisoformat(e) >= report]
            if exps and out.get("price"):
                ch = t.option_chain(exps[0])
                rows = lambda df: [dict(strike=float(r.strike), bid=float(r.bid or 0), ask=float(r.ask or 0),
                                        last=float(r.lastPrice or 0)) for r in df.itertuples()]
                out["impliedMove"] = implied_move(out["price"], rows(ch.calls), rows(ch.puts))
                out["impliedExpiry"] = exps[0]
        except Exception:  # noqa: BLE001
            pass
    return out


def run(cfg, remote=None, store=None, now: datetime | None = None, log=print, fetch=None, moves=None,
        max_moves: int = 50) -> dict:
    """Dates for every name, cached. Expected and past moves only for reports within SOON_DAYS, names of the account
    first, then in the order of universe.priority, at most max_moves."""
    from .universe import priority
    now = (now or datetime.now(ET)).astimezone(ET)
    today = now.date()
    folder = Path(cfg.state_path) / "events"
    folder.mkdir(parents=True, exist_ok=True)
    names = universe(Path(cfg.state_path), store, cfg.live.long_term_funds)
    cal, fetched = _dates(folder / "calendar.json", sorted(names), today, fetch or fetch_earnings, log)
    first, last = (today - timedelta(days=PAST_DAYS)).isoformat(), (today + timedelta(days=NEXT_DAYS)).isoformat()
    reports = {s: cal[s]["info"] for s in names if cal[s]["info"] and first <= cal[s]["info"]["date"] <= last}

    def rank(s):
        return (0 if names[s] - {LISTED} else 1 + priority(s)), reports[s]["date"], s
    soon = (today + timedelta(days=SOON_DAYS)).isoformat()
    want = sorted((s for s, i in reports.items() if i["date"] <= soon), key=rank)[:max_moves]
    mv = _moves(folder / f"moves-{today.isoformat()}.json", {s: reports[s] for s in want}, today, moves or fetch_moves, log)
    earnings = [dict(symbol=s, date=i["date"], when="after close" if i["afterClose"] else "before open",
                     epsEst=i.get("epsEst"), why=sorted(names[s] - {LISTED, "paper"}) or [LISTED],
                     held="held" in names[s], heldPaper="paper" in names[s], **mv.get(s, {})) for s, i in reports.items()]
    earnings.sort(key=lambda x: (x["date"], not x["held"], x["symbol"]))
    doc = dict(asOf=now.isoformat(timespec="minutes"), macro=macro_events(today), earnings=earnings, watched=len(names),
               note="Implied move: what options price until the first expiry after the report, for reports within "
                    f"{SOON_DAYS} days. Average: the mean size of the move over the last {PAST_REPORTS} reports.")
    (folder / "doc.json").write_text(json.dumps(doc, default=str))
    if remote is not None:
        remote.publish("events", doc)
    log(f"events: {len(names)} names ({fetched} dates read), {len(doc['macro'])} macro, {len(earnings)} reports in the "
        f"window, {len(want)} with moves")
    return doc


def _dates(path: Path, names: list[str], today: date, fetch, log) -> tuple[dict, int]:
    """{symbol: {at, info}} from the cache, with the old entries read again."""
    cal = json.loads(path.read_text()) if path.exists() else {}
    soon = (today + timedelta(days=SOON_DAYS)).isoformat()
    fetched = 0
    for s in names:
        c = cal.get(s)
        if c:
            age = (today - date.fromisoformat(c["at"])).days
            if age < 1 or age < CALENDAR_DAYS and not (c["info"] and c["info"]["date"] <= soon):
                continue
        try:
            info = fetch(s, today)
        except Exception as e:  # noqa: BLE001
            log(f"events: {s} skipped: {e}")
            info = None
        cal[s] = dict(at=today.isoformat(), info=info)
        fetched += 1
    path.write_text(json.dumps(cal, default=str))
    return cal, fetched


def _moves(path: Path, reports: dict, today: date, fetch, log) -> dict:
    """{symbol: moves}, read once a day; a report that is out is read again until its real move is known."""
    mv = json.loads(path.read_text()) if path.exists() else {}
    for s, info in reports.items():
        if s in mv and (info["date"] > today.isoformat() or mv[s].get("reported")):
            continue
        try:
            mv[s] = fetch(s, info, today)
        except Exception as e:  # noqa: BLE001
            log(f"events: no moves for {s}: {e}")
            mv[s] = {}
    path.write_text(json.dumps(mv, default=str))
    return mv


def morning_alert(doc: dict, today: date) -> tuple[str, str] | None:
    """Today's events and the reports before the next open, as one push (title, body)."""
    d, d1 = today.isoformat(), (today + timedelta(days=1)).isoformat()
    mac = [m for m in doc.get("macro", []) if m["date"] == d]
    ern = [e for e in doc.get("earnings", []) if (e["date"] == d) or (e["date"] == d1 and e["when"] == "before open")]
    ern = [e for e in ern if not e.get("reported")]
    if not mac and not ern:
        return None
    parts = [f"{m.get('time') or 'all day'} {m['title']}" for m in mac]

    def tag(e):
        im = f" ±{e['impliedMove'] * 100:.1f}%" if e.get("impliedMove") else ""
        av = f" (avg {e['avgMove'] * 100:.1f}%)" if e.get("avgMove") else ""
        return f"{e['symbol']}{'★' if e['held'] else ''}{im}{av}"
    ac = [tag(e) for e in ern if e["date"] == d and e["when"] == "after close"]
    bo = [tag(e) for e in ern if e["when"] == "before open" and e["date"] in (d, d1)]
    if bo:
        parts.append("Before the open: " + ", ".join(bo[:8]))
    if ac:
        parts.append("After the close: " + ", ".join(ac[:8]))
    title = "Today: " + (", ".join(m["title"] for m in mac[:2]) if mac else f"{len(ern)} earnings")
    return title, " · ".join(parts) + ("  ★ = you hold it" if any(e["held"] for e in ern) else "")
