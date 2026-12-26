"""One stored thesis per position, read by every Claude role and enforced by the order check.

Without a shared record each role would rebuild its own picture from the files, and they could contradict each other: one
says do not add while another prepares a buy. The thesis holds why a position is owned, what ends it and who touched it last.

One THESIS per real position and per real opening that waits or works, plus one MARKET thesis:

  key            "SYM" or the option contract key "SYM YYYYMMDD 55P"
  status         planned | open | closing | closed
  owner          the strategy | "yours" (the account owner)
  why            one or two plain sentences
  horizon        quick | swing | hold
  invalidation   {below|above: price, or: "text", basis: who set it}
  plan           {adds: [{at, qty}], trims: [{at, qty}], exit: "text"}
  doNot          [{tag: add | average_down | sell | note, text, by, at}]
  conviction     low | normal | high
  lastTouch      {role, at, action, why}        log = the last KEEP_LOG touches
  outcome        (closed) {pnl, r, days, how, exit, invalidated, line}

Code makes and closes a thesis: Bridge.propose -> planned, a fill -> open, the position gone -> closed (sync()). Claude
changes it with the agent tool update_thesis; the review, the desk and the rounds record what they did. A field the owner set
is LOCKED: an edit by anyone else is refused until the owner changes it.

conflict() runs inside Bridge._check for real orders and refuses:
  · a buy of a name whose thesis says do not add / do not average down
  · a sale by a plan, a rule or Claude (executor priority P2 / P3) while the thesis says hold through and its
    invalidation isn't hit
  · a new opening of a name whose thesis was closed as invalidated in the last REOPEN_DAYS days
These violations start with "thesis: " and are soft (overlimit.SOFT): the owner's tap still sends the order. Emergencies
(P1), stops, hedges and the owner's direct orders pass.

update() runs every evening (grading.nightly): was the line that ended a position right? record_block() puts the answer into
the deciding prompts.

State: .state/mind/theses.json (flock) + .state/mind/history.jsonl (append-only). Nothing here places an order.
"""
from __future__ import annotations

import fcntl
import json
import time as _time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
MARKET = "MARKET"
STATUSES = ("planned", "open", "closing", "closed")
HORIZONS = ("quick", "swing", "hold")
CONVICTIONS = ("low", "normal", "high")
TAGS = ("add", "average_down", "sell", "note")
# doNot: the owner's entries are kept, the list itself stays open to other roles
LOCKABLE = ("why", "horizon", "invalidation", "plan", "doNot", "conviction")
KEEP_LOG = 12
KEEP_CLOSED = 300
REOPEN_DAYS = 5                 # a name closed as invalidated: no new system opening for this many days
STALE_SESSIONS = 10             # an open thesis nobody touched for this many sessions gets one look
SNAP_MAX_MIN = 20               # sync() only closes theses on a snapshot this fresh …
GONE_CONFIRM_S = 90             # … and after the position is missing on two passes this far apart
OPENING_TYPES = ("stock_buy", "option_buy", "debit_spread_open", "put_spread_open", "csp_open", "cc_open")
SELL_TYPES = ("stock_sell", "option_close", "debit_spread_close", "put_spread_close")


# ---------------------------------------------------------------- storage
def _dir(state) -> Path:
    p = Path(state) / "mind"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _path(state) -> Path:
    return _dir(state) / "theses.json"


@contextmanager
def _locked(state):
    with open(_dir(state) / "theses.lock", "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def _now(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(ET).isoformat(timespec="seconds")


def _dt(s) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(s))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _f(x, d=None):
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def _read(state) -> dict:
    try:
        d = json.loads(_path(state).read_text())
    except Exception:  # noqa: BLE001
        d = {}
    d.setdefault("theses", {})
    d.setdefault("closed", [])
    d.setdefault("market", None)
    d.setdefault("seen", {})
    return d


def _write(state, d: dict):
    p = _path(state)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1, default=str))
    tmp.replace(p)


def _history(state, row: dict):
    try:
        with open(_dir(state) / "history.jsonl", "a") as f:
            f.write(json.dumps(row, default=str) + "\n")
    except Exception:  # noqa: BLE001 — history never breaks a write
        pass


def load(state) -> dict:
    return _read(state)


def history(state, key: str | None = None, limit: int = 40) -> list[dict]:
    """Newest last. key 'SYM' also returns that name's option contracts."""
    out = []
    try:
        for ln in (_dir(state) / "history.jsonl").read_text().splitlines():
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if key and not _same_name(str(r.get("key", "")), key):
                continue
            out.append(r)
    except Exception:  # noqa: BLE001
        pass
    return out[-limit:]


# ---------------------------------------------------------------- keys
def _same_name(k: str, sym: str) -> bool:
    k, sym = k.upper(), str(sym).upper()
    return k == sym or k.startswith(sym + " ")


def underlying(key: str) -> str:
    return str(key).upper().split(" ")[0]


def option_key(sym, expiry, strike, right) -> str:
    return f"{str(sym).upper()} {str(expiry).replace('-', '')} {float(strike):g}{str(right or '').upper()[:1]}"


def key_of(intent: dict) -> str:
    """The thesis key an intent belongs to."""
    sym = str(intent.get("symbol", "")).upper()
    t = intent.get("type")
    try:
        if t in ("option_buy", "option_close", "cc_open", "csp_open") and intent.get("expiry"):
            right = intent.get("right") or ("C" if t == "cc_open" else "P" if t == "csp_open" else "")
            return option_key(sym, intent["expiry"], intent.get("strike") or intent.get("short_strike"), right)
        if t in ("debit_spread_open", "debit_spread_close"):
            return option_key(sym, intent["expiry"], intent["long_strike"], intent.get("right"))
        if t in ("put_spread_open", "put_spread_close"):
            return option_key(sym, intent["expiry"], intent["short_strike"], "P")
    except (KeyError, TypeError, ValueError):
        pass
    return sym


def position_key(p: dict) -> str:
    if str(p.get("sec_type") or "STK") == "OPT":
        return option_key(p.get("symbol"), p.get("expiry"), p.get("strike") or 0, p.get("right"))
    return str(p.get("symbol", "")).upper()


# ---------------------------------------------------------------- normalising what writers send
def _is_owner(by) -> bool:
    from .owner import is_owner
    return is_owner(by)


_NEG = r"(?:don'?t|do not|dont|no|never|not)\b[^.;]{0,24}\b"


def tag_of(text: str) -> str:
    """A do-not in words -> the tag the code enforces. Only clear negatives count: a note that merely mentions
    adding or selling stays a note."""
    import re
    s = str(text or "").lower().strip()
    if s in ("average down", "average_down") or re.search(r"averag\w* down", s):
        return "average_down"
    if s in ("sell", "trim") or "hold through" in s or re.search(_NEG + r"(?:sell|trim|exit)", s) \
            or "sell before" in s:
        return "sell"
    if s == "add" or re.search(_NEG + r"(?:add|buy|buys|buying|adding)\b", s):
        return "add"
    return "note"


def _donot(items, by: str, at: str) -> list[dict]:
    out = []
    for x in items or []:
        if isinstance(x, dict):
            text = str(x.get("text") or x.get("tag") or "").strip()
            tag = x.get("tag") if x.get("tag") in TAGS else tag_of(text)
            out.append(dict(tag=tag, text=text[:160], by=x.get("by") or by, at=x.get("at") or at))
        elif str(x).strip():
            out.append(dict(tag=tag_of(x), text=str(x).strip()[:160], by=by, at=at))
    return out[:8]


