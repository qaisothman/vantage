"""One decider for every role that judges a real-money order.

The same order can be judged by the review (ok | fix | check | skip + adjust), the desk (take | wait | drop), the last check
(ok | no) and the team. Separate prompts and answer formats for the same decision make the roles drift apart, and none of
those formats writes the position's thesis.

`decide(role, subject, facts)` is one call with one answer schema for every role:

    {"verdict": "take | fix | wait | skip", "confidence": 0.0-1.0, "why": "...",
     "adjust": {"limit", "qty_factor", "tif", "wait_until", "drop_first_step"} | null,
     "thesisUpdate": {"why", "invalid_below", "invalid_above", "do_not": [...], "note"} | null}

(a role that decides several ideas at once, the desk, gets {"decisions": [{"id": …, the same fields}]}.)
The role's own brief (ai.REVIEW_SYSTEM, desk.DESK, autojudge.SYSTEM) carries its judgement; the answer format and the verdict
words are the same for all. `to_review`, `to_desk` and `to_door` translate back.

MODES (AIConfig.decide_mode):
  off      nothing
  shadow   the role's own path decides. Each fresh decision is queued with the facts it saw (.state/decide/queue.jsonl, no
           delay for the order), and `decide shadow` (a subprocess of the watcher, capped at AIConfig.decide_shadow_day_usd a
           day) asks the one decider the same question. Both answers are logged (.state/decide/shadow.jsonl), and the new one
           is recorded as role 'decide:<role>' in the decisions log, so it is graded against SPY like every other call.
           `decide report` = agreement and cost per decision.
  on       the roles in AIConfig.decide_roles take their verdict from decide() (thesis updates applied). Code never switches
           this on: only the owner does.

A desk decision is reviewed again only when something changed: `moved()` = material news on the name since, or the price is
MOVED_PCT away from where it was decided.
"""
from __future__ import annotations

import fcntl
import json
import time as _time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .store import ET

VERDICTS = ("take", "fix", "wait", "skip")
ROLES = ("review", "desk", "autojudge")
MOVED_PCT = 0.03
QUEUE_MAX = 120
QUEUE_MAX_AGE_H = 6              # an older shadow question is dropped: the facts have changed
FACTS_MAX = 60000

CORE = """You are THE DECIDER of the owner's trading system (Vantage, real IBKR money). One mind judges every order;
WHO DECIDES in the rules below says which of them still need the owner's tap. The role brief says in which seat you sit
now and what that seat watches for. The brief has its own answer format and verdict words: ignore them. Answer in THE ONE
SCHEMA, with ONLY this JSON:

{"verdict": "take | fix | wait | skip",
 "confidence": 0.0-1.0,
 "why": "one or two plain sentences the owner will read, with the numbers that decided it",
 "adjust": {"limit": 0.0, "qty_factor": 1.0, "tif": "DAY|GTC", "wait_until": "YYYY-MM-DD or HH:MM",
            "drop_first_step": false} or null,
 "thesisUpdate": {"why": "...", "invalid_below": 0.0, "invalid_above": 0.0, "do_not": ["add|average_down|sell"],
                  "note": "..."} or null}

The verdicts mean the same in every seat:
  take  go ahead exactly as proposed.
  fix   go ahead WITH your change — `adjust` is required and concrete (a level you'd own it at, a smaller size, GTC).
        Never a soft no.
  wait  not now, look again — `adjust.wait_until` is required (a date, or a time today). The idea stays alive.
  skip  no — with a concrete reason. The system's own buy is withdrawn; a sale, a stop or an
        order the owner asked for stays and waits for their tap.
confidence: how sure you are of THIS verdict (0.5 = a coin flip, 0.9 = you'd be surprised to be wrong). It is graded
against what happens next, so don't inflate it.
thesisUpdate: only when this decision changes WHY the position is owned, the line that makes it wrong, or a do-not
for the other roles; otherwise null. Facts may carry `thesis` (the shared record) — stay consistent with it or
change it here and say why.
When the facts list SEVERAL ideas (each with an id), answer {"decisions": [{"id": "...", ...the fields above...}],
"summary": "two short lines"} with one entry per idea.
"""


