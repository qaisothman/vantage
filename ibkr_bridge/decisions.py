"""Claude's decisions, all in one place, with graded outcomes.

Claude decides in many roles: the order review, the desk, the alert dispatcher, the automatic-order judge
(autojudge), the crash protocol. Every decision is one line in `.state/decisions/log.jsonl`:

  {id, at, role, symbol, verdict, view, price, why, refs, usd}

  view  long  = Claude backed owning it (ok / take / buy / keep / hold / approve)
        avoid = Claude kept money out or took it off (skip / drop / no / sell / exit / wait / withdraw)
        none  = nothing to grade (a judgement on a stop move, a tripwire, a note)

The watcher ships new lines to Supabase `claude_decisions` (outbox by line number, like audit.py). Every long or avoid
decision about a stock is graded 10 trading days later against SPY (grading.py, cases.py). Recording never blocks or breaks
the decision itself.
"""
from __future__ import annotations

import fcntl
import json
import os
import time as _time
import uuid
from datetime import datetime, timezone
from pathlib import Path

LONG = {"ok", "take", "buy", "keep", "hold", "approve", "yes", "add"}
AVOID = {"skip", "drop", "no", "sell", "exit", "trim", "wait", "withdraw", "avoid", "none", "fix"}
EVERY_S = 60
_LAST = {"t": 0.0}


def _dir(state) -> Path:
    p = Path(state) / "decisions"
    p.mkdir(parents=True, exist_ok=True)
    return p


def view_of(verdict: str | None, symbol: str | None) -> str:
    v = str(verdict or "").lower()
    if not symbol or symbol in ("ALERTS", "DESK", "GENERAL", "MARKET", "SYSTEM"):
        return "none"
    return "long" if v in LONG else "avoid" if v in AVOID else "none"


def _price(state, symbol: str | None) -> float | None:
    """Last IBKR stream price for the symbol (no network)."""
    if not symbol:
        return None
    try:
        q = json.loads((Path(state) / "stream" / "quotes.json").read_text())
        if _time.time() - float(q.get("ts") or 0) > 300:
            return None
        v = (q.get("quotes") or {}).get(str(symbol).upper()) or {}
        return float(v.get("last") or 0) or None
    except Exception:  # noqa: BLE001
        return None


def record(state, role: str, symbol: str | None, verdict: str | None, why: str = "", refs=None,
           usd: float | None = None, price: float | None = None, now: datetime | None = None,
           conf: float | None = None) -> dict | None:
    """Append one decision. Never raises."""
    try:
        sym = str(symbol or "").upper() or None
        row = dict(id=uuid.uuid4().hex[:12], at=(now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
                   role=role, symbol=sym, verdict=str(verdict or "").lower() or None, view=view_of(verdict, sym),
                   price=price if price is not None else _price(state, sym), why=str(why or "")[:600],
                   refs=refs if isinstance(refs, (list, dict)) or refs is None else [refs],
                   usd=round(float(usd), 4) if usd else None,
                   conf=round(float(conf), 3) if isinstance(conf, (int, float)) else None)
        line = json.dumps(row, default=str) + "\n"
        p = _dir(state) / "log.jsonl"
        with open(p, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.write(line)
            f.flush()
            fcntl.flock(f, fcntl.LOCK_UN)
        return row
    except Exception:  # noqa: BLE001
        return None


def order_verdict(intent: dict, approved: bool) -> str:
    """A yes/no on an order -> a gradeable verdict: approving a stock buy = buy, a stock sell = sell; refusing a buy
    = no, refusing a sell = hold. Stops, options and spreads are recorded but not graded (note)."""
    t = (intent or {}).get("type")
    if t == "stock_buy":
        return "buy" if approved else "no"
    if t == "stock_sell":
        return "sell" if approved else "hold"
    return "note"


def load(state, since: str | None = None) -> list[dict]:
    p = _dir(state) / "log.jsonl"
    out = []
    try:
        with open(p) as f:
            for ln in f:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if since and str(r.get("at", "")) < since:
                    continue
                out.append(r)
    except OSError:
        pass
    return out


def ship(state, remote, force: bool = False) -> int:
    """Watcher: new lines -> Supabase claude_decisions (at-least-once; the RPC ignores repeats)."""
    if remote is None or (not force and _time.time() - _LAST["t"] < EVERY_S):
        return 0
    _LAST["t"] = _time.time()
    d = _dir(state)
    sp = d / "shipped.json"
    try:
        done = int(json.loads(sp.read_text()).get("lines") or 0)
    except Exception:  # noqa: BLE001
        done = 0
    try:
        with open(d / "log.jsonl") as f:
            lines = f.readlines()
    except OSError:
        return 0
    new = lines[done:done + 500]
    if not new:
        return 0
    rows = []
    for ln in new:
        try:
            rows.append(json.loads(ln))
        except ValueError:
            continue
    if rows:
        remote._rpc("bridge_claude_decisions_add", {"p_secret": remote.secret, "p_rows": rows})
    tmp = sp.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(lines=done + len(new), at=datetime.now(timezone.utc).isoformat(timespec="seconds"))))
    os.replace(tmp, sp)
    return len(rows)


def calls(state, since: str) -> list[dict]:
    """Gradeable decisions (long or avoid, with a symbol): [{symbol, verdict, day, role, view, conf}]."""
    seen, out = set(), []
    for r in load(state, since):
        if r.get("view") not in ("long", "avoid") or not r.get("symbol"):
            continue
        day = str(r.get("at", ""))[:10]
        key = (r["role"], r["symbol"], r["view"], day)
        if key in seen:
            continue
        seen.add(key)
        out.append(dict(symbol=r["symbol"], verdict=r.get("verdict"), view=r["view"], day=day, role=r["role"],
                        conf=r.get("conf")))
    return out
