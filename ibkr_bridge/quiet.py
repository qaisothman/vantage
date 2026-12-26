"""What rings the owner's phone.

Every push goes through remote.alert, and every alert asks here first. Nothing is lost: a push that doesn't
ring still lands in the inbox (a silent row) and in the day's one summary.

RING BY DEFAULT: guessing importance from the words alone could silence a stop that couldn't be sold, a failed
fire drill or a refused protective stop.
  strong   kinds orders / exits / guard / kill / system (and no kind) are about money or protection.
           They always ring, with no daily cap, except the wordings in NOISE. The identical message (same
           title AND body AND order) rings again after an hour, not before.
  soft     kinds market / review / brief are information: a review never rings; of the briefs only the morning
           one, the weekly and the day's summary; market ones ring at high priority, at most SOFT_DAY a day, the
           same wording once in 4 hours.
  noise    stop raises, tempo, check-ins, placed orders, a stop check with nothing to say.
An error in here always rings (fail open). remote.alert(must=True): the caller already decided it matters —
only the identical message within the hour stays quiet. A ring is remembered only after it was really sent
(rang()). tests/test_quiet_titles.py lists every title the code can send with its class: a new alert fails it
until someone decides.

QUIET ORDERS: an order the standing rules are about to place by themselves does not ring "1 order to approve"
just before "Autopilot placed". remote.push marks such a row `quiet` (bridge_sync doesn't ring for it).
late_taps (watcher AND protect) rings if it still waits LATE_S later, or if a close / stop / cover ended
refused, in error or expired. An order with under TAP_LEAD_S left to live is never quiet.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import re
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
SOFT_DAY = 8
REPEAT_S = 60 * 60
SOFT_REPEAT_S = 4 * 3600
LATE_S = 180
TAP_LEAD_S = 15 * 60
DIGEST_AT = time(16, 35)
KEEP_DAYS = 14
SOFT_KINDS = ("market", "review", "brief")
PROTECTIVE = ("stock_stop", "stock_sell", "option_close", "put_spread_close", "debit_spread_close", "stock_cover",
              "option_roll")
# how a message STARTS when an order was pulled on purpose ("failed re-check …" never is, whatever words it contains)
BENIGN = ("withdrawn", "replaced", "rejected in the app", "rejected by owner", "superseded", "cleared on the owner",
          "one exit per holding", "claude's desk")
FLOOR_S = 5 * 60             # the same alert again, only numbers in its text changed (a retry loop quoting a request id)

_SENT: set = set()            # what this process already sent (the files are the memory; this only stops a storm)
_I = re.IGNORECASE
# information wearing a strong kind: these wordings never ring (anchored; the exact titles of one caller each)
NOISE = re.compile(
    r"^(?:stops? raised:|couldn't raise stop:|autopilot placed:|stop check: \d+ to review$|system check: all clear|"
    r"claude is back|claude acted on check-in|claude · \w+ protocol: holding$|claude's desk: took 0|still waiting for you:|"
    r"(?:open|mid|late|close) round: no change|"
    # decisions with nothing for the owner: the inbox and the day's summary have them
    r".*(?:-> ?(?:buy refused|skipped|no trade|no buy-back|no change)\b))", _I)
SOFT_NOISE = re.compile(r"^(?:session tempo:|check-in|tripwire noted|pre-market|midday|close[: \[]|headlines:)", _I)


def _dir(state) -> Path:
    p = Path(state) / "quiet"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return d


@contextmanager
def _locked(state, name: str = "lock"):
    with open(_dir(state) / name, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _day(now: datetime) -> str:
    return now.astimezone(ET).date().isoformat()


def _save(p: Path, d):
    tmp = p.with_suffix(f".{hashlib.sha1(str(d)[:200].encode()).hexdigest()[:6]}.tmp")
    tmp.write_text(json.dumps(d))
    tmp.replace(p)


def plain(title: str) -> str:
    """The wording without numbers (soft repeats and the summary only)."""
    return re.sub(r"\s+", " ", re.sub(r"[-+−$€%]*\d[\d.,:]*[KMB%]?", "#", str(title))).strip().lower()[:100]


def classify(title: str, kind: str | None = None, priority: str = "normal", now: datetime | None = None) -> str:
    """strong | soft | brief | noise"""
    t = str(title).strip()
    if kind not in SOFT_KINDS:
        return "noise" if NOISE.match(t) else "strong"
    if kind == "brief" or re.match(r"weekly:", t, _I):
        et = (now or datetime.now(timezone.utc)).astimezone(ET)
        if re.match(r"weekly:", t, _I):
            return "brief"
        if re.match(r"overnight:|day close", t, _I):
            return "noise"
        return "brief" if time(6, 0) <= et.time() < time(9, 0) else "noise"
    if kind == "review" or SOFT_NOISE.match(t) or NOISE.match(t):
        return "noise"
    return "soft" if priority == "high" else "noise"


def _hash(*parts) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:12]


def check(state, title: str, body: str = "", ticker: str = "MARKET", priority: str = "normal", kind: str | None = None,
          action: dict | None = None, must: bool = False, now: datetime | None = None) -> tuple[bool, dict | None]:
    """Does this alert ring? -> (ring, row to hand to rang() / hold() once it was sent). Never raises: an error rings."""
    try:
        now = now or datetime.now(timezone.utc)
        c = "strong" if must else classify(title, kind, priority, now)
        if not must and kind == "guard" and "(paper)" in str(body or "").split("\n")[0]:
            c = "noise"                                # a move in the paper account
        tk = str(ticker or "").upper()
        key = f"{tk}|{plain(title)}" if c == "soft" else _hash(tk, title, body, (action or {}).get("id"))
        row = dict(ts=round(now.timestamp(), 1), at=now.astimezone(ET).strftime("%H:%M"), key=key, c=c,
                   aid=str((action or {}).get("id") or "") or None,
                   title=str(title)[:140], ticker=tk, kind=kind, body=str(body or "").split("\n")[0][:160],
                   tkey=_hash(tk, title, (action or {}).get("id"), re.sub(r"\d+", "#", str(body or ""))))
        if c == "noise":
            return False, dict(row, why="noise")
        rows = _load(_dir(state) / f"{_day(now)}.json", {}).get("rang") or []
        last = max((float(x["ts"]) for x in rows if x.get("key") == key), default=None)
        wait = SOFT_REPEAT_S if c == "soft" else REPEAT_S
        if last is not None and 0 <= now.timestamp() - last < wait:
            return False, dict(row, why="the same message rang already")
        if c == "strong" and tk and any(x.get("tkey") == row["tkey"] and 0 <= now.timestamp() - float(x["ts"]) < FLOOR_S
                                        for x in rows):
            return False, dict(row, why="the same alert a moment ago")    # a retry whose text carries a changing number
        if c == "soft" and sum(1 for x in rows if x.get("c") == "soft") >= SOFT_DAY:
            return False, dict(row, why=f"{SOFT_DAY} market messages rang today")
        return True, row
    except Exception:  # noqa: BLE001 — a problem in here must never swallow a push
        return True, None


def sent(state, row: dict | None, ring: bool, now: datetime | None = None):
    """Remember an alert AFTER the database took it (a failed send is retried and must not look like a repeat)."""
    if not row:
        return
    try:
        with _locked(state):
            p = _dir(state) / f"{_day(now or datetime.now(timezone.utc))}.json"
            d = _load(p, {})
            if ring:
                d["rang"] = (d.get("rang") or [])[-1500:] + [{k: row.get(k) for k in ("ts", "at", "key", "tkey", "c",
                                                                                      "title",
                                                                                     "ticker", "kind", "aid")}]
            else:
                d["held"] = (d.get("held") or [])[-800:] + [row]
            _save(p, d)
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------------ the day's one summary
_MOVE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:->|→)\s*(\d+(?:\.\d+)?)")
_GROUPS = (("Session pace", re.compile(r"^session tempo|^check-in|check-in \(tempo", _I)),
           ("Orders placed", re.compile(r"^autopilot placed", _I)),
           ("Stop raises that didn't go through", re.compile(r"^couldn't raise stop", _I)),
           ("Claude's reviews", re.compile(r"^claude: |^claude's desk", _I)))


def _since(state) -> float:
    try:
        return float((_dir(state) / "digest-last").read_text())
    except (OSError, ValueError):
        return 0.0


def summary(state, now: datetime | None = None) -> dict:
    """{headline, lines} of everything that did NOT ring since the last summary (weekend and evening included)."""
    now = now or datetime.now(timezone.utc)
    since = _since(state)
    held, rang = [], []
    for p in sorted(_dir(state).glob("20*.json"))[-5:]:
        d = _load(p, {})
        held += [h for h in d.get("held") or [] if float(h.get("ts") or 0) > since]
        rang += [h for h in d.get("rang") or [] if float(h.get("ts") or 0) > since]
    stops: dict[str, list] = {}
    rest = []
    for h in held:
        if re.match(r"stops? raised", h["title"], _I):
            m = _MOVE.search(h.get("body") or "")
            if m:
                a, b = float(m.group(1)), float(m.group(2))
                cur = stops.setdefault(h["ticker"], [a, b])
                cur[0], cur[1] = min(cur[0], a), max(cur[1], b)
                continue
        rest.append(h)
    lines = []
    if stops:
        lines.append("Stops raised: " + ", ".join(f"{s} {a:g} → {b:g}" for s, (a, b) in sorted(stops.items())))
    left, counts = [], {}
    for h in rest:
        g = next((name for name, rx in _GROUPS if rx.search(h["title"])), None)
        if g:
            counts.setdefault(g, []).append(h)
        else:
            left.append(h)
    for g, hs in counts.items():
        names = list(dict.fromkeys(h["ticker"] for h in hs if h["ticker"] not in ("MARKET", "STATUS")))[:6]
        lines.append(f"{g}: {len(hs)}" + (f" ({', '.join(names)})" if names else ""))
    seen = set()
    for h in left:
        k = plain(h["title"])
        if k in seen:
            continue
        seen.add(k)
        if len(seen) <= 12:
            lines.append(f"{h['at']} {h['title']}")
    if len(seen) > 12:
        lines.append(f"+ {len(seen) - 12} more in the inbox")
    return dict(headline=f"Today in short: {len(rang)} rang, {len(held)} stayed quiet", lines=lines, rang=len(rang),
                held=len(held))


def week_line(bridge, now: datetime | None = None) -> str | None:
    """How much the system traded this week: new positions against the weekly cap, real fills, fees. Never raises."""
    now = now or datetime.now(timezone.utc)
    state = Path(bridge.cfg.state_path)
    try:
        from .sysctl import live_cfg
        cap, n = int(live_cfg(state, bridge.cfg.live).max_new_week), bridge._live_new_week(now)
        d = now.astimezone(ET).date()
        start = (d - timedelta(days=d.weekday())).isoformat()
        fills = _load(state / "journal" / "fills.json", {}) or {}
        rows = [f for f in (fills.values() if isinstance(fills, dict) else fills)
                if f.get("book") == "real"
                and datetime.fromisoformat(str(f["t"])).astimezone(ET).date().isoformat() >= start]
        fees = sum(abs(float(f.get("comm") or 0)) for f in rows)
        return f"This week: {n} of {cap} new system positions; {len(rows)} real fills, ${fees:,.2f} in fees"
    except Exception:  # noqa: BLE001
        return None


def close_at(now: datetime) -> datetime | None:
    """Today's closing time (New York), None when the market is closed all day."""
    from .mcal import close_time, is_trading_day
    et = now.astimezone(ET)
    c = close_time(et) if is_trading_day(et) else None
    return et.replace(hour=c.hour, minute=c.minute, second=0, microsecond=0) if c else None