def _invalidation(x) -> dict | None:
    if not x:
        return None
    if isinstance(x, (int, float)):
        return {"below": float(x)}
    if isinstance(x, str):
        return {"or": x[:200]}
    out = {}
    for k in ("below", "above"):
        v = _f(x.get(k))
        if v:
            out[k] = v
    if x.get("or"):
        out["or"] = str(x["or"])[:200]
    if x.get("basis"):
        out["basis"] = str(x["basis"])[:60]
    return out or None


def _levels(rows) -> list[dict]:
    out = []
    for r in rows or []:
        if isinstance(r, dict) and _f(r.get("at")):
            e = {"at": _f(r["at"])}
            if r.get("qty") is not None:
                e["qty"] = r["qty"]
            if r.get("when"):
                e["when"] = str(r["when"])[:12]
            if r.get("note"):
                e["note"] = str(r["note"])[:100]
            out.append(e)
    return out[:6]


def _plan(x, old: dict | None = None) -> dict:
    old = dict(old or {})
    if not isinstance(x, dict):
        return old or {"adds": [], "trims": [], "exit": ""}
    out = {"adds": old.get("adds") or [], "trims": old.get("trims") or [], "exit": old.get("exit") or ""}
    if "adds" in x:
        out["adds"] = _levels(x["adds"])
    if "trims" in x:
        out["trims"] = _levels(x["trims"])
    if "exit" in x:
        out["exit"] = str(x["exit"] or "")[:240]
    return out


def _clean(field: str, value, rec: dict, by: str, at: str):
    if field == "why":
        return str(value or "").strip()[:400]
    if field == "horizon":
        v = str(value)
        return v if v in HORIZONS else rec.get("horizon") or "swing"
    if field == "conviction":
        v = str(value or "").lower()
        return v if v in CONVICTIONS else rec.get("conviction") or "normal"
    if field == "invalidation":
        return _invalidation(value)
    if field == "plan":
        return _plan(value, rec.get("plan"))
    if field == "doNot":
        return _donot(value, by, at)
    if field == "owner":
        return str(value or "system")[:40]
    if field == "status":
        return value if value in STATUSES else rec.get("status") or "planned"
    return value


def _touch(rec: dict, role: str, action: str, why: str, at: str):
    t = dict(role=str(role)[:60], at=at, action=str(action)[:60], why=str(why or "")[:240])
    rec["lastTouch"] = t
    rec["log"] = (rec.get("log") or [])[-(KEEP_LOG - 1):] + [t]
    rec["updatedAt"] = at


# ---------------------------------------------------------------- read
def get(state, key: str) -> dict | None:
    return _read(state)["theses"].get(str(key).upper())


def for_symbol(state, sym: str, closed_days: int = 7, now: datetime | None = None) -> dict | None:
    """Every thesis on a name (stock + its option contracts + a recent close), compact, for prompts."""
    sym = str(sym or "").upper()
    if not sym:
        return None
    d = _read(state)
    live = [_brief(r) for k, r in d["theses"].items() if _same_name(k, sym)]
    cut = (now or datetime.now(timezone.utc)) - timedelta(days=closed_days)
    past = [_brief(r) for r in d["closed"][-60:] if _same_name(r.get("key", ""), sym)
            and (_dt(r.get("closedAt")) or cut) >= cut]
    if not live and not past:
        return None
    out = {"note": "the shared record of WHY this is owned and what ends it — stay consistent with it, or change it "
                   "with update_thesis and say why"}
    if live:
        out["theses"] = live
    if past:
        out["recentlyClosed"] = past[-2:]
    return out


def _brief(r: dict) -> dict:
    out = {k: r.get(k) for k in ("key", "status", "owner", "why", "horizon", "conviction", "invalidation")
           if r.get(k) not in (None, "", [])}
    pl = r.get("plan") or {}
    if pl.get("adds") or pl.get("trims") or pl.get("exit"):
        out["plan"] = {k: v for k, v in pl.items() if v}
    if r.get("doNot"):
        out["doNot"] = [f"{x['text']} ({x.get('by')})" for x in r["doNot"]]
    if r.get("locks"):
        out["setByOwner"] = sorted(r["locks"])
    if r.get("lastTouch"):
        out["lastTouch"] = r["lastTouch"]
    if r.get("outcome"):
        out["outcome"] = r["outcome"]
        out["closedAt"] = r.get("closedAt")
    return out


def short(state, key: str) -> dict | None:
    """One position's thesis in a few fields (rows of get_portfolio / get_positions / the crash facts)."""
    r = get(state, key)
    if r is None:
        return None
    inv = r.get("invalidation") or {}
    out = dict(owner=r.get("owner"), why=r.get("why") or "unknown", horizon=r.get("horizon"),
               conviction=r.get("conviction"))
    wrong = ", ".join(x for x in (f"below {inv['below']:g}" if inv.get("below") else "",
                                  f"above {inv['above']:g}" if inv.get("above") else "", inv.get("or") or "") if x)
    if wrong:
        out["wrongIf"] = wrong
    pl = r.get("plan") or {}
    if pl.get("trims") or pl.get("exit"):
        out["plan"] = {k: v for k, v in pl.items() if v and k != "adds"}
    if r.get("doNot"):
        out["doNot"] = [f"{x['text']} ({x.get('by')})" for x in r["doNot"]]
    if r.get("locks"):
        out["setByOwner"] = sorted(r["locks"])
    lt = r.get("lastTouch") or {}
    if lt:
        out["last"] = (f"{lt.get('role')} {str(lt.get('at'))[5:16]}: {lt.get('action')}"
                       + (f" — {lt['why'][:100]}" if lt.get("why") else ""))
    return out


def market(state) -> dict | None:
    return _read(state).get("market")


def market_line(state) -> str | None:
    m = market(state)
    if not m or not (m.get("lean") or m.get("base")):
        return None
    parts = [f"lean {m['lean']}" if m.get("lean") else None,
             f"base: {m['base']}" if m.get("base") else None,
             f"bull: {m['bull']}" if m.get("bull") else None,
             f"bear: {m['bear']}" if m.get("bear") else None,
             ("levels " + ", ".join(str(x) for x in m["levels"][:6])) if m.get("levels") else None,
             f"changes if: {m['changeIf']}" if m.get("changeIf") else None]
    return ("MARKET THESIS (" + str(m.get("by") or "?") + ", " + str(m.get("updatedAt") or "")[:10] + "): "
            + "; ".join(p for p in parts if p))


