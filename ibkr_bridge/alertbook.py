"""Price alerts file (.state/alerts.json): one writer at a time, nothing active is ever dropped.

  * the push says "order ready to approve" only for orders that exist: x["orderIds"]
  * a plan armed on one ticker but priced for another (an alert on SPY that buys AAPL) is caught: then.symbol +
    price_problem()
  * a bid under the market doesn't wait for an alert, a tap and Claude: agent.t_set_alert sends the owner's to
    propose_order (rests at IBKR)
  * the file is changed under a lock, never overwritten with an old copy: locked(), changes by id

One set of orders per alert, ever: a firing alert is "firing" on disk, its orders carry meta.alert = its id
(orders_of), and a run that died half-way is finished by the next one (recover) without making them again.
"""
from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

from . import trace

# finished alerts kept; active / firing ones are always kept. Every alert ends, so old ones don't stay armed:
# Claude's own after CLAUDE_DAYS, the owner's after OWNER_DAYS, unless it was given its own end (`days` on
# set_alert; the crash plan sets its own).
KEEP = 200
CLAUDE_DAYS = 14
OWNER_DAYS = 30
MAX_DAYS = 90
PRICE_BAND = 0.35           # a bid further than this from its reference = another ticker's price
MAX_RUNS = 3                # runs that may die on one alert before it is given up (and the owner is told)
LOCK_WAIT_S = 10
OPEN = ("active", "firing")


def path(state) -> Path:
    return Path(state) / "alerts.json"


@contextmanager
def locked(state):
    p = Path(state) / "alerts.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w") as f:
        end = time.monotonic() + LOCK_WAIT_S               # protect's loop calls this: it must never hang here
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise TimeoutError("alerts.json is locked by another process") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def load(state) -> list[dict]:
    """The alerts. A file that can't be read raises: writing [] over it would delete every alert."""
    p = path(state)
    if not p.exists():
        return []
    al = json.loads(p.read_text())
    if not isinstance(al, list):
        raise ValueError("alerts.json is not a list")
    return [x for x in al if isinstance(x, dict)]


def trim(al: list[dict]) -> list[dict]:
    done = [x for x in al if x.get("status") not in OPEN]
    drop = {id(x) for x in done[:-KEEP]} if len(done) > KEEP else set()
    return [x for x in al if id(x) not in drop]


def save(state, al: list[dict]):
    p = path(state)
    p.parent.mkdir(parents=True, exist_ok=True)
    t = p.with_name(f"alerts.{os.getpid()}.tmp")
    t.write_text(json.dumps(trim(al), default=str))
    t.replace(p)


def add(state, *rows: dict):
    for x in rows:
        if x.get("then"):
            x.setdefault("trace", trace.here())          # its order comes later, from another run
    with locked(state):
        al = load(state)
        al += rows
        save(state, al)


def update(state, aid: str, only_status: str | None = None, **kw) -> bool:
    """Change one alert by id on the file as it is NOW. only_status: not if it was removed / replaced meanwhile."""
    with locked(state):
        al = load(state)
        x = next((x for x in al if x.get("id") == aid), None)
        if x is None or (only_status is not None and x.get("status") != only_status):
            return False
        x.update(kw)
        save(state, al)
        return True


# ------------------------------------------------------------------ plans
def order_symbol(x: dict) -> str:
    """The ticker the plan trades: then.symbol for a buy (alert on SPY, buy AAPL); a sale is always the alert's own."""
    th = x.get("then") or {}
    return str((th.get("symbol") if th.get("action") == "buy" else None) or x.get("symbol") or "").upper()


def bids(plan: dict) -> list[float]:
    out = []
    for v in list(plan.get("limits") or []) + [plan.get("limit")]:
        try:
            if v is not None:
                out.append(float(v))
        except (TypeError, ValueError):
            pass
    return out


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def price_problem(sym: str, plan: dict, *refs) -> str | None:
    """Does the plan carry prices of another ticker (an SPY level on an AAPL order)? Buys only: nothing
    may stand in the way of a sale, and the crash protocol's buy-backs come with their own prices. refs = the
    alert's own levels, or the live price of then.symbol: a bid must be near one of them; the stop and the
    invalidation must be under the bids and not under half of them."""
    if plan.get("action") != "buy" or plan.get("crash_buyback"):
        return None
    rs, bs = [x for x in map(_num, refs) if x and x > 0], bids(plan)
    far = [b for b in bs if rs and all(abs(b / x - 1) > PRICE_BAND for x in rs)]
    hi = [x for x in (_num(plan.get("stop")), _num(plan.get("invalid_below"))) if x is not None and bs
          and not (min(bs) * 0.5 <= x < max(bs))]
    tail = ("if the order is for another ticker, give it in then.symbol; every price in the plan (bids, stop, "
            "invalid_below) is that ticker's price")
    if far:
        return f"{far[0]:g} isn't a {sym} price (compared with {rs[0]:.2f}) — {tail}"
    if hi:
        return f"{hi[0]:g} is not under the {sym} bids, or far below them — {tail}"
    return None