def maybe_digest(bridge, remote, now: datetime | None = None, log=print) -> bool:
    """Once a trading day at DIGEST_AT (after the day-close brief, half days too; catches up until 20:00)."""
    now = now or datetime.now(timezone.utc)
    et = now.astimezone(ET)
    if remote is None or close_at(now) is None or not DIGEST_AT <= et.time() < time(20, 0):
        return False
    state = Path(bridge.cfg.state_path)
    mark = _dir(state) / f"digest-{_day(now)}"
    if mark.exists() or ("digest", str(mark)) in _SENT:
        return False
    s = summary(state, now)
    lines = list(s["lines"])
    brief = _load(state / "brief.json", {})
    if brief.get("date") == _day(now):
        lines = [str(brief.get("headline") or "")] + [str(x) for x in (brief.get("lines") or [])[:3]] + lines
    lines = [x for x in [week_line(bridge, now)] if x] + lines
    if lines:
        remote.alert(s["headline"], "\n".join(x for x in lines if x)[:3500], "TODAY", "normal", "brief", book="real",
                     push=True, route=False, must=True)
    _SENT.add(("digest", str(mark)))                  # a disk that can't be written must not send it every minute
    mark.write_text(now.isoformat())                  # only after it was really sent
    (_dir(state) / "digest-last").write_text(str(now.timestamp()))
    for old in sorted(_dir(state).glob("20*.json"))[:-KEEP_DAYS]:
        old.unlink(missing_ok=True)
    for old in sorted(_dir(state).glob("digest-20*"))[:-KEEP_DAYS]:
        old.unlink(missing_ok=True)
    log(f"quiet: day summary sent ({s['rang']} rang, {s['held']} quiet)")
    return bool(lines)