def _line(r: dict) -> str:
    inv = r.get("invalidation") or {}
    wrong = ", ".join([f"below {inv['below']:g}" if inv.get("below") else "",
                       f"above {inv['above']:g}" if inv.get("above") else "", inv.get("or") or ""]).strip(", ")
    wrong = ", ".join(x for x in wrong.split(", ") if x)
    pl = r.get("plan") or {}
    plan = "; ".join(x for x in (
        ("add " + ", ".join(f"{a['at']:g}" for a in pl.get("adds") or [])) if pl.get("adds") else "",
        ("trim " + ", ".join(f"{a['at']:g}" for a in pl.get("trims") or [])) if pl.get("trims") else "",
        ("exit: " + pl["exit"]) if pl.get("exit") else "") if x)
    dn = "; ".join(f"{x['text']} ({str(x.get('by'))[:18]})" for x in r.get("doNot") or [])
    lt = r.get("lastTouch") or {}
    s = (f"- {r['key']} [{r.get('status')} · {r.get('owner')} · {r.get('horizon')} · {r.get('conviction')}]: "
         f"{r.get('why') or 'why unknown'}")
    if wrong:
        s += f" Wrong if {wrong}."
    if plan:
        s += f" Plan: {plan}."
    if dn:
        s += f" DO NOT: {dn}."
    if lt:
        s += f" Last: {lt.get('role')} {str(lt.get('at'))[5:16]} {lt.get('action')}."
    return s[:520]


def block(state, symbols=None, limit: int = 14) -> str:
    """The theses as prompt text: the market thesis + the theses of the names in play (all open ones when None)."""
    d = _read(state)
    rows = list(d["theses"].values())
    if symbols is not None:
        want = {str(s).upper() for s in symbols}
        rows = [r for r in rows if underlying(r["key"]) in want]
    rows.sort(key=lambda r: (r.get("status") != "open", r["key"]))
    lines = []
    ml = market_line(state)
    if ml:
        lines.append(ml)
    lines += [_line(r) for r in rows[:limit]]
    if not lines:
        return ""
    return ("THESES — why each position is owned, what ends it, who touched it last. Every role reads this "
            "one record: act consistently with it, or change it first with update_thesis and say why.\n"
            + "\n".join(lines))


# ---------------------------------------------------------------- write
def upsert(state, key: str, role: str, action: str = "update", note: str = "", now: datetime | None = None,
           **fields) -> dict:
    """Create or change a thesis. Fields the owner set (locks) are kept against a later edit by anyone else; the
    result carries `kept` = the fields that were refused. Unknown fields are stored as given (avg, qty, last,
    stop0 …)."""
    key = str(key).upper()
    at = _now(now)
    by_owner = _is_owner(role)
    with _locked(state):
        d = _read(state)
        rec = d["theses"].get(key)
        new = rec is None
        if new:
            rec = dict(key=key, status="planned", owner="system", why="", horizon="swing", invalidation=None,
                       plan={"adds": [], "trims": [], "exit": ""}, doNot=[], conviction="normal", openedAt=None,
                       createdAt=at, updatedAt=at, lastTouch=None, log=[], locks={})
            d["theses"][key] = rec
        kept, changed = [], []
        for f, v in fields.items():
            if v is None and f not in ("invalidation",):
                continue
            if f in LOCKABLE and f != "doNot" and not by_owner and f in (rec.get("locks") or {}):
                kept.append(f)
                continue
            val = _clean(f, v, rec, role, at)
            if f == "doNot" and not by_owner:            # Claude can't drop a do-not the owner wrote
                mine = [x for x in rec.get("doNot") or [] if _is_owner(x.get("by"))]
                val = mine + [x for x in val if x["text"] not in {m["text"] for m in mine}]
            if rec.get(f) != val:
                rec[f] = val
                changed.append(f)
                if by_owner and f in LOCKABLE and f != "doNot":
                    rec.setdefault("locks", {})[f] = dict(by=str(role)[:40], at=at)
        if rec.get("status") == "open" and not rec.get("openedAt"):
            rec["openedAt"] = at
        if new or changed or note:
            _touch(rec, role, action, note or (("set " + ", ".join(changed)) if changed else ""), at)
            _write(state, d)
            _history(state, dict(at=at, key=key, role=role, action="created" if new else action,
                                 why=note, changed=changed,
                                 values={f: rec.get(f) for f in changed if f in LOCKABLE or f in ("status", "owner")}))
        out = dict(rec)
    if kept:
        out["kept"] = kept
    return out


def touch(state, key: str, role: str, action: str, why: str = "", now: datetime | None = None) -> dict | None:
    """Record that a role acted on a position (no field change)."""
    key = str(key).upper()
    at = _now(now)
    with _locked(state):
        d = _read(state)
        rec = d["theses"].get(key)
        if rec is None:
            return None
        _touch(rec, role, action, why, at)
        _write(state, d)
    _history(state, dict(at=at, key=key, role=role, action=action, why=why))
    return rec


def close(state, key: str, outcome: dict | None = None, role: str = "system", now: datetime | None = None) -> dict | None:
    """Move a thesis to the closed list with its outcome. -> the closed record (handed to case memory)."""
    key = str(key).upper()
    at = _now(now)
    with _locked(state):
        d = _read(state)
        rec = d["theses"].pop(key, None)
        if rec is None:
            return None
        oc = dict(outcome or {})
        inv = rec.get("invalidation") or {}
        ex = _f(oc.get("exit"))
        hit = bool(oc.get("invalidated"))
        if not hit and ex and inv.get("basis") != "entry stop":       # the bought-with stop is risk, not the story
            hit = bool((inv.get("below") and ex <= inv["below"]) or (inv.get("above") and ex >= inv["above"]))
        oc["invalidated"] = hit
        rec.update(status="closed", closedAt=at, outcome=oc)
        _touch(rec, role, "closed", str(oc.get("how") or ""), at)
        d["closed"] = (d["closed"] + [rec])[-KEEP_CLOSED:]
        _write(state, d)
    _history(state, dict(at=at, key=key, role=role, action="closed", why=str(oc.get("how") or ""), outcome=oc))
    return rec


def drop(state, key: str, why: str, now: datetime | None = None):
    """A planned thesis whose order never became a position: forgotten (history keeps one line)."""
    key = str(key).upper()
    with _locked(state):
        d = _read(state)
        if d["theses"].pop(key, None) is None:
            return
        _write(state, d)
    _history(state, dict(at=_now(now), key=key, role="system", action="dropped", why=why))


def set_market(state, role: str, now: datetime | None = None, **fields) -> dict:
    at = _now(now)
    with _locked(state):
        d = _read(state)
        m = dict(d.get("market") or {})
        if _is_owner(m.get("by")) and not _is_owner(role) and m.get("lockedUntil", "") > at:
            return dict(m, kept=True)
        for k in ("lean", "base", "bull", "bear", "changeIf"):
            if fields.get(k):
                m[k] = str(fields[k])[:260]
        if fields.get("levels"):
            m["levels"] = [x for x in fields["levels"] if x][:8]
        m.update(updatedAt=at, by=str(role)[:40])
        if _is_owner(role):                       # the owner's market call stands until the next close
            m["lockedUntil"] = (datetime.fromisoformat(at) + timedelta(hours=20)).isoformat(timespec="seconds")
        d["market"] = m
        _write(state, d)
    _history(state, dict(at=at, key=MARKET, role=role, action="market", why=m.get("lean") or "", values=m))
    return m


def closed(state, days: int = 400) -> list[dict]:
    cut = datetime.now(timezone.utc) - timedelta(days=days)
    return [r for r in _read(state)["closed"] if (_dt(r.get("closedAt")) or cut) >= cut]