# ---------------------------------------------------------------- prompt + call
def brief_for(role: str) -> str:
    """The role's own brief, as the code has it today (one source: the role modules)."""
    if role == "review":
        from .ai import REVIEW_SYSTEM
        return REVIEW_SYSTEM
    if role == "autojudge":
        from .autojudge import SYSTEM
        return SYSTEM
    if role == "desk":
        from .desk import DESK
        return DESK
    raise ValueError(f"unknown role {role}")


def system(role: str) -> str:
    return CORE + f"\nYOUR SEAT NOW: {role}.\nROLE BRIEF:\n" + brief_for(role)


def _conf(x) -> float | None:
    if isinstance(x, str):
        x = {"low": 0.4, "medium": 0.6, "normal": 0.6, "high": 0.85}.get(x.lower().strip(), x)
    try:
        return round(min(1.0, max(0.0, float(x))), 2)
    except (TypeError, ValueError):
        return None


# the words of the roles' own formats
_OLD = {"ok": "take", "yes": "take", "check": "wait", "drop": "skip", "no": "skip", "pass": "skip"}


def clean(d: dict | None) -> dict:
    """One decision in the one schema, whatever came back. An unreadable answer is a `wait` (never a silent take)."""
    d = d if isinstance(d, dict) else {}
    v = str(d.get("verdict") or d.get("action") or "").lower().strip()
    v = _OLD.get(v, v)
    adj = {k: x for k, x in (d.get("adjust") or {}).items() if x not in (None, "", 0, 0.0, False)} \
        if isinstance(d.get("adjust"), dict) else {}
    if adj.get("qty_factor") in (1, 1.0):
        adj.pop("qty_factor")
    if v not in VERDICTS:
        v = "wait"
        why = "the decider's answer could not be read — look again"
    else:
        why = str(d.get("why") or d.get("note") or "").strip()[:600]
    if v == "fix" and not adj:
        v = "take" if not d.get("why") else "wait"       # a fix without a change is not a fix
    tu = d.get("thesisUpdate") if isinstance(d.get("thesisUpdate"), dict) else None
    if tu:
        tu = {k: x for k, x in tu.items() if x not in (None, "", [], 0, 0.0)} or None
    out = dict(verdict=v, confidence=_conf(d.get("confidence")), why=why, adjust=adj or None, thesisUpdate=tu)
    if d.get("id") is not None:
        out["id"] = str(d["id"])
    return out


def decide(cfg, role: str, subject: str, facts, post=None, searches: int = 0, model: str | None = None,
           max_tokens: int = 3000) -> dict:
    """One decision call. facts = the text / dict the role saw. -> {decisions: [clean…], summary, usd, text}.
    Raises what ai.call raises (AIOff, API errors) — the caller decides what an unreachable Claude means."""
    from . import ai
    user = facts if isinstance(facts, str) else json.dumps(facts, default=str)
    model = model or (getattr(cfg.ai, "order_model", None) if role == "review" else None) or cfg.ai.review_model
    r = ai.call(cfg, f"decide_{role}", model, system(role), user[:FACTS_MAX], searches=searches, max_tokens=max_tokens,
                post=post)
    d = None
    try:
        d = ai.parse_json(r.get("text") or "", want=dict)
    except Exception:  # noqa: BLE001
        d = None
    d = d if isinstance(d, dict) else {}
    if isinstance(d.get("decisions"), list):
        decs = [clean(x) for x in d["decisions"] if isinstance(x, dict)]
    else:
        decs = [clean(d)]
    return dict(role=role, subject=subject, decisions=decs, summary=str(d.get("summary") or "")[:400],
                usd=round(r.get("usd") or 0.0, 4), text=r.get("text") or "", sources=r.get("sources") or [])


def one(cfg, role: str, subject: str, facts, **kw) -> dict:
    """decide() for a single subject -> the one decision (+ usd, sources)."""
    r = decide(cfg, role, subject, facts, **kw)
    d = dict(r["decisions"][0]) if r["decisions"] else clean(None)
    d.update(usd=r["usd"], sources=r.get("sources") or [])
    return d