# ------------------------------------------------------------------ orders the standing rules place by themselves
def auto_placed(cfg, store, p: dict, now: datetime) -> bool:
    """Is this waiting REAL order about to go out on its own (a standing rule covers it, nothing stops it)?"""
    try:
        it = p["intent"]
        m = it.get("meta") or {}
        if p.get("status") != "proposed" or it.get("account") != "live" or m.get("needs_tap") or m.get("tap_only") \
                or m.get("over_limit"):
            return False
        if (datetime.fromisoformat(p["expires_at"]) - now).total_seconds() < TAP_LEAD_S:
            return False                               # too little time left to wait and see
        if store.events_for(p["id"], "claude_no"):
            return False                               # refused once: it needs the owner
        from .standing import check as rule_check, is_buyback
        if is_buyback(it):
            return False
        rule, why_not = rule_check(cfg, store, p, now)
        return bool(rule) and not why_not
    except Exception:  # noqa: BLE001 — unsure = it rings
        return False


TOLD_S = 10 * 60          # a module's own ring FOR THIS ORDER (its id) covers the sync's "n to approve"
_NEVER_TOLD = ("hedge", "reentry", "crash_buyback")


def told(state, rows: list[dict], now: datetime | None = None) -> dict[str, float]:
    """Waiting real orders the owner already heard about -> {id: ts}: a module rang kind 'orders' naming THIS order's
    id in the last TOLD_S ("ABC hit 100 — order ready"). Closes, stops, covers, hedges and buy-backs always get
    their own ring."""
    ts = (now or datetime.now(timezone.utc)).timestamp()
    rang = []
    for p in sorted(_dir(state).glob("20*.json"))[-2:]:
        rang += _load(p, {}).get("rang") or []
    named = {str(x.get("aid")) for x in rang if x.get("kind") == "orders" and x.get("aid")
             and 0 <= ts - float(x.get("ts") or 0) < TOLD_S}
    seen = _load(_dir(state) / "orders.json", {})
    out: dict[str, float] = {}
    for r in rows:
        it = r.get("intent") or {}
        m = it.get("meta") or {}
        if r["id"] in named and r["id"] not in seen and r.get("status") == "proposed" and it.get("account") == "live" \
                and it.get("type") not in PROTECTIVE and not any(m.get(k) for k in _NEVER_TOLD):
            out[r["id"]] = ts
    return out


