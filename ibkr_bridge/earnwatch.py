"""One push a day before earnings: the reports due after today's close or before the next open, on names the owner follows.

A name is followed when it is held with real money, on the app's watch list, in a recent order, or was asked about in the
last ASKED_DAYS days. For each: when, the move options price in, the average and the last moves. It only informs and never
prepares an order.

.state/earnwatch/: doc.json, and sent-<date>.json so that it goes out once.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .store import ET

FOLLOWED = {"held": "you hold it", "watchlist": "on your watchlist", "order": "in a recent order"}   # events.universe
NOT_SYMBOLS = ("GENERAL", "ALERTS", "EARNINGS", "DESK")
ASKED_DAYS = 7
MAX_NAMES = 8


def _load(p, d):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return d


def asked(state, today: date) -> set[str]:
    """Symbols the owner asked Claude about lately."""
    cut = (today - timedelta(days=ASKED_DAYS)).isoformat()
    answers = _load(Path(state) / "ai" / "answers.json", [])
    rows = answers if isinstance(answers, list) else answers.get("answers") or []
    return {str(a.get("symbol") or "").upper() for a in rows if str(a.get("at") or "")[:10] >= cut} - {"", *NOT_SYMBOLS}


def reporters(state, today: date) -> list[dict]:
    """Followed names that report after today's close or before the next open, holdings first."""
    from .mcal import next_trading_day
    nxt = next_trading_day(today).isoformat()
    ev = _load(Path(state) / "events" / "doc.json", {})
    questions = asked(state, today)
    rows = []
    for e in ev.get("earnings") or []:
        if e.get("reported"):
            continue
        when = str(e.get("when") or "").lower()
        tonight = e.get("date") == today.isoformat() and "before" not in when
        morning = e.get("date") == nxt and "before" in when
        if not (tonight or morning):
            continue
        s = str(e.get("symbol") or "").upper()
        why = [text for tag, text in FOLLOWED.items() if tag in (e.get("why") or [])]
        if s in questions:
            why.append("you asked about it")
        if not why:
            continue
        rows.append(dict(symbol=s, when="tonight after the close" if tonight else "before the next open",
                         date=e.get("date"), held=bool(e.get("held")), why=why,
                         implied=e.get("impliedMove"), avg=e.get("avgMove"), last=(e.get("lastMoves") or [])[:6],
                         price=e.get("price")))
    rows.sort(key=lambda r: (not r["held"], -len(r["why"]), r["symbol"]))
    return rows[:MAX_NAMES]


def line(r: dict) -> str:
    def pct(x, signed=False):
        return f"{x * 100:+.0f}%" if signed else f"{x * 100:.0f}%"
    bits = [f"{r['symbol']} — {r['when']} ({'; '.join(r['why'][:3])})."]
    if r.get("implied"):
        average = f"; its reports averaged ±{pct(r['avg'])}" if r.get("avg") else ""
        bits.append(f"Options price in ±{pct(r['implied'])}{average}.")
    if r.get("last"):
        bits.append("Last reports: " + ", ".join(pct(m, True) for m in r["last"]) + ".")
    return " ".join(bits)


def message(rows: list[dict]) -> tuple[str, str]:
    return "Earnings before the next open: " + ", ".join(r["symbol"] for r in rows), "\n".join(line(r) for r in rows)


def run(state, remote=None, now: datetime | None = None, log=print, dry: bool = False) -> dict:
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(ET).date()
    sdir = Path(state) / "earnwatch"
    mark = sdir / f"sent-{today.isoformat()}.json"
    rows = reporters(state, today)
    doc = dict(asOf=now.astimezone(ET).isoformat(timespec="minutes"), rows=rows, sent=False)
    if not rows:
        log("earnwatch: no report on a followed name before the next open")
    else:
        title, body = message(rows)
        doc.update(title=title, body=body)
        if dry:
            log(title + "\n" + body)
        elif mark.exists():
            log("earnwatch: already sent today")
        elif remote is not None:
            first = rows[0]
            remote.alert(title, body, first["symbol"] if len(rows) == 1 else "EARNINGS", "high", "market",
                         book="real", push=True, route=False)
            doc["sent"] = True
            log(f"earnwatch: sent — {title}")
    if not dry:
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "doc.json").write_text(json.dumps(doc, indent=1, default=str))
        if doc["sent"] or not rows:
            mark.write_text(json.dumps(dict(at=doc["asOf"], symbols=[r["symbol"] for r in rows])))
    return doc