def outcome(ids: list, lines: list[str]) -> str:
    """What to tell the owner: an order exists, or why not."""
    if ids:
        return "order ready to approve"
    why = "; ".join(lines) or "nothing created"
    return (why if why.startswith("not prepared") else "refused: " + why)[:500]


def orders_of(store, aid, limit: int = 800) -> list[str]:
    """The real orders already made for this alert. An order the risk check refused when it was proposed (it carries
    violations) never existed; one the owner rejected, or Claude withdrew, did."""
    if not aid or store is None:
        return []
    return [p["id"] for p in store.list(limit=limit)
            if ((p.get("intent") or {}).get("meta") or {}).get("alert") == aid
            and not (p.get("status") == "rejected" and p.get("violations"))]


def recover(al: list[dict], made: dict[str, list]) -> list[dict]:
    """'firing' rows of a run that died (the caller holds the run lock, so nobody is working on them): its orders exist
    -> fired with them; none -> active again, so a planned sale is never lost; MAX_RUNS runs died on it -> given up.
    made: {alert id: its orders}. A row not in `made` (its orders couldn't be read) is left alone. -> the changed rows."""
    out = []
    for x in al:
        if x.get("status") != "firing" or x.get("id") not in made:
            continue
        ids = made[x["id"]]
        n = len(bids(x.get("then") or {})) or 1
        if ids:
            x.update(status="fired", orderIds=ids, planStatus=f"interrupted: {len(ids)} of {n} order(s) were prepared "
                     "(Orders shows where they stand)")
        elif int(x.get("runs") or 1) >= MAX_RUNS:
            x.update(status="fired", orderIds=[], planStatus=f"not prepared: {MAX_RUNS} runs died on it")
        else:
            x["status"] = "active"
        out.append(x)
    return out


# ------------------------------------------------------------------ end dates
def protective(x: dict) -> bool:
    """An alert that carries a SALE plan: it never ends by itself, because an exit plan that quietly runs out would
    leave the holding without it. It ends when it fires, the owner removes it, or `days` was given."""
    return (x.get("then") or {}).get("action") == "sell"


def end_of(x: dict) -> str | None:
    """When the alert ends (ISO minutes, New York): its own `expires`, else `at` + 14 days (Claude's) / 30 (the owner's).
    None when neither is known (it then gets an end from the first time it is seen, by the caller), and for a
    protective alert without its own end."""
    if x.get("expires"):
        return str(x["expires"])
    if protective(x):
        return None
    from datetime import datetime, timedelta
    try:
        at = datetime.fromisoformat(str(x.get("at")))
    except (TypeError, ValueError):
        return None
    from .store import ET
    at = at if at.tzinfo else at.replace(tzinfo=ET)
    return (at + timedelta(days=OWNER_DAYS if x.get("by_owner") else CLAUDE_DAYS)).astimezone(ET).isoformat(timespec="minutes")


def ended(end: str, now) -> bool:
    """end <= now, comparing real times (an end stored in UTC is not 5 hours late); unreadable -> string compare."""
    from datetime import datetime
    try:
        e = datetime.fromisoformat(str(end))
        if e.tzinfo is None:
            from .store import ET
            e = e.replace(tzinfo=ET)
        return e <= now
    except (TypeError, ValueError):
        return str(end) < now.isoformat(timespec="minutes")


def days_end(now, days, by_owner: bool, protect: bool = False) -> str | None:
    """The end of a new alert: `days` from now (1..90), else the default for whose it is; a protective alert (sale
    plan) without `days` -> None (no end)."""
    from datetime import timedelta
    try:
        n = int(days) if days is not None else None
    except (TypeError, ValueError):
        n = None
    if not n and protect:
        return None
    n = max(1, min(MAX_DAYS, n)) if n else (OWNER_DAYS if by_owner else CLAUDE_DAYS)
    return (now + timedelta(days=n)).isoformat(timespec="minutes")


# ------------------------------------------------------------------ close alerts
def is_close(x: dict) -> bool:
    """A 'closes above / below' alert: judged on the session's (or the week's) closing price, not intraday."""
    return x.get("on") == "close"


def close_words(x: dict) -> str:
    return "week closed" if x.get("period") == "week" else "closed"