# ---------------------------------------------------------------- the roles' words <-> the one schema
def from_old(role: str, verdict, adjust: dict | None = None) -> str:
    """A role's own verdict in the one vocabulary (for the shadow comparison)."""
    v = str(verdict if not isinstance(verdict, bool) else ("ok" if verdict else "no")).lower()
    if role == "review":
        if v == "fix" and (adjust or {}).get("wait_until"):
            return "wait"
        return {"ok": "take", "fix": "fix", "check": "wait", "skip": "skip"}.get(v, "wait")
    if role == "desk":
        return {"take": "take", "wait": "wait", "drop": "skip"}.get(v, "wait")
    return "take" if v in ("ok", "true", "take") else "skip"


def go(verdict: str) -> bool:
    """Direction: does the order go ahead (take / fix) or not (wait / skip)?"""
    return verdict in ("take", "fix")


def to_review(d: dict, now_et: datetime | None = None) -> tuple[str, dict, str]:
    """-> (ok | fix | skip, adjust, note) for ai.act_on_review. wait = a fix with wait_until (default: 2 days)."""
    adj = dict(d.get("adjust") or {})
    v = d["verdict"]
    if v == "wait":
        w = str(adj.get("wait_until") or "")
        if len(w) < 10:                                   # a time today, or nothing: the review path waits in days
            adj["wait_until"] = ((now_et or datetime.now(ET)).date() + timedelta(days=1)).isoformat()
        return "fix", {"wait_until": adj["wait_until"]}, d.get("why") or ""
    if v == "fix":
        adj.pop("wait_until", None)
        return "fix", adj, d.get("why") or ""
    return ("ok" if v == "take" else "skip"), {}, d.get("why") or ""


def to_desk(d: dict) -> dict:
    """-> one desk decision {id, action take | wait | drop, limit, qty_factor, tif, until, why}."""
    adj = d.get("adjust") or {}
    v = d["verdict"]
    out = dict(id=d.get("id"), why=d.get("why") or "",
               action={"take": "take", "fix": "take", "wait": "wait", "skip": "drop"}[v])
    if v == "fix":
        out.update({k: adj[k] for k in ("limit", "qty_factor", "tif") if k in adj})
    if v == "wait":
        out["until"] = adj.get("wait_until")
    return out


def to_door(d: dict) -> tuple[bool, str]:
    """-> (ok, why) for the last check: only a clean `take` places an automatic order."""
    return d["verdict"] == "take", d.get("why") or ("ok" if d["verdict"] == "take" else "Claude said no")


def apply_thesis(state, key: str, role: str, d: dict) -> dict | None:
    """A decision's thesisUpdate -> the shared mind (mode 'on' only). Fields the owner set are kept (mind.upsert)."""
    tu = d.get("thesisUpdate")
    if not tu:
        return None
    try:
        from . import mind
        if mind.get(state, key) is None:
            return None
        f: dict = {}
        if tu.get("why"):
            f["why"] = tu["why"]
        if tu.get("invalid_below") or tu.get("invalid_above"):
            f["invalidation"] = {"below": tu.get("invalid_below"), "above": tu.get("invalid_above"),
                                 "basis": f"claude ({role})"}
        if tu.get("do_not") is not None:
            who = f"claude ({role})"
            cur = (mind.get(state, key) or {}).get("doNot") or []
            f["doNot"] = [x for x in cur if x.get("by") != who] + [{"text": str(x)} for x in tu.get("do_not") or []]
        return mind.upsert(state, key, f"claude ({role})", action=f"{role}: {d['verdict']}",
                           note=str(tu.get("note") or d.get("why") or "")[:240], **f)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- desk decisions: look again only when it moved
def _stream_last(state, sym: str) -> float | None:
    try:
        q = json.loads((Path(state) / "stream" / "quotes.json").read_text())
        if _time.time() - float(q.get("ts") or 0) > 300:
            return None
        return float(((q.get("quotes") or {}).get(str(sym).upper()) or {}).get("last") or 0) or None
    except Exception:  # noqa: BLE001
        return None


def price_now(state, intent: dict) -> float | None:
    return _stream_last(state, intent.get("symbol"))