def mark_orders(state, rows: list[dict], quiet_ids: set[str], now: datetime | None = None,
                told_ids: dict | set | None = None):
    """Remember which orders went to the app without a ring (late_taps watches them) and which rang (never twice).
    told_ids: quiet, but the owner already heard (counted as rang; {id: ts of the ring that told them})."""
    ts = (now or datetime.now(timezone.utc)).timestamp()
    told_ids = told_ids if isinstance(told_ids, dict) else {k: ts for k in (told_ids or set())}
    with _locked(state):
        p = _dir(state) / "orders.json"
        d = _load(p, {})
        before = json.dumps(d, sort_keys=True)
        d = {k: v for k, v in d.items() if ts - float(v.get("ts") or 0) < 3 * 86400}
        for r in rows:
            if r.get("status") == "proposed" and (r.get("intent") or {}).get("account") == "live":
                d.setdefault(r["id"], dict(ts=told_ids.get(r["id"], ts),
                                           rang=r["id"] not in quiet_ids or r["id"] in told_ids, done=False))
        if json.dumps(d, sort_keys=True) != before:
            _save(p, d)


def rang_before(state) -> set[str]:
    return {k for k, v in _load(_dir(state) / "orders.json", {}).items() if v.get("rang")}


def _late(bridge, pid: str, v: dict, now: datetime, state) -> tuple[str, str, dict | None] | str:
    """What to ring for one remembered order: (title, why, action), or 'wait' / 'done'."""
    row = bridge.store.get(pid)
    if row is None:
        return "done"
    it, st, msg = row.get("intent") or {}, row.get("status"), str(row.get("message") or "")
    sym = str(it.get("symbol") or "").upper()
    meta = it.get("meta") or {}
    age = now.timestamp() - float(v.get("ts") or 0)
    prot = bool(it.get("type") in PROTECTIVE or meta.get("hedge"))
    if v.get("rang"):                                   # the owner was told it waits: after that only a refusal is news
        bad = st == "error" or st == "rejected" and prot and msg.lower().startswith("failed re-check")
        return (f"Order did not go out: {sym}", msg[:300] or "IBKR refused it", None) if bad else \
            "wait" if st in ("proposed", "approved") else "done"
    if st in ("submitted", "filled", "cancelled"):
        return "done"
    if st == "approved":
        return "wait" if age < 600 else (f"Check {sym} in IBKR", "It was approved but never confirmed as sent.", None)
    if st == "proposed" and datetime.fromisoformat(row["expires_at"]) > now:
        if age < LATE_S:
            return "wait"
        return (f"Needs your tap: {sym}", "It hasn't gone out by itself. Press and hold to approve or skip.",
                dict(category="ORDER", id=pid, symbol=sym))
    low = msg.lower()
    benign = st == "rejected" and not low.startswith("failed re-check") and low.startswith(BENIGN)
    if st == "error" or prot and not benign:
        why = msg[:300] or ("it expired before it was sent" if st in ("expired", "proposed") else st)
        return (f"Order did not go out: {sym}",
                why + (" — it was protecting a holding: check its stop in Vantage." if prot else ""), None)
    return "done"


