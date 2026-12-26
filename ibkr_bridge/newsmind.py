"""What material news changes.

newsfeed.run has Claude read the new headlines. Each material one gets a scope (stock / sector / market), an urgency
(now / today / fyi), a direction and the tickers it moves, competitors included. Then process():

  memory   .state/news/material.json keeps it for KEEP_HOURS. The score of an order, the reviews and the chat read it
  review   .state/news/stale.json {SYMBOL: time}: an order that waits on that name gets a new review from Claude
  act      news on a holding or an open order, and urgent news for the whole market, goes to the dispatcher
           (agentic.py). Claude looks and decides with its tools. One look per story: STORY_HOURS, MARKET_STORY_HOURS
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .store import ET

KEEP_HOURS = 72
MAX_AGENTIC_PER_DAY = 50    # against a flood of headlines
STORY_HOURS = 8             # one look per ticker and direction in this window
MARKET_STORY_HOURS = 4      # the same for news on the whole market


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def _ts(s: str) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(s))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def orders_on(store) -> tuple[set, set]:
    """(symbols with a real order waiting for the owner's tap, symbols with a real order working at IBKR)."""
    waiting, working = set(), set()
    if store is None:
        return waiting, working
    for p in store.list(statuses=("proposed", "approved", "submitted"), limit=500):
        it = p["intent"]
        if it.get("account") != "live":
            continue
        (waiting if p["status"] == "proposed" else working).add(str(it.get("symbol", "")).upper())
    return waiting, working


def megacaps(state: Path) -> set:
    """The very large companies: their news and reports move the whole market."""
    from .universe import DOW_30
    return set(DOW_30)


def remember(state: Path, items: list[dict], now: datetime) -> list[dict]:
    """Add the material headlines to the memory. items carry ai{material, direction, scope, urgency, affects, why}."""
    p = Path(state) / "news" / "material.json"
    mem = _load(p, [])
    keys = {m["key"] for m in mem}
    for x in items:
        a = x.get("ai") or {}
        if not a.get("material") or x["key"] in keys:
            continue
        mem.append(dict(key=x["key"], at=x.get("at") or now.isoformat(timespec="minutes"), title=x["title"],
                        source=x.get("source"), tickers=sorted({*(x.get("tickers") or []), *(a.get("affects") or [])}),
                        direction=a.get("direction"), scope=a.get("scope") or ("stock" if x.get("tickers") else "market"),
                        urgency=a.get("urgency") or "today", why=a.get("why")))
    cut = now - timedelta(hours=KEEP_HOURS)
    mem = [m for m in mem if (_ts(m["at"]) or now) >= cut][-300:]
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(mem, indent=1))
    return mem


def recent(state: Path, symbol: str, hours: float = 36, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    cut = now - timedelta(hours=hours)
    s = str(symbol).upper()
    return [m for m in _load(Path(state) / "news" / "material.json", [])
            if s in (m.get("tickers") or []) and (_ts(m["at"]) or now) >= cut]


def mark_stale(state: Path, symbols: set, now: datetime):
    p = Path(state) / "news" / "stale.json"
    st = _load(p, {})
    for s in symbols:
        st[s] = now.astimezone(ET).isoformat(timespec="minutes")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(st))


def stale_since(state: Path, symbol: str) -> str | None:
    return _load(Path(state) / "news" / "stale.json", {}).get(str(symbol).upper())


def process(state: Path, triaged: list[dict], real: set, store, now: datetime, log=print) -> dict:
    """After triage: remember, re-check orders, send what matters to Claude's dispatcher."""
    mem = remember(state, triaged, now)
    waiting, working = orders_on(store)
    material = [x for x in triaged if (x.get("ai") or {}).get("material")]
    touched_orders = set()
    events = []
    for x in material:
        a = x["ai"]
        tks = {*(x.get("tickers") or []), *(a.get("affects") or [])}
        mine_h = tks & real
        mine_o = tks & (waiting | working)
        touched_orders |= tks & waiting
        urgent = a.get("urgency") in ("now", "today")
        market = (a.get("scope") or ("market" if not tks else "stock")) == "market"
        if mine_h or mine_o or (market and urgent):
            what = []
            if mine_h:
                what.append("you hold " + ", ".join(sorted(mine_h)))
            if mine_o & waiting:
                what.append("waiting order on " + ", ".join(sorted(mine_o & waiting)))
            if mine_o & working:
                what.append("working order at IBKR on " + ", ".join(sorted(mine_o & working)))
            if market and not what:
                what.append("market-wide")
            events.append(dict(kind="market", title=f"News: {x['title']}"[:160],
                               body=f"{a.get('direction') or 'mixed'} · {a.get('scope') or ''} · {a.get('urgency') or ''} · "
                                    f"{a.get('why') or ''} · {'; '.join(what)} · {x.get('source') or ''}",
                               ticker=(sorted(mine_h or mine_o or tks) or ["MARKET"])[0],
                               priority="high" if a.get("urgency") == "now" else "normal", book="real", key=x["key"],
                               story=(sorted(mine_h or mine_o) or (["MARKET"] if market or not tks else sorted(tks)))[0],
                               dir=a.get("direction") or "mixed"))
    if touched_orders:
        mark_stale(state, touched_orders, now)
    sent = 0
    if events:
        p = Path(state) / "news" / "agentic.json"
        led = _load(p, {})
        day = now.astimezone(ET).date().isoformat()
        stories = led.get("stories") or {}
        if led.get("day") != day:
            led = {"day": day, "n": 0, "keys": []}
        from . import agentic
        folded = 0
        for ev in events:
            if ev["key"] in led["keys"] or led["n"] >= MAX_AGENTIC_PER_DAY:
                continue
            # each publisher's headline on one story has its own key, so the story decides, not the key
            sk, dr = ev.get("story") or "MARKET", ev.get("dir") or "mixed"
            last = stories.get(sk)
            win = MARKET_STORY_HOURS if sk == "MARKET" else STORY_HOURS
            if last and last.get("dir") == dr and (_ts(last["at"]) or now) >= now - timedelta(hours=win):
                led["keys"].append(ev["key"])
                folded += 1
                continue
            agentic.enqueue(Path(state), {k: v for k, v in ev.items() if k not in ("key", "story", "dir")})
            stories[sk] = {"at": now.isoformat(timespec="seconds"), "dir": dr}
            led["keys"].append(ev["key"])
            led["n"] += 1
            sent += 1
        cut = now - timedelta(hours=max(STORY_HOURS, MARKET_STORY_HOURS))
        led["stories"] = {k: v for k, v in stories.items() if (_ts(v.get("at")) or now) >= cut}
        led["folded"] = int(led.get("folded") or 0) + folded
        p.write_text(json.dumps(led))
    if material:
        log(f"newsmind: {len(material)} material, {len(touched_orders)} orders to re-check, {sent} to Claude")
    return dict(material=len(material), recheck=sorted(touched_orders), toClaude=sent, memory=len(mem))