# ---------------------------------------------------------------- born from an intent
def _owner(intent: dict) -> str:
    m = intent.get("meta") or {}
    s = str(m.get("strategy") or "")
    own = not m.get("claude_decided") and not m.get("auto")        # not an order Claude made itself
    if m.get("owner_word") or (own and (m.get("asked") or m.get("check") or s == "ask")):
        return "yours"
    return s or "system"


def from_intent(intent: dict) -> dict:
    """Thesis fields a real opening carries. (pure)"""
    m = intent.get("meta") or {}
    t = intent.get("type")
    why = str(intent.get("rationale") or "").strip()
    for cut in (" OVER A LIMIT", " Sized by the engine", " Claude's desk:"):
        why = why.split(cut)[0]
    inv = None
    stop = _f((m.get("stop") or {}).get("stop") if isinstance(m.get("stop"), dict) else None) or _f(intent.get("stop"))
    if t == "stock_buy" and stop:
        inv = {"below": stop, "basis": "entry stop"}
    pr = intent.get("protect") or {}
    if t in ("option_buy", "debit_spread_open") and _f(pr.get("thesis")):
        inv = {("above" if pr.get("when") == "above" else "below"): _f(pr["thesis"]), "basis": "entry stop"}
    exit_ = "the stop at IBKR, and the exit of its strategy"
    if t in ("put_spread_open", "csp_open", "cc_open"):
        exit_ = "closed at its profit target, or held to expiry"
    elif t in ("option_buy", "debit_spread_open"):
        exit_ = "exits that rest at IBKR (take profit / stop / stock level)"
    adds = []
    if t == "stock_buy" and _f(intent.get("limit")):
        adds = [{"at": _f(intent["limit"]), "qty": intent.get("qty"), "note": "order"}]
    from .config import LONG_TERM_FUNDS
    horizon = "hold" if str(intent.get("symbol", "")).upper() in LONG_TERM_FUNDS else "swing"
    return dict(owner=_owner(intent), why=why[:400] or "no reason recorded", horizon=horizon, invalidation=inv,
                conviction=m.get("conviction"), plan={"adds": adds, "trims": [], "exit": exit_}, stop0=stop)


def on_propose(state, p: dict, now: datetime | None = None) -> dict | None:
    """Bridge.propose stored a REAL opening that is waiting ('proposed'): a planned thesis is born, or the open one
    records the add. Never raises."""
    try:
        it = p.get("intent") or {}
        if it.get("account") != "live" or it.get("type") not in OPENING_TYPES or p.get("status") != "proposed":
            return None
        key = key_of(it)
        role = (it.get("meta") or {}).get("strategy") or "system"
        rec = get(state, key)
        if rec is None:
            return upsert(state, key, role, action="planned", note=f"order {p.get('id')}", now=now,
                          status="planned", orderIds=[p.get("id")], **from_intent(it))
        if rec.get("status") == "planned":          # another rung of the same idea
            f = from_intent(it)
            adds = (rec.get("plan") or {}).get("adds") or []
            new = f["plan"]["adds"]
            adds = [a for a in adds if a.get("at") not in [n["at"] for n in new]] + new
            ids = list(dict.fromkeys((rec.get("orderIds") or []) + [p.get("id")]))[-12:]
            return upsert(state, key, role, action="rung", now=now, plan={"adds": adds}, orderIds=ids)
        return touch(state, key, role, "add proposed", f"order {p.get('id')}: {it.get('qty')} @ {it.get('limit')}", now)
    except Exception:  # noqa: BLE001
        return None


def on_fill(state, p: dict, price=None, now: datetime | None = None) -> dict | None:
    """Bridge._refresh_side saw a REAL order fill. Openings -> open; exits -> a touch (sync() closes it when flat)."""
    try:
        it = p.get("intent") or {}
        if it.get("account") != "live":
            return None
        key = key_of(it)
        t = it.get("type")
        role = (it.get("meta") or {}).get("rule") or (it.get("meta") or {}).get("strategy") or "system"
        if t in OPENING_TYPES:
            rec = get(state, key)
            if rec is None:
                return upsert(state, key, role, action="opened", note=f"filled {it.get('qty')} @ {price}", now=now,
                              status="open", **from_intent(it))
            if rec.get("status") == "planned":
                return upsert(state, key, role, action="opened", note=f"filled {it.get('qty')} @ {price}", now=now,
                              status="open")
            return touch(state, key, role, "added", f"filled {it.get('qty')} @ {price}", now)
        if t in SELL_TYPES or t == "stock_stop":
            return touch(state, key, role, "sold" if t != "stock_stop" else "stop placed",
                         f"{it.get('qty')} @ {price or it.get('limit') or it.get('stop')}"
                         + (f" — {str(it.get('rationale') or '')[:140]}" if it.get("rationale") else ""), now)
    except Exception:  # noqa: BLE001
        return None
    return None


# ---------------------------------------------------------------- enforcement (Bridge._check)
def _live_price(state, sym: str) -> float | None:
    """A real market price or None — never a stored or cost-based number: the IBKR stream's last (file and quote
    < 5 min old), else the live snapshot's market price (< 20 min old) when IBKR gave one (not the average cost)."""
    try:
        q = json.loads((Path(state) / "stream" / "quotes.json").read_text())
        row = (q.get("quotes") or {}).get(sym) or {}
        fresh = _time.time() - float(q.get("ts") or 0) < 300
        at = None                                 # the line's own last tick (stream writes New York time, no zone)
        try:
            raw = row.get("tickAt") or row.get("at")
            if raw:
                at = datetime.fromisoformat(str(raw))
                at = at if at.tzinfo else at.replace(tzinfo=ET)
        except (TypeError, ValueError):
            at = None
        if fresh and (at is None or (datetime.now(timezone.utc) - at).total_seconds() < 300):
            v = _f(row.get("last"))
            if v:
                return v
    except Exception:  # noqa: BLE001
        pass
    try:
        snap = json.loads((Path(state) / "ibkr_live_snapshot.json").read_text())
        at = _dt(snap.get("at"))
        if at and (datetime.now(timezone.utc) - at).total_seconds() < 1200:
            for p in snap.get("all_positions") or snap.get("positions") or []:
                if str(p.get("symbol", "")).upper() == sym and str(p.get("sec_type", "STK")) == "STK":
                    px, avg = _f(p.get("market_price")), _f(p.get("avg_cost"))
                    if px and (not avg or abs(px - avg) > 1e-6):
                        return px
    except Exception:  # noqa: BLE001
        pass
    return None


def _last_price(state, sym: str, rec: dict | None, intent: dict | None = None) -> float | None:
    try:
        q = json.loads((Path(state) / "stream" / "quotes.json").read_text())
        if _time.time() - float(q.get("ts") or 0) < 300:
            v = _f(((q.get("quotes") or {}).get(sym) or {}).get("last"))
            if v:
                return v
    except Exception:  # noqa: BLE001
        pass
    return _f((rec or {}).get("last")) or _f((intent or {}).get("limit"))


def invalidated(rec: dict, last: float | None) -> bool:
    inv = rec.get("invalidation") or {}
    if not last:
        return False
    return bool((inv.get("below") and last <= inv["below"]) or (inv.get("above") and last >= inv["above"]))


def _owner_word(m: dict) -> bool:
    return bool(m.get("owner_word") or m.get("kill_request")
                or (m.get("asked") and not m.get("claude_decided") and not m.get("auto")))


