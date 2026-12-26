"""Live headlines, every 15 minutes on weekdays from 07:00 to 20:00 New York.

Sources: Yahoo Finance per ticker (holdings, the watch list of the app, symbols with an open order, index funds) and the
market RSS feeds below. Plain keywords give each headline its tickers, an impact (high / normal) and a direction
(bullish / bearish / mixed). Then Claude reads the new ones that matter and keeps the material ones (newsmind.py).
Without Claude the keywords decide.

A headline is pushed once, at most MAX_PUSHES a day: material news on a stock held with real money, and an alarm for the
whole market (a trading halt, an emergency rate decision, a default).

-> bridge_docs 'headlines' {asOf, items: [{title, source, url, at, tickers, impact, direction, held}]}
"""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET_
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from .store import ET, now_utc
from .strategy.rules import WATCHLIST

RSS = {
    "CNBC": "https://www.cnbc.com/id/100003114/device/rss/rss.html",
    "MarketWatch": "https://feeds.content.dowjones.io/public/rss/mw_topstories",
    "WSJ Markets": "https://feeds.a.dj.com/rss/RSSMarketsMain.xml",
}
INDEX = ["SPY", "QQQ"]
MAX_PUSHES = 5
QUIET_UNTIL = time(7, 30)              # New York. Only an alarm rings before it
KEEP_HOURS = 48

HIGH = re.compile(r"\b(guidance|outlook|downgrad\w*|upgrad\w*|beats?|miss(es|ed)?|cuts?|raises?|plunge\w*|soar\w*|"
                  r"surge\w*|tumble\w*|crash\w*|probe|investigation|SEC|DOJ|FTC|lawsuit|recall|halt\w*|bankrupt\w*|"
                  r"layoffs?|acquir\w*|merger|buyout|takeover|tariffs?|sanctions?|export ban|FDA|approv\w*|reject\w*|"
                  r"warns?|warning|profit warning|resign\w*|CEO)\b", re.I)
ALARM = re.compile(r"\b(circuit breaker|market-wide halt|trading halted|emergency (rate cut|rate hike|meeting)|"
                   r"flash crash|invades|invasion of|declares? war|missile strikes? on|defaults? on (its )?debt|"
                   r"bank run|martial law)\b", re.I)
OPINION = re.compile(r"(^(if|is|should|could|why|how|what|here'?s|\d+ (stocks?|reasons?|things?))\b)|\?$", re.I)
BULL = re.compile(r"\b(beats?|raises?|upgrad\w*|surge\w*|soar\w*|record high|approv\w*|rall(y|ies)|jumps?|"
                  r"buyback|tops estimates)\b", re.I)
BEAR = re.compile(r"\b(miss(es|ed)?|cuts?|downgrad\w*|plunge\w*|tumble\w*|slump\w*|probe|lawsuit|recall|halt\w*|"
                  r"warns?|layoffs?|sinks?|falls?|drops?|crash\w*|bankrupt\w*|reject\w*)\b", re.I)


def _load(p: Path, d):
    try:
        return json.loads(p.read_text()) if p.exists() else d
    except Exception:  # noqa: BLE001
        return d


def classify(title: str) -> tuple[str, str | None, bool]:
    """-> (impact high|normal, direction bullish|bearish|mixed|None, alarm?)"""
    b, s = bool(BULL.search(title)), bool(BEAR.search(title))
    direction = "mixed" if b and s else "bullish" if b else "bearish" if s else None
    alarm = bool(ALARM.search(title)) and not OPINION.search(title.strip())   # no clickbait alarms
    return ("high" if alarm or HIGH.search(title) else "normal"), direction, alarm


def held_sets(state: Path) -> tuple[set, set]:
    """(real, paper) stock/option underlyings held."""
    out = []
    for f in ("ibkr_live_snapshot.json", "ibkr_snapshot.json"):
        snap = _load(state / f, {})
        pos = list((snap.get("account") or {}).get("positions", [])) + list(snap.get("all_positions") or [])
        out.append({str(p.get("symbol") or "").upper() for p in pos
                    if p.get("sec_type") in ("STK", "OPT") and float(p.get("qty") or 0) != 0 and p.get("symbol")})
    return out[0], out[1]