def moved(state, entry: dict, intent: dict) -> str | None:
    """Has anything changed since a desk decision? -> the reason to look again, else None (no network)."""
    sym = str(intent.get("symbol", "")).upper()
    try:
        from .newsmind import stale_since
        s = stale_since(Path(state), sym)
        if s and s > str(entry.get("at", "")):
            return "material news since the desk decided"
    except Exception:  # noqa: BLE001
        pass
    px0 = entry.get("px")
    last = _stream_last(state, sym)
    try:
        if px0 and last and abs(last / float(px0) - 1) >= MOVED_PCT:
            return f"price moved {last / float(px0) - 1:+.1%} since the desk decided ({float(px0):g} -> {last:g})"
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    return None


# ---------------------------------------------------------------- shadow: queue -> run -> log -> report
def mode(cfg, role: str | None = None) -> str:
    """off | shadow | on. With a role: 'on' only for the seats in AIConfig.decide_roles; the other roles keep their
    own paths."""
    ai_ = getattr(cfg, "ai", None)
    m = str(getattr(ai_, "decide_mode", "shadow") or "off").lower()
    m = m if m in ("off", "shadow", "on") else "off"
    if m == "on" and role is not None:
        roles = getattr(ai_, "decide_roles", None)
        if roles is not None and role not in roles:
            return "off"
    return m


def _dir(state) -> Path:
    p = Path(state) / "decide"
    p.mkdir(parents=True, exist_ok=True)
    return p