def conflict(state, intent: dict, now: datetime | None = None) -> str | None:
    """A real intent that contradicts the thesis of its position -> one SOFT violation ('thesis: …'), else None.
    Never blocks emergencies, stops, hedges or the owner's word. Raises when the theses can't be read."""
    from .files import read
    if intent.get("account") != "live":
        return None
    m = intent.get("meta") or {}
    t = intent.get("type")
    if _owner_word(m) or m.get("hedge"):
        return None
    sym = str(intent.get("symbol", "")).upper()
    read(_path(state), {})
    d = _read(state)
    if t in OPENING_TYPES:
        bearish = (t in ("option_buy", "debit_spread_open") and str(intent.get("right") or "").upper()[:1] == "P") \
            or t == "cc_open"
        if bearish:
            return None
        rec = d["theses"].get(sym)
        if rec and rec.get("status") in ("open", "closing", "planned"):
            for x in rec.get("doNot") or []:
                if x.get("tag") == "add":
                    return (f"thesis: {sym} says do not add — \"{x.get('text')}\" ({x.get('by')}, "
                            f"{str(x.get('at'))[:10]}); change the thesis first or it waits for your tap")
                if x.get("tag") == "average_down":
                    avg, lim = _f(rec.get("avg")), _f(intent.get("limit"))
                    if t != "stock_buy" or not avg or not lim or lim < avg:
                        return (f"thesis: {sym} says do not average down — \"{x.get('text')}\" ({x.get('by')}, "
                                f"{str(x.get('at'))[:10]})"
                                + (f"; this buy at {lim:g} is under the {avg:g} cost" if avg and lim else "")
                                + "; change the thesis first or it waits for your tap")
        if not rec or rec.get("status") == "planned":
            cut = (now or datetime.now(timezone.utc)) - timedelta(days=REOPEN_DAYS)
            for r in reversed(d["closed"][-80:]):
                if underlying(r.get("key", "")) != sym or not (r.get("outcome") or {}).get("invalidated"):
                    continue
                when = _dt(r.get("closedAt"))
                if when and when >= cut:
                    return (f"thesis: {sym} was closed as invalidated on {str(r.get('closedAt'))[:10]} "
                            f"({(r.get('why') or '')[:80]}) — a new opening inside {REOPEN_DAYS} days waits "
                            "for your tap")
                break
        return None
    if t in SELL_TYPES:
        from .executor import P2, priority
        if priority(intent) < P2:
            return None
        rec = d["theses"].get(key_of(intent))
        if not rec or rec.get("status") not in ("open", "closing"):
            return None
        hold = next((x for x in rec.get("doNot") or [] if x.get("tag") == "sell"), None)
        if not hold:
            return None
        last = _last_price(state, sym, rec, intent) if key_of(intent) == sym else _last_price(state, sym, None)
        if invalidated(rec, last):
            return None
        inv = rec.get("invalidation") or {}
        line = (f"below {inv['below']:g}" if inv.get("below") else f"above {inv['above']:g}" if inv.get("above")
                else inv.get("or") or "none set")
        rule = m.get("rule") or m.get("strategy") or "this"
        return (f"thesis: {rec['key']} is held through — \"{hold.get('text')}\" ({hold.get('by')}, "
                f"{str(hold.get('at'))[:10]}) and its invalidation ({line}) isn't hit; a {rule} sell waits for "
                "your tap (emergencies and stops still act)")
    return None


# ---------------------------------------------------------------- reconcile with what is really held
def _fills(state) -> list[dict]:
    try:
        j = json.loads((Path(state) / "journal" / "fills.json").read_text())
        return list(j.values()) if isinstance(j, dict) else (j or [])
    except Exception:  # noqa: BLE001
        return []


def _fill_key(f: dict) -> str:
    if f.get("sec") == "OPT":
        return option_key(f.get("sym"), f.get("exp"), f.get("k") or 0, f.get("right"))
    return str(f.get("sym", "")).upper()


def outcome_of(state, store, rec: dict, now: datetime) -> dict:
    """How a position that is gone ended: realised P&L vs the cost the snapshot showed, R vs the first stop, how."""
    key, avg = rec["key"], _f(rec.get("avg"))
    mult = 100 if " " in key else 1
    since = str(rec.get("openedAt") or rec.get("createdAt") or "")[:19]
    sold = [f for f in _fills(state) if _fill_key(f) == key and str(f.get("side", "")).upper().startswith("S")
            and str(f.get("t") or "")[:19] >= since and f.get("book", "real") == "real"]
    qty = sum(_f(f.get("qty"), 0.0) for f in sold)
    exit_ = round(sum(_f(f.get("qty"), 0.0) * _f(f.get("px"), 0.0) for f in sold) / qty, 4) if qty else _f(rec.get("last"))
    out: dict = {"exit": exit_, "qty": qty or _f(rec.get("qty"))}
    n = out["qty"] or 0
    if avg and exit_ and n:
        out["pnl"] = round((exit_ - avg) * n * mult, 2)
        s0 = _f(rec.get("stop0"))
        if s0 and avg > s0 and mult == 1:
            out["r"] = round((exit_ - avg) / (avg - s0), 2)
    try:
        opened = _dt(rec.get("openedAt") or rec.get("createdAt"))
        out["days"] = max(0, (now - opened).days) if opened else None
    except Exception:  # noqa: BLE001
        out["days"] = None
    how = None
    if store is not None:
        try:
            for p in store.list(statuses=("filled",), limit=400):
                it = p["intent"]
                if it.get("account") == "live" and it.get("type") in SELL_TYPES and key_of(it) == key \
                        and str(p.get("created_at") or "").replace(" ", "T")[:19] >= since[:19].replace(" ", "T"):
                    mm = it.get("meta") or {}
                    how = "sold by " + str(mm.get("rule") or mm.get("strategy") or "the system")
                    break
        except Exception:  # noqa: BLE001
            pass
    if not how and sold:
        how = "stopped (IBKR stop)" if any(f.get("ref") for f in sold) else "closed in IBKR by the owner"
    out["how"] = how or "position gone (no fill seen)"
    return out


def _entry(store, key: str) -> dict | None:
    """The newest filled real opening for a key."""
    if store is None:
        return None
    try:
        for p in store.list(statuses=("filled",), limit=3000):
            it = p["intent"]
            if it.get("account") == "live" and it.get("type") in OPENING_TYPES and key_of(it) == key:
                return it
    except Exception:  # noqa: BLE001
        pass
    return None


def _held_keys(snap: dict) -> dict[str, dict]:
    """key -> {qty, avg, last}. Option legs of one spread share the thesis of the leg that has one (see sync)."""
    out: dict[str, dict] = {}
    for p in snap.get("all_positions") or []:
        q = _f(p.get("qty"), 0.0)
        if not q:
            continue
        k = position_key(p)
        cur = out.setdefault(k, dict(qty=0.0, avg=_f(p.get("avg_cost")), last=_f(p.get("market_price")),
                                     opt=str(p.get("sec_type") or "STK") == "OPT", expiry=str(p.get("expiry") or "")))
        cur["qty"] += q
    return out


def _snap_age_min(snap: dict, now: datetime) -> float | None:
    at = _dt(snap.get("at"))
    return (now - at).total_seconds() / 60 if at else None