def _yahoo_items(sym: str) -> list[dict]:
    """Yahoo Finance per-ticker headline RSS (yfinance's .news comes back empty on the server)."""
    url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={sym}&region=US&lang=en-US"
    return [{**x, "tickers": [sym], "source": x.get("source") or "Yahoo Finance"}
            for x in _rss_items("Yahoo Finance", url)][:10]


def _rss_items(name: str, url: str) -> list[dict]:
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Vantage newsfeed)"})
    raw = urllib.request.urlopen(req, timeout=15).read()
    root = ET_.fromstring(raw)
    out = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        if not title:
            continue
        at = it.findtext("pubDate")
        try:
            from email.utils import parsedate_to_datetime
            at = parsedate_to_datetime(at).astimezone(timezone.utc).isoformat() if at else None
        except Exception:  # noqa: BLE001
            pass
        out.append(dict(title=title, url=(it.findtext("link") or "").strip(), source=name, at=at, tickers=[]))
    return out[:30]


def tag_tickers(title: str, known: set) -> list[str]:
    """Tickers named in a market headline: ALL-CAPS words that are symbols we track (1-5 letters)."""
    return sorted({w for w in re.findall(r"\b[A-Z]{2,5}\b", title) if w in known})


def merge(old: list[dict], new: list[dict], now: datetime, real: set, paper: set) -> list[dict]:
    cut = (now - timedelta(hours=KEEP_HOURS)).isoformat()
    seen, out = set(), []
    for x in new + old:
        k = (x.get("url") or x["title"]).split("?")[0]
        if k in seen:
            continue
        seen.add(k)
        if x.get("at") and str(x["at"]) < cut:
            continue
        imp, dirn, alarm = classify(x["title"])
        tk = x.get("tickers") or []
        out.append({**x, "key": k, "impact": imp, "direction": dirn, "alarm": alarm,
                    "held": sorted(set(tk) & real), "heldPaper": sorted(set(tk) & paper)})
    out.sort(key=lambda x: str(x.get("at") or ""), reverse=True)
    return out[:250]


def to_push(items: list[dict], sent: list[str]) -> list[dict]:
    return [x for x in items if x["key"] not in sent and not OPINION.search(x["title"].strip())
            and (x["alarm"] or (x["held"] and x["impact"] == "high"))]