def late_taps(bridge, remote, now: datetime | None = None, log=print) -> list[str]:
    """Orders that were expected to go out by themselves: still waiting after LATE_S -> "Needs your tap"; a close /
    stop / cover / hedge that ended refused, in error or expired, or any order IBKR refused -> "Order did not go
    out". Remembered only once it was sent. Watcher and protect both call this; one at a time; one order never
    stops another."""
    now = now or datetime.now(timezone.utc)
    state = Path(bridge.cfg.state_path)
    if remote is None or all(v.get("done") for v in _load(_dir(state) / "orders.json", {}).values()):
        return []
    out = []
    with open(_dir(state) / "late.lock", "w") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return []
        for pid, v in _load(_dir(state) / "orders.json", {}).items():
            if v.get("done"):
                continue
            try:
                what = _late(bridge, pid, v, now, state)
                if what == "wait":
                    continue
                if isinstance(what, tuple):
                    title, why, act = what
                    once = (str(state), pid, title)
                    if once not in _SENT:
                        it = (bridge.store.get(pid) or {}).get("intent") or {}
                        try:
                            from .broker import describe
                            line = " · ".join(str(x).strip() for x in describe(it)
                                              if not str(x).startswith("LIVE ACCOUNT"))[:500]
                        except Exception:  # noqa: BLE001
                            line = f"{it.get('type')} {it.get('qty')} {it.get('symbol')}"
                        remote.alert(title, f"{line}\n{why}", str(it.get("symbol") or "").upper(), "high", "orders",
                                     book="real", push=True, route=False, must=True, action=act or dict(id=pid))
                        _SENT.add(once)
                        out.append(pid)
                    tap = bool(act)
                else:
                    tap = False
                with _locked(state):
                    p = _dir(state) / "orders.json"
                    cur = _load(p, {})
                    if pid in cur:
                        cur[pid].update(rang=True, done=not tap)        # a tap still waits: watch for a refusal
                        _save(p, cur)
            except Exception as e:  # noqa: BLE001 — not sent / not read: the next loop tries again, the others go on
                log(f"quiet: ring for {pid} failed ({e!r}) — again next loop")
    return out