def sync(state, store=None, snap: dict | None = None, now: datetime | None = None, enqueue=None) -> dict:
    """Make the theses match what is really held (called after every live snapshot):
      held with a planned thesis -> open · held with none -> born from its entry order, or 'yours / why unknown'
      (one deferrable dispatcher event asks Claude to fill it in) · open but gone on two fresh passes -> closed with
      its outcome · planned with no order left -> dropped. Returns what changed. Never raises."""
    out = dict(opened=[], created=[], closed=[], dropped=[], asked=[])
    try:
        state = Path(state)
        now = now or datetime.now(timezone.utc)
        if snap is None:
            snap = json.loads((state / "ibkr_live_snapshot.json").read_text())
        age = _snap_age_min(snap, now)
        fresh = age is not None and age <= SNAP_MAX_MIN
        held = _held_keys(snap)
        d = _read(state)
        # spread legs: a held option leg with no thesis of its own is covered by a sibling leg's thesis
        covered = set()
        for k, h in held.items():
            if h["opt"] and k not in d["theses"]:
                sib = [t for t in d["theses"] if t != k and underlying(t) == underlying(k) and " " in t
                       and t.split(" ")[1] == k.split(" ")[1] and t in held]
                if sib or h["qty"] < 0:
                    covered.add(k)
        waiting: dict[str, list] = {}
        selling: dict[str, float] = {}
        if store is not None:
            try:
                for p in store.list(statuses=("proposed", "approved", "submitted"), limit=600):
                    it = p["intent"]
                    if it.get("account") != "live":
                        continue
                    if it.get("type") in OPENING_TYPES:
                        waiting.setdefault(key_of(it), []).append(p["id"])
                    elif it.get("type") in SELL_TYPES:
                        selling[key_of(it)] = selling.get(key_of(it), 0.0) + (_f(it.get("qty"), 0.0) or 0.0)
            except Exception:  # noqa: BLE001
                pass
        for k, h in held.items():
            if k in covered:
                continue
            rec = d["theses"].get(k)
            if rec is None:
                ent = _entry(store, k) if store is not None else None
                if ent is not None:
                    upsert(state, k, _owner(ent), action="opened", note="held (from its entry order)", now=now,
                           status="open", avg=h["avg"], qty=h["qty"], last=h["last"], **from_intent(ent))
                    out["created"].append(k)
                else:
                    upsert(state, k, "system", action="found", note="held with no system order — the owner's own position",
                           now=now, status="open", owner="yours", why="unknown", avg=h["avg"], qty=h["qty"],
                           last=h["last"], horizon="swing")
                    out["created"].append(k)
                rec = get(state, k) or {}
            if rec.get("why") in ("unknown", "no reason recorded", "") and rec.get("status") != "planned" \
                    and enqueue is not None and not d["seen"].get("ask:" + k):
                enqueue(dict(
                    title=f"Thesis missing: {k}", kind="market", book="real", defer=True, ticker=underlying(k),
                    body=(f"The owner holds {h['qty']:g} {k} @ {h['avg'] or 0:.2f} and its thesis has no reason"
                          + (" (they bought it themselves)" if rec.get("owner") == "yours" else "") + ". Read the chart and "
                          "the news, then record a short thesis with update_thesis (why it's worth holding, what "
                          "price or event makes it wrong, the plan). The owner stays as it is. No order is needed "
                          "for this.")))
                _mark_seen(state, "ask:" + k, now)
                d["seen"]["ask:" + k] = True
                out["asked"].append(k)
            if k in out["created"]:
                continue
            patch = {}
            if rec.get("status") == "planned":
                patch["status"] = "open"
                out["opened"].append(k)
            elif rec.get("status") == "open" and selling.get(k, 0.0) >= abs(h["qty"]) - 1e-6 and selling.get(k):
                patch["status"] = "closing"
            elif rec.get("status") == "closing" and not selling.get(k):
                patch["status"] = "open"
            _patch_quiet(state, k, dict(avg=h["avg"], qty=h["qty"], last=h["last"], goneAt=None), patch, now)
        for k, rec in list(d["theses"].items()):
            if k in held:
                continue
            if rec.get("status") == "planned":
                if not waiting.get(k) and store is not None:
                    drop(state, k, "its order was withdrawn, expired or refused", now)
                    out["dropped"].append(k)
                continue
            if not fresh:
                continue
            gone = _dt(rec.get("goneAt"))
            if gone is None:
                _patch_quiet(state, k, dict(goneAt=now.isoformat(timespec="seconds")), {}, now)
                continue
            if (now - gone).total_seconds() < GONE_CONFIRM_S:
                continue
            done = close(state, k, outcome_of(state, store, rec, now), role="system", now=now)
            if done:
                out["closed"].append(k)
    except Exception as e:  # noqa: BLE001
        out["error"] = repr(e)
    return out


def _patch_quiet(state, key: str, facts: dict, fields: dict, now: datetime):
    """Bookkeeping (avg / qty / last / goneAt) without a touch; status changes are touches."""
    with _locked(state):
        d = _read(state)
        rec = d["theses"].get(key)
        if rec is None:
            return
        ch = False
        for f, v in facts.items():
            if rec.get(f) != v and not (v is None and f not in rec):
                rec[f] = v
                ch = True
        for f, v in fields.items():
            if rec.get(f) != v:
                rec[f] = v
                ch = True
                at = _now(now)
                if f == "status" and v == "open" and not rec.get("openedAt"):
                    rec["openedAt"] = at
                _touch(rec, "system", f"status {v}", "", at)
                _history(state, dict(at=at, key=key, role="system", action=f"status {v}", why=""))
        if ch:
            _write(state, d)


def _mark_seen(state, k: str, now: datetime):
    with _locked(state):
        d = _read(state)
        d["seen"][k] = _now(now)
        cut = (now - timedelta(days=30)).astimezone(ET).isoformat()
        d["seen"] = {a: b for a, b in d["seen"].items() if str(b) >= cut}
        _write(state, d)


# ---------------------------------------------------------------- staleness
def _sessions_since(ts, now: datetime) -> int:
    try:
        from .room import closes_since
        return closes_since(str(ts), now)
    except Exception:  # noqa: BLE001
        t = _dt(ts)
        return max(0, (now - t).days) if t else 0


def stale(state, now: datetime | None = None) -> list[dict]:
    """Open theses that need a look: the invalidation line is crossed while still held, or nobody touched it for
    STALE_SESSIONS sessions. (closes_since counts at most 10 sessions — exactly the threshold.)"""
    now = now or datetime.now(timezone.utc)
    out = []
    for k, r in _read(state)["theses"].items():
        if r.get("status") not in ("open", "closing"):
            continue
        last = _last_price(state, underlying(k), r) if " " not in k else _last_price(state, underlying(k), None)
        # "thesis broken" needs a LIVE price. When the gateway is logged out IBKR returns no market price and
        # the stored price is the average cost, which would raise false alarms.
        lp = _live_price(state, underlying(k))
        if invalidated(r, lp):
            inv = r.get("invalidation") or {}
            out.append(dict(key=k, kind="invalidation", last=lp, line=inv.get("below") or inv.get("above"),
                            side="below" if inv.get("below") else "above", basis=inv.get("basis"), why=r.get("why")))
        elif _sessions_since((r.get("lastTouch") or {}).get("at") or r.get("updatedAt"), now) >= STALE_SESSIONS:
            out.append(dict(key=k, kind="untouched", why=r.get("why"), last=last,
                            since=(r.get("lastTouch") or {}).get("at")))
    return out