@contextmanager
def _locked(state):
    with open(_dir(state) / "queue.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _read_lines(p: Path) -> list[dict]:
    out = []
    try:
        for ln in p.read_text().splitlines():
            try:
                out.append(json.loads(ln))
            except ValueError:
                continue
    except Exception:  # noqa: BLE001
        pass
    return out


def queue_shadow(cfg, role: str, subject: str, facts, old: dict, refs=None, searches: int = 0,
                 model: str | None = None, now: datetime | None = None):
    """Called by the role's own path right after it decided (shadow mode only). Costs nothing and never raises: the question
    waits for the shadow runner. old = the role's own answer {verdict, adjust?, why?, usd?} or, for the desk,
    {decisions: {id: action}, usd}."""
    try:
        if mode(cfg) != "shadow":
            return
        state = cfg.state_path
        text = facts if isinstance(facts, str) else json.dumps(facts, default=str)
        row = dict(at=(now or datetime.now(timezone.utc)).isoformat(timespec="seconds"), role=role,
                   subject=str(subject or "")[:40], refs=list(refs or [])[:20], searches=int(searches or 0),
                   model=model, old=old, facts=text[:FACTS_MAX])
        with _locked(state):
            p = _dir(state) / "queue.jsonl"
            rows = _read_lines(p)[-(QUEUE_MAX - 1):] + [row]
            p.write_text("".join(json.dumps(r, default=str) + "\n" for r in rows))
    except Exception:  # noqa: BLE001 — the shadow never touches the real decision
        pass


def queued(state) -> int:
    return len(_read_lines(_dir(state) / "queue.jsonl"))


def _spent_today(state, now: datetime) -> float:
    day = now.astimezone(ET).date().isoformat()
    return sum(float(r.get("usdNew") or 0) for r in _read_lines(_dir(state) / "shadow.jsonl")
               if str(r.get("day")) == day)


def _compare(role: str, old: dict, res: dict) -> list[dict]:
    """The role's decisions next to the one decider's -> one row for each decided thing."""
    rows = []
    if role == "desk":
        new = {str(d.get("id")): d for d in res["decisions"]}
        for pid, act in (old.get("decisions") or {}).items():
            o = from_old("desk", act)
            n = new.get(str(pid))
            rows.append(dict(ref=str(pid), old=o, new=n["verdict"] if n else None,
                             confidence=n.get("confidence") if n else None, why=(n or {}).get("why")))
    else:
        o = from_old(role, old.get("verdict"), old.get("adjust"))
        n = res["decisions"][0] if res["decisions"] else None
        rows.append(dict(ref=None, old=o, new=n["verdict"] if n else None,
                         confidence=n.get("confidence") if n else None, why=(n or {}).get("why"),
                         thesisUpdate=bool((n or {}).get("thesisUpdate"))))
    for r in rows:
        r["agree"] = r["new"] is not None and r["old"] == r["new"]
        r["sameWay"] = r["new"] is not None and go(r["old"]) == go(r["new"])
    return rows


def run_shadow(cfg, post=None, log=print, now: datetime | None = None, limit: int = 12) -> dict:
    """Ask the one decider the questions the roles already answered. Stops at the day's shadow budget; questions
    older than QUEUE_MAX_AGE_H are dropped unanswered. Never acts on anything."""
    state = cfg.state_path
    now = now or datetime.now(timezone.utc)
    cap = float(getattr(cfg.ai, "decide_shadow_day_usd", 1.0) or 0)
    with _locked(state):
        p = _dir(state) / "queue.jsonl"
        rows = _read_lines(p)
        p.write_text("")
    out = dict(ran=0, dropped=0, left=0, usd=0.0)
    spent = _spent_today(state, now)
    keep = []
    for i, q in enumerate(rows):
        try:
            age_h = (now - datetime.fromisoformat(q["at"])).total_seconds() / 3600
        except Exception:  # noqa: BLE001
            age_h = 99
        if age_h > QUEUE_MAX_AGE_H:
            out["dropped"] += 1
            continue
        if out["ran"] >= limit or spent >= cap:
            keep.append(q)
            continue
        role = q.get("role")
        try:
            res = decide(cfg, role, q.get("subject"), q.get("facts") or "", post=post,
                         searches=int(q.get("searches") or 0), model=q.get("model"))
        except Exception as e:  # noqa: BLE001 — Claude unreachable: keep the rest for the next run
            log(f"decide shadow {role} {q.get('subject')}: {str(e)[:120]}")
            keep += rows[i:]
            break
        spent += res["usd"]
        out["ran"] += 1
        out["usd"] += res["usd"]
        old = q.get("old") or {}
        cmp_ = _compare(role, old, res)
        n = max(1, len(cmp_))
        line = dict(at=now.astimezone(ET).isoformat(timespec="seconds"), day=now.astimezone(ET).date().isoformat(),
                    askedAt=q.get("at"), role=role, subject=q.get("subject"), refs=q.get("refs"), rows=cmp_,
                    usdOld=round(float(old.get("usd") or 0), 4), usdNew=res["usd"], n=n, summary=res.get("summary"))
        with open(_dir(state) / "shadow.jsonl", "a") as f:
            f.write(json.dumps(line, default=str) + "\n")
        try:                                              # graded like every other call (grading.grade_claude byRole)
            from .decisions import record
            for r in cmp_:
                if r.get("new"):
                    record(state, f"decide:{role}", q.get("subject") if role != "desk" else None, r["new"],
                           str(r.get("why") or "")[:300], refs=[r["ref"]] if r.get("ref") else q.get("refs"),
                           usd=res["usd"] / n, conf=r.get("confidence"))
        except Exception:  # noqa: BLE001
            pass
        log(f"decide shadow {role} {q.get('subject')}: " + ", ".join(
            f"{r['old']}->{r['new']}{'' if r['agree'] else ' ≠'}" for r in cmp_) + f" ${res['usd']:.3f}")
    if keep:
        with _locked(state):
            p = _dir(state) / "queue.jsonl"
            rows2 = keep + _read_lines(p)
            p.write_text("".join(json.dumps(r, default=str) + "\n" for r in rows2[-QUEUE_MAX:]))
    out["left"] = len(keep)
    out["usd"] = round(out["usd"], 4)
    return out


def ready(cfg, now: datetime | None = None) -> bool:
    """Should the watcher start a shadow run? Questions waiting, shadow mode, budget left."""
    try:
        if mode(cfg) != "shadow" or not queued(cfg.state_path):
            return False
        now = now or datetime.now(timezone.utc)
        return _spent_today(cfg.state_path, now) < float(getattr(cfg.ai, "decide_shadow_day_usd", 1.0) or 0)
    except Exception:  # noqa: BLE001
        return False


def report(state, days: int = 7, now: datetime | None = None) -> dict:
    """Per role: decisions compared, exact agreement, same-direction agreement, cost per decision on both paths, and every
    disagreement (newest first)."""
    now = now or datetime.now(timezone.utc)
    cut = (now.astimezone(ET).date() - timedelta(days=days)).isoformat()
    lines = [r for r in _read_lines(_dir(state) / "shadow.jsonl") if str(r.get("day", "")) >= cut]
    roles: dict = {}
    diffs = []
    for ln in lines:
        b = roles.setdefault(ln["role"], dict(calls=0, n=0, agree=0, sameWay=0, unread=0, usdOld=0.0, usdNew=0.0,
                                              goToNoGo=0, noGoToGo=0, thesisUpdates=0))
        b["calls"] += 1
        b["usdOld"] += float(ln.get("usdOld") or 0)
        b["usdNew"] += float(ln.get("usdNew") or 0)
        for r in ln.get("rows") or []:
            b["n"] += 1
            if r.get("new") is None:
                b["unread"] += 1
                continue
            b["agree"] += bool(r.get("agree"))
            b["sameWay"] += bool(r.get("sameWay"))
            b["thesisUpdates"] += bool(r.get("thesisUpdate"))
            if not r.get("sameWay"):
                b["goToNoGo" if go(r["old"]) else "noGoToGo"] += 1
            if not r.get("agree"):
                diffs.append(dict(at=ln.get("at"), role=ln["role"], subject=ln.get("subject"), ref=r.get("ref"),
                                  old=r["old"], new=r["new"], confidence=r.get("confidence"),
                                  why=str(r.get("why") or "")[:220]))
    for b in roles.values():
        n = max(1, b["n"] - b["unread"])
        b["agreePct"] = round(100 * b["agree"] / n, 1)
        b["sameWayPct"] = round(100 * b["sameWay"] / n, 1)
        b["usdOldPer"] = round(b["usdOld"] / max(1, b["n"]), 4)
        b["usdNewPer"] = round(b["usdNew"] / max(1, b["n"]), 4)
        b["usdOld"], b["usdNew"] = round(b["usdOld"], 3), round(b["usdNew"], 3)
    graded = None
    try:                                                  # how the shadow decider's calls did next to the roles'
        ev = json.loads((Path(state) / "evidence" / "doc.json").read_text())
        by = ((ev.get("claude") or {}).get("byRole")) or {}
        graded = {k: v for k, v in by.items() if k in ROLES or str(k).startswith("decide:")} or None
    except Exception:  # noqa: BLE001
        pass
    tot = sum(b["n"] - b["unread"] for b in roles.values())
    return dict(days=days, since=cut, decisions=tot, roles=roles, disagreements=diffs[::-1][:40], graded=graded,
                queued=queued(state),
                headline=("no shadow decisions yet" if not tot else
                          f"{tot} decisions compared: " + "; ".join(
                              f"{k} {b['agreePct']:.0f}% same verdict, {b['sameWayPct']:.0f}% same direction, "
                              f"${b['usdOldPer']:.3f} -> ${b['usdNewPer']:.3f} each" for k, b in sorted(roles.items()))))


def report_text(rep: dict) -> str:
    out = [f"One decider — shadow report, last {rep['days']} days (since {rep['since']})", rep["headline"]]
    for k, b in sorted(rep["roles"].items()):
        out.append(f"  {k:<10} {b['n']:>3} decisions in {b['calls']} calls · same verdict {b['agreePct']}% · same "
                   f"direction {b['sameWayPct']}% · go->no-go {b['goToNoGo']}, no-go->go {b['noGoToGo']} · "
                   f"unreadable {b['unread']} · thesis updates {b['thesisUpdates']} · cost ${b['usdOld']} -> "
                   f"${b['usdNew']} (${b['usdOldPer']} -> ${b['usdNewPer']} per decision)")
    if rep.get("graded"):
        out.append("  graded vs SPY (10 sessions): " + json.dumps(rep["graded"], default=str)[:600])
    if rep["disagreements"]:
        out.append("  disagreements (newest first):")
        for d in rep["disagreements"][:20]:
            out.append(f"    {str(d['at'])[5:16]} {d['role']:<9} {d.get('subject') or d.get('ref') or '':<8} "
                       f"{d['old']} -> {d['new']} ({d.get('confidence')}): {d['why']}")
    out.append(f"  {rep['queued']} question(s) waiting for the shadow runner")
    return "\n".join(out)