def run(state_root: Path, remote=None, now: datetime | None = None, log=print, alert: bool = True,
        fetch_yahoo=None, fetch_rss=None, store=None) -> dict:
    now = now or now_utc()
    today = now.astimezone(ET).date().isoformat()
    ndir = Path(state_root) / "news"
    ndir.mkdir(parents=True, exist_ok=True)
    st = _load(ndir / "state.json", {})
    if st.get("day") != today:
        st = {"day": today, "sent": st.get("sent", [])[-400:], "pushes": 0}
    real, paper = held_sets(Path(state_root))
    from . import newsmind
    wl = list(WATCHLIST)
    w_orders, k_orders = newsmind.orders_on(store)
    waiting = sorted(w_orders | k_orders)
    syms = [s for s in dict.fromkeys(sorted(real) + INDEX + sorted(paper) + wl + [w for w in waiting if w])
            if s and s.isalpha()][:45]
    fy, fr = fetch_yahoo or _yahoo_items, fetch_rss or _rss_items
    new = []
    for s in syms:
        try:
            new += fy(s)
        except Exception as e:  # noqa: BLE001
            log(f"news {s}: {e}")
    known = set(syms) | real | paper
    for name, url in RSS.items():
        try:
            for x in fr(name, url):
                new.append({**x, "tickers": tag_tickers(x["title"], known)})
        except Exception as e:  # noqa: BLE001
            log(f"news rss {name}: {e}")
    items = merge(_load(ndir / "items.json", []), new, now, real, paper)
    (ndir / "items.json").write_text(json.dumps(items, default=str))
    pushes = []
    chosen = None
    try:                                     # Claude reads the new headlines and keeps the material ones
        from .config import load_config
        from . import ai
        cfg = load_config(None)
        if ai.can_run(cfg):
            mine = real | {w for w in waiting if w}
            relevant = mine | paper | set(wl) | newsmind.megacaps(Path(state_root))
            # not only the names of the account: bad results at a competitor or a very large company matter too
            cand = [x for x in items if x["key"] not in st["sent"] and x["key"] not in st.get("triaged", [])
                    and ((set(x.get("tickers") or []) & relevant) or x["alarm"] or x["impact"] == "high")
                    ][: cfg.ai.triage_per_run]
            if cand:
                verdicts = ai.triage(cfg, cand)
                st["triaged"] = (st.get("triaged", []) + [x["key"] for x in cand])[-800:]
                chosen = []
                for i, x in enumerate(cand):
                    v = verdicts.get(i) or {}
                    x["ai"] = {k: v.get(k) for k in ("material", "direction", "why", "scope", "urgency", "affects")}
                    if v.get("material") and ((set(x.get("tickers") or []) | set(v.get("affects") or [])) & mine
                                              or x["alarm"] or v.get("scope") == "market"):
                        chosen.append({**x, "direction": v.get("direction") or x.get("direction"), "why": v.get("why")})
                for x in items:
                    for c in cand:
                        if c["key"] == x["key"]:
                            x["ai"] = c.get("ai")
                try:                         # the memory, the order reviews and Claude's dispatcher
                    newsmind.process(Path(state_root), cand, real, store, now, log=log)
                except Exception as e:  # noqa: BLE001
                    log(f"newsmind failed: {e!r}")
            else:
                chosen = []
    except Exception as e:  # noqa: BLE001
        log(f"news triage skipped ({e}); keyword rules")
        chosen = None
    for x in (chosen if chosen is not None else to_push(items, st["sent"])):
        st["sent"].append(x["key"])
        if st["pushes"] >= MAX_PUSHES or not alert:
            continue
        st["pushes"] += 1
        tk = ", ".join(x["held"]) or "Market"
        title = (("⚠️ " if x["alarm"] else "") + f"{tk}: {x['title']}")[:140]
        body = (f"Claude: {x['why']} · " if x.get("why") else "") + f"{x['source']}" + (
            f" · {x['direction']}" if x.get("direction") else "") + (" · you hold it" if x["held"] else "")
        pushes.append((title, body, x["held"][0] if x["held"] else "NEWS"))
    (ndir / "items.json").write_text(json.dumps(items, default=str))
    # An alarm rings on its own. The other headlines go to the inbox, with one ring for all of them.
    early = now.astimezone(ET).time() < QUIET_UNTIL
    calm = [p_ for p_ in pushes if not p_[0].startswith("⚠️")]
    for t, b, tk in pushes:
        try:
            if remote:
                remote.alert(t, b, tk, "high" if t.startswith("⚠️") else "normal", "market",
                             push=t.startswith("⚠️") or (len(calm) == 1 and not early))
        except Exception as e:  # noqa: BLE001
            log(f"news push failed: {e}")
    if remote and len(calm) > 1 and not early:
        names = {}
        for _t, _b, tk in calm:
            names[tk] = names.get(tk, 0) + 1
        try:
            remote.alert("Headlines: " + ", ".join(f"{k} ({n})" if n > 1 else k for k, n in names.items()),
                         "\n".join(t for t, _b, _tk in calm)[:600], "NEWS", "normal", "market")
        except Exception as e:  # noqa: BLE001
            log(f"news summary push failed: {e}")
    (ndir / "state.json").write_text(json.dumps(st))
    doc = dict(asOf=now.isoformat(timespec="minutes"), watched=len(syms),
               items=[{k: x.get(k) for k in ("title", "source", "url", "at", "tickers", "impact", "direction",
                                              "alarm", "held", "heldPaper", "ai")} for x in items[:120]])
    if remote is not None:
        remote.publish("headlines", doc)
    log(f"news: {len(new)} fetched, {len(items)} kept, {len(pushes)} pushed")
    return doc