def watch(state, enqueue, now: datetime | None = None) -> list[str]:
    """One dispatcher event per stale thesis: invalidation crossed = now (once a day per key); untouched = deferrable
    (once per STALE_SESSIONS sessions). An 'entry stop' line is reported only once the price is through it and the shares
    are still held: the stop at IBKR does its own work."""
    now = now or datetime.now(timezone.utc)
    day = now.astimezone(ET).date().isoformat()
    sent = []
    seen = _read(state)["seen"]
    for s in stale(state, now):
        k = s["key"]
        if s["kind"] == "invalidation":
            mark = f"inv:{k}:{day}"
            if seen.get(mark):
                continue
            enqueue(dict(title=f"Thesis broken: {k} {s['side']} {s['line']:g}", kind="guard", book="real",
                         priority="high", defer=False, ticker=underlying(k),
                         body=(f"{k} trades {s['last']:g}, through the line that makes its thesis wrong "
                               f"({s['side']} {s['line']:g}"
                               f"{', the stop it was bought with' if s.get('basis') == 'entry stop' else ''}) "
                               f"and it is still held. Thesis: {s.get('why') or 'unknown'}. Check get_positions (is a "
                               "stop or sell already working?), then either exit / trim, or record with update_thesis "
                               "why the thesis still stands and where it is wrong now.")))
        else:
            mark = f"old:{k}"
            if seen.get(mark):
                continue
            enqueue(dict(title=f"Thesis check: {k}", kind="market", book="real", defer=True, ticker=underlying(k),
                         body=(f"Nobody has looked at the thesis for {k} in {STALE_SESSIONS} sessions "
                               f"(\"{s.get('why') or 'unknown'}\"). Is it still true? Confirm or rewrite it with "
                               "update_thesis (why, what makes it wrong, the plan).")))
        _mark_seen(state, mark, now)
        sent.append(mark)
    return sent


def missing(state, snap: dict | None = None) -> list[str]:
    """Held real positions with no thesis at all (jobhealth 'mind'). A leg of a spread is covered by its sibling."""
    try:
        if snap is None:
            snap = json.loads((Path(state) / "ibkr_live_snapshot.json").read_text())
    except Exception:  # noqa: BLE001
        return []
    th = _read(state)["theses"]
    out = []
    for k, h in _held_keys(snap).items():
        if h["qty"] < 0:
            continue
        r = th.get(k)
        if r is None:
            sib = [t for t in th if t != k and underlying(t) == underlying(k) and " " in t and " " in k
                   and t.split(" ")[1] == k.split(" ")[1]]
            if not sib:
                out.append(k)
    return out


# ---------------------------------------------------------------- filling gaps
def backfill(state, store=None, now: datetime | None = None) -> dict:
    """Theses for the current holdings and openings from the entry orders and Claude's last decision on each name. Safe to
    run again: an existing thesis is only filled where it is empty."""
    state = Path(state)
    now = now or datetime.now(timezone.utc)
    res = sync(state, store, now=now)
    made = list(res.get("created") or [])
    for p in store.list(statuses=("proposed", "approved", "submitted"), limit=600) if store is not None else []:
        if on_propose(state, dict(p, status="proposed"), now) is not None:
            made.append(key_of(p["intent"]))
    from .decisions import load as decisions
    last = {str(r["symbol"]).upper(): r for r in decisions(state, (now - timedelta(days=14)).isoformat())
            if r.get("symbol") and r.get("why")}
    for k, rec in _read(state)["theses"].items():
        r = last.get(underlying(k))
        if r and rec.get("why") in (None, "", "unknown", "no reason recorded"):
            upsert(state, k, f"claude ({r.get('role')})", action="backfill", now=now,
                   why=f"{r.get('verdict')}: {r.get('why')}", note="from the decisions log")
    return dict(sync=res, made=sorted(set(made)), theses=len(_read(state)["theses"]))


def case_notes(state, days: int = 400) -> dict:
    """Closed theses for case memory (cases.py): why each trade was owned and how it ended, by symbol."""
    out: dict = {}
    for r in closed(state, days):
        oc = r.get("outcome") or {}
        out.setdefault(underlying(r["key"]), []).append(dict(
            opened=str(r.get("openedAt") or r.get("createdAt") or "")[:10], closed=str(r.get("closedAt") or "")[:10],
            owner=r.get("owner"), horizon=r.get("horizon"), conviction=r.get("conviction"),
            why=str(r.get("why") or "")[:160], how=oc.get("how"), invalidated=bool(oc.get("invalidated")),
            r=oc.get("r")))
    return out


# ---------------------------------------------------------------- was the line right?
LINE_HORIZON = 10          # sessions after the exit that judge the line
LINE_NEAR = 0.02           # an exit this close above the line, or through it, ended at the line
RECOVER = 0.05             # a price this far above the exit at the end of the horizon = the line was too tight
TYPE_MIN = 5


def _bars_after(pan, sym: str, day: str):
    """Daily bars of `sym` strictly after `day` (a DataFrame with Close / High / Low), or None."""
    df = (pan or {}).get(sym)
    if df is None:
        return None
    try:
        import pandas as pd
        return df[df.index > pd.Timestamp(day)]
    except Exception:  # noqa: BLE001
        return None


def grade_line(rec: dict, after, under: float | None = None) -> dict | None:
    """Was the line that ended a position right? After LINE_HORIZON sessions:
      right      leaving saved money      tooTight   the exit cut a position that then worked      flat   neither
    STOCK theses with a price line whose exit was at the line (within LINE_NEAR above it, or through it): right =
    closed lower than the exit; tooTight = RECOVER above the exit, or traded back to the cost.
    OPTION theses that ended at a loss (they have no price line of their own): judged on the UNDERLYING from its
    price at the exit (`under`) — a call: right = the stock closed lower, tooTight = RECOVER higher; a put mirrored.
    -> {grade, exit, line, basis, after, best}; None while the horizon isn't over or it doesn't apply. (pure)"""
    if after is None or len(after) < LINE_HORIZON:
        return None
    win = after.iloc[:LINE_HORIZON]
    close_n = float(win["Close"].iloc[-1])
    inv = rec.get("invalidation") or {}
    oc = rec.get("outcome") or {}
    key = str(rec.get("key", ""))
    if " " in key:                                             # an option contract
        if not under or (oc.get("pnl") is None) or float(oc["pnl"]) >= 0:
            return None
        sign = -1.0 if key.rstrip().upper().endswith("P") else 1.0
        aft = (close_n / under - 1) * sign                     # > 0 = the underlying went the option's way afterwards
        best = (float(win["High"].max()) / under - 1) if sign > 0 else (1 - float(win["Low"].min()) / under)
        g = "tooTight" if aft >= RECOVER else "right" if aft < 0 else "flat"
        return dict(grade=g, exit=_f(oc.get("exit")), line=None, basis="option exit", after=round(aft, 4),
                    best=round(best, 4), sessions=LINE_HORIZON, underlying=round(float(under), 2))
    line, ex = _f(inv.get("below")), _f(oc.get("exit"))
    if not line or not ex or ex > line * (1 + LINE_NEAR):
        return None
    best = float(win["High"].max())
    avg = _f(rec.get("avg"))
    aft, top = close_n / ex - 1, best / ex - 1
    if aft >= RECOVER or (avg and avg > ex and best >= avg):
        g = "tooTight"
    elif close_n < ex:
        g = "right"
    else:
        g = "flat"
    return dict(grade=g, exit=ex, line=line, basis=inv.get("basis") or "entry stop", after=round(aft, 4),
                best=round(top, 4), sessions=LINE_HORIZON)


