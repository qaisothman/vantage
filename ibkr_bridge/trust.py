"""How far Claude's "buy" can be trusted.

Claude is graded on its own record. Every decision that approved a real stock buy (the review's ok, the desk's take, the
last check's yes, the dispatcher's buy; decisions.py, each with its order) is compared 10 sessions later with SPY. One
stock on one day is one call, however many roles agreed.

  weak       MIN_JUDGE calls or more, and few beat SPY or the average is clearly behind it
  good       MIN_GOOD calls or more, most beat SPY and the average is ahead
  unproven   everything else

While the record is weak, Claude's "ok" does not send a buy (standing.sure_gate): the order waits for the owner with the
record as the reason. Claude's skip, fix and wait still act. The hold ends when the record improves.

update() runs every evening (grading.nightly) -> .state/learned/trust.json. block() is in every deciding prompt (ruleset.py).
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .config import LONG_TERM_FUNDS
from .store import ET

WINDOW_DAYS = 90
HORIZON = 10
MIN_JUDGE = 20
MIN_GOOD = 30
PRIOR = 10                  # shrink the hit rate toward 50% as if PRIOR calls were coin flips
WEAK_HIT, GOOD_HIT = 0.40, 0.60
WEAK_EDGE = -0.01
RECOVER_HIT, RECOVER_EDGE = 0.50, 0.0     # once weak, the record must reach these: the status must not flip every day
SMALL_GAP = 0.02            # approved and refused names closer than this: the choice made no difference
STALE_DAYS = 3
# Reviews come from ai/reviews.json only: it has `adjust`, which tells a real "fix" from a "wait". The decide:* rows are
# the shadow runner's: nothing acted on them.
LOG_ROLES = ("desk", "autojudge", "dispatcher", "round")
BUY_ROLES = ("review",) + LOG_ROLES
LONG = {"ok", "take", "buy", "fix"}         # fix = approved with a change (a lower limit, smaller size)
AVOID = {"skip", "wait", "no", "drop"}


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def _closes(df) -> dict[str, float]:
    if df is None:
        return {}
    if isinstance(df, dict):
        return {str(k): float(v) for k, v in df.items() if v}
    try:
        return {str(k): float(v) for k, v in df["Close"].items() if v == v and v}
    except Exception:  # noqa: BLE001
        return {}


def review_rows(reviews: dict) -> list[dict]:
    """ai/reviews.json {proposal id: {verdict, at, symbol, adjust}} as decision-shaped rows (role review). The
    reviews go back further than the decision log. A "fix" that withdraws the order until a date is a no, not a buy."""
    out = []
    for pid, r in (reviews or {}).items():
        if not (isinstance(r, dict) and r.get("verdict") and r.get("at")) or r.get("reused"):
            continue
        v = str(r["verdict"]).lower()
        adj = r.get("adjust") if isinstance(r.get("adjust"), dict) else {}
        if v == "fix" and (adj.get("wait_until") or adj.get("drop_first_step")):
            v = "wait"
        out.append(dict(role="review", symbol=str(r.get("symbol") or "").upper() or None, verdict=v,
                        at=r["at"], refs=[pid], conf=r.get("confidence")))
    return out


def _when(at) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_pick(intent: dict | None) -> bool:
    """A real stock buy that was Claude's to judge: not a long-term fund, and not the owner's own order (asked for in the
    chat, or prepared with the "Check a trade" page)."""
    if not intent or intent.get("type") != "stock_buy" or intent.get("account") != "live" or intent.get("purpose") == "core":
        return False
    if str(intent.get("symbol") or "").upper() in LONG_TERM_FUNDS:
        return False
    from .owner import owner_ask
    m = intent.get("meta") or {}
    return not (owner_ask(m) or m.get("check") and not m.get("auto"))


def buy_calls(decisions: list[dict], intent_of, since: str) -> list[dict]:
    """Decisions on real stock BUYS -> [{symbol, day, side long|avoid, role, conf}], one per stock+day+side."""
    seen, pids, out = set(), set(), []
    rows = [(r, _when(r.get("at"))) for r in decisions if isinstance(r, dict)]
    for r, when in sorted((x for x in rows if x[1]), key=lambda x: x[1]):
        role = r.get("role")
        if role not in BUY_ROLES or (role == "review" and r.get("refs") is None):
            continue
        v = str(r.get("verdict") or "").lower()
        side = "long" if v in LONG else "avoid" if v in AVOID else None
        if not side:
            continue
        refs = [x for x in (r.get("refs") or []) if isinstance(x, str)]
        if role == "round" and v == "skip" and not refs and r.get("symbol"):
            sym, day = str(r["symbol"]).upper(), when.astimezone(ET).date().isoformat()
            if day >= since and (sym, day, side) not in seen and sym not in LONG_TERM_FUNDS:
                seen.add((sym, day, side))             # a name a round looked at and refused (rounds.py `passes`)
                out.append(dict(symbol=sym, day=day, side=side, role=role, conf=r.get("conf"), price=r.get("price")))
            continue
        its = [i for i in (intent_of(x) for x in refs) if is_pick(i)]
        if role == "autojudge":         # the last check of a plan or a ladder the owner approved: not Claude's pick
            its = [i for i in its if not any((i.get("meta") or {}).get(k) for k in ("ladder", "plan"))]
        if not its:
            continue
        sym = str(r.get("symbol") or its[0].get("symbol") or "").upper()
        day = when.astimezone(ET).date().isoformat()
        if not sym or day < since:
            continue
        key = (sym, day, side)
        if key in seen or any(x in pids for x in refs):       # an order that is reviewed every day is one call
            continue
        seen.add(key)
        pids.update(refs)
        out.append(dict(symbol=sym, day=day, side=side, role=role, conf=r.get("conf"), price=r.get("price")))
    return out


def _on_or_before(series: dict, day: str) -> float | None:
    ks = [k for k in series if k <= day]
    return series[max(ks)] if ks else None


def grade(calls: list[dict], bars: dict) -> list[dict]:
    spy = _closes(bars.get("SPY"))
    out = []
    for c in calls:
        s = _closes(bars.get(c["symbol"]))
        after = sorted(k for k in s if k > c["day"])
        sa = sorted(k for k in spy if k > c["day"])
        p0, s0 = _on_or_before(s, c["day"]), _on_or_before(spy, c["day"])   # weekend calls use Friday's close
        if len(after) < HORIZON or len(sa) < HORIZON or not p0 or not s0:
            continue
        ex = (s[after[HORIZON - 1]] / p0 - 1) - (spy[sa[HORIZON - 1]] / s0 - 1)
        right = ex > 0 if c["side"] == "long" else ex < 0
        out.append({**c, "excess": round(ex, 4), "right": bool(right)})
    return out


def _stats(rows: list[dict]) -> dict:
    n = len(rows)
    if not n:
        return dict(n=0)
    right = sum(r["right"] for r in rows)
    sign = [r["excess"] if r["side"] == "long" else -r["excess"] for r in rows]
    return dict(n=n, right=right, hit=round(right / n, 3), shrunk=round((right + 0.5 * PRIOR) / (n + PRIOR), 3),
                edge=round(sum(sign) / n, 4))


def status_of(longs: dict, prev: str | None = None) -> str:
    if longs.get("n", 0) < MIN_JUDGE:
        return "unproven"
    if longs["shrunk"] < WEAK_HIT or longs["edge"] < WEAK_EDGE:
        return "weak"
    if prev == "weak" and (longs["shrunk"] < RECOVER_HIT or longs["edge"] < RECOVER_EDGE):
        return "weak"
    if longs["n"] >= MIN_GOOD and longs["shrunk"] >= GOOD_HIT and longs["edge"] > 0:
        return "good"
    return "unproven"


def summarize(graded: list[dict], prev: str | None = None) -> dict:
    longs = [r for r in graded if r["side"] == "long"]
    avoids = [r for r in graded if r["side"] == "avoid"]
    by_role = {k: _stats([r for r in longs if r["role"] == k]) for k in BUY_ROLES if any(r["role"] == k for r in longs)}
    conf = {}
    for lo, hi, lab in ((0, 0.6, "under 60%"), (0.6, 0.8, "60-80%"), (0.8, 1.01, "80%+")):
        rows = [r for r in longs if isinstance(r.get("conf"), (int, float)) and lo <= r["conf"] < hi]
        if rows:
            conf[lab] = _stats(rows)
    s = dict(long=_stats(longs), avoid=_stats(avoids), byRole=by_role, byConfidence=conf)
    s["status"] = status_of(s["long"], prev)
    # An ok is worth something only when the names it passes beat the names it refuses. avoid.edge is positive when the
    # refused names lagged, so the difference is the sum.
    if s["long"].get("n", 0) >= MIN_JUDGE and s["avoid"].get("n", 0) >= MIN_JUDGE:
        s["separation"] = round(s["long"]["edge"] + s["avoid"]["edge"], 4)
    s["line"] = line(s)
    return s


def line(s: dict) -> str | None:
    lg, av = s.get("long") or {}, s.get("avoid") or {}
    if lg.get("n", 0) < MIN_JUDGE // 2:
        return None
    out = (f"Your BUY calls on real stocks ({lg['n']} graded, {HORIZON} sessions later against SPY): {lg['right']} beat SPY "
           f"({lg['hit']:.0%}), average {lg['edge']:+.1%} per call.")
    if av.get("n", 0) >= MIN_JUDGE // 4:
        out += f" Your SKIP / WAIT calls: {av['right']}/{av['n']} right ({av['hit']:.0%})."
    sep = s.get("separation")
    if sep is not None:
        out += f" The names you approved did {sep:+.1%} against the names you refused" + (
            ": no real difference, so your ok carried no information. Say what is different about THIS name, or say skip."
            if sep < SMALL_GAP else ".")
    if s.get("status") == "weak":
        out += (" Status WEAK: your 'ok' does not send a buy until this improves; the order waits for the owner's tap. "
                "Act as a filter: say skip, wait or smaller when unsure, and ok only when the facts carry it.")
    elif s.get("status") == "good":
        out += " Status GOOD: your ok calls have earned automatic orders."
    return out


def update(state, today: date | None = None, log=print, fetch=None, intent_of=None) -> dict:
    """Every evening (grading.nightly) -> .state/learned/trust.json."""
    state = Path(state)
    today = datetime.now(ET).date() if today is None else today
    since = (today - timedelta(days=WINDOW_DAYS)).isoformat()
    from .decisions import load as dload
    if intent_of is None:
        import sqlite3
        db = sqlite3.connect(f"file:{state / 'ibkr.db'}?mode=ro", uri=True, timeout=30)   # read-only

        def intent_of(pid):
            row = db.execute("SELECT intent FROM proposals WHERE id=?", (pid,)).fetchone()
            try:
                return json.loads(row[0]) if row and row[0] else None
            except ValueError:
                return None
    p = state / "learned" / "trust.json"
    prev = _load(p, {})
    rows = review_rows(_load(state / "ai" / "reviews.json", {})) + \
        [r for r in dload(state, since) if r.get("role") in LOG_ROLES]
    calls = buy_calls(rows, intent_of, since)
    now_s = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if not calls:
        doc = dict(at=now_s, status="unproven", line=None, long=dict(n=0), avoid=dict(n=0))
    else:
        if fetch is None:
            from .dailybars import frames as fetch
        bars = fetch(sorted({c["symbol"] for c in calls} | {"SPY"}), state, today) or {}
        if bars.get("SPY") is None or len(bars) < 2:
            # The price download failed. A failure must not lift a hold, so the old record stays, with its old date:
            # after STALE_DAYS of failures it stops blocking.
            log("trust: no price data tonight, the last record stays")
            return dict(skipped="no price data", doc={k: prev.get(k) for k in ("at", "status", "long", "avoid", "line")})
        doc = dict(at=now_s, calls=len(calls), **summarize(grade(calls, bars), prev.get("status")))
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, indent=1))
        tmp.replace(p)                                    # never a half-written file for the order gate
    except OSError as e:
        log(f"trust: save failed: {e}")
    log(f"trust: {doc.get('long', {}).get('n', 0)} buy calls graded — {doc.get('status')}")
    return dict(doc={k: doc.get(k) for k in ("at", "status", "long", "avoid", "line")})


def current(state, now: datetime | None = None) -> dict:
    """The record the order gate reads; {} when missing or older than STALE_DAYS (then nothing is blocked)."""
    d = _load(Path(state) / "learned" / "trust.json", {})
    try:
        age = ((now or datetime.now(timezone.utc)) - datetime.fromisoformat(d["at"])).days
    except Exception:  # noqa: BLE001
        return {}
    return d if age <= STALE_DAYS else {}


def gate(state, intent: dict, now: datetime | None = None) -> str | None:
    """Why Claude's ok alone may not send this buy (None = it may)."""
    if not is_pick(intent):
        return None
    d = current(state, now)
    if d.get("status") != "weak":
        return None
    lg = d.get("long") or {}
    return (f"Claude's buys have beaten SPY {lg.get('right')}/{lg.get('n')} times ({lg.get('hit', 0):.0%}) — "
            "its ok alone doesn't send a buy; waits for your tap")


def block(state, now: datetime | None = None) -> str | None:
    d = current(state, now)
    return ("YOUR GRADED RECORD: " + d["line"]) if d.get("line") else None