def _fetch_bars(symbols: list[str]) -> dict:
    """Daily bars per symbol. Stubbed in tests (conftest)."""
    out = {}
    try:
        import yfinance as yf
    except Exception:  # noqa: BLE001
        return out
    for s in symbols[:40]:
        try:
            df = yf.download(s, period="6mo", interval="1d", auto_adjust=False, progress=False, threads=False)
            if getattr(df.columns, "nlevels", 1) > 1:
                df.columns = df.columns.get_level_values(0)
            df = df.dropna(subset=["Close"])
            if len(df):
                out[s] = df
        except Exception:  # noqa: BLE001
            continue
    return out


def _under_at(df, day: str) -> float | None:
    try:
        import pandas as pd
        sub_ = df[df.index <= pd.Timestamp(day)]
        return float(sub_["Close"].iloc[-1]) if len(sub_) else None
    except Exception:  # noqa: BLE001
        return None


def thesis_types(rows: list[dict]) -> dict:
    """Closed theses by TYPE (owner, horizon, conviction): n, wins, average R (where a first stop was known),
    total P&L, share closed as invalidated. (pure)"""
    out: dict = {}
    for r in rows:
        oc = r.get("outcome") or {}
        if oc.get("pnl") is None:
            continue
        for dim, val in (("owner", r.get("owner")), ("horizon", r.get("horizon")), ("conviction", r.get("conviction"))):
            if not val:
                continue
            b = out.setdefault(dim, {}).setdefault(str(val), dict(n=0, wins=0, pnl=0.0, rs=[], invalidated=0))
            b["n"] += 1
            b["wins"] += oc["pnl"] > 0
            b["pnl"] += float(oc["pnl"])
            b["invalidated"] += bool(oc.get("invalidated"))
            if oc.get("r") is not None:
                b["rs"].append(float(oc["r"]))
    for dim in out.values():
        for b in dim.values():
            rs = b.pop("rs")
            b["avgR"] = round(sum(rs) / len(rs), 2) if rs else None
            b["pnl"] = round(b["pnl"], 2)
            b["wins"] = int(b["wins"])
    return out


def update(state, today=None, log=print, pan=None) -> dict:
    """Every evening (grading.nightly): grade the line of every closed thesis whose horizon is over, then the record by type
    of thesis and by who set the line -> .state/learned/theses.json."""
    graded = 0
    pan = dict(pan or {})
    try:
        todo = sorted({underlying(r["key"]) for r in _read(state)["closed"]
                       if not (r.get("outcome") or {}).get("line") and r.get("closedAt")} - set(pan))
        if todo:
            pan.update(_fetch_bars(todo))
    except Exception:  # noqa: BLE001
        pass
    with _locked(state):
        d = _read(state)
        for r in d["closed"]:
            if (r.get("outcome") or {}).get("line"):
                continue
            sym, day = underlying(r["key"]), str(r.get("closedAt") or "")[:10]
            under = _under_at(pan[sym], day) if (" " in r["key"] and sym in pan) else None
            g = grade_line(r, _bars_after(pan, sym, day), under)
            if g:
                r["outcome"]["line"] = g
                graded += 1
        if graded:
            _write(state, d)
        rows = list(d["closed"])
    lines: dict = {}
    for r in rows:
        g = (r.get("outcome") or {}).get("line")
        if not g:
            continue
        b = lines.setdefault(g["basis"], dict(n=0, right=0, tooTight=0, flat=0, after=[]))
        b["n"] += 1
        b[g["grade"]] += 1
        b["after"].append(g["after"])
    for b in lines.values():
        a = b.pop("after")
        b["avgAfter"] = round(sum(a) / len(a), 4) if a else None
    out = dict(at=str(today or datetime.now(ET).date()), closed=len(rows), types=thesis_types(rows), lines=lines,
               yardstick=f"line: {LINE_HORIZON} sessions after an exit at the line; right = closed lower, tooTight = "
                         f"+{RECOVER:.0%} or back to cost")
    try:
        p = Path(state) / "learned"
        p.mkdir(parents=True, exist_ok=True)
        (p / "theses.json").write_text(json.dumps(out, indent=1))
    except Exception:  # noqa: BLE001
        pass
    log(f"theses: {len(rows)} closed, {graded} line(s) graded")
    return dict(closed=len(rows), graded=graded, doc=out)


def record_block(state) -> str | None:
    """'WHAT CLOSED THESES SAY' for the deciding prompts: thesis types with TYPE_MIN+ closed, and how the lines did."""
    try:
        d = json.loads((Path(state) / "learned" / "theses.json").read_text())
    except Exception:  # noqa: BLE001
        return None
    out = []
    for dim, title in (("owner", "by owner"), ("horizon", "by horizon"), ("conviction", "by conviction")):
        bits = [f"{k}: {b['wins']}/{b['n']} won" + (f", avg {b['avgR']:+.2f}R" if b.get("avgR") is not None else "")
                + f", ${b['pnl']:+,.0f}" for k, b in sorted((d.get("types") or {}).get(dim, {}).items(),
                                                           key=lambda kv: -kv[1]["n"]) if b["n"] >= TYPE_MIN]
        if bits:
            out.append(f"- {title}: " + "; ".join(bits[:6]))
    for basis, b in sorted((d.get("lines") or {}).items(), key=lambda kv: -kv[1]["n"]):
        if b["n"] >= TYPE_MIN:
            out.append(f"- exit lines set by '{basis}': {b['right']}/{b['n']} right (it kept falling), "
                       f"{b['tooTight']}/{b['n']} too tight (it came back)"
                       + (f", avg {b['avgAfter']:+.1%} after 10 sessions" if b.get("avgAfter") is not None else ""))
    if not out:
        return None
    return ("WHAT CLOSED THESES SAY (real positions, by the kind of thesis that owned them; and whether the line that "
            "ended a position was right):\n" + "\n".join(out)
            + "\nUse it: a high conviction that has not won more than a normal one says nothing. A source whose lines are "
              "mostly too tight should set them wider.")


def doc(state) -> dict:
    """Everything on record, for the command line."""
    d = _read(state)
    rows = sorted(d["theses"].values(), key=lambda r: (STATUSES.index(r.get("status", "planned")), r["key"]))
    return dict(at=_now(), market=d.get("market"),
                theses=[{k: r.get(k) for k in ("key", "status", "owner", "why", "horizon", "invalidation", "plan",
                                               "doNot", "conviction", "openedAt", "updatedAt", "lastTouch", "log",
                                               "locks", "avg", "qty", "last")} for r in rows],
                closed=[{k: r.get(k) for k in ("key", "owner", "why", "horizon", "conviction", "openedAt", "closedAt",
                                               "outcome", "lastTouch")} for r in d["closed"][-30:]],
                missing=missing(state))
