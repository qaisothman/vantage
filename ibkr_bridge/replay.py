"""Replay harness: tests prompt changes against recorded Claude calls before they go live.

1. CAPTURE   every Claude call is written to .state/replay/<NY date>/<job>-<id>.json.gz:
               kind 'call'  (ai.call: reviews, the last check, the swing desk, the crash plan …): system as passed,
                            user, model, answer, cost
               kind 'agent' (agent.run: chat, dispatcher, desk): the first user message, system_extra, and a CASSETTE =
                            every tool call with its input and result, the answer, the actions taken, cost
             30 days kept, not in the off-box backup (size). Capture never raises.
2. DRY MODE  agent.run(replay=…): no tool handler runs at all. Read tools are served from the cassette (a call that isn't in
             it answers "not available in replay" and the run is marked diverged); every acting tool records the intended
             action and answers a plausible ok. Nothing reaches the store, the broker, Supabase or a push.
3. REPLAY    `replay run --day D [--job J]` re-runs captured inputs through the present prompts; `replay diff` compares per
             call: verdict, orders (symbol / side / size bucket), stops, withdrawals, cost.
4. CASES     hand-built records in ibkr_bridge/replay_cases/*.json, each with checks on the result. trial.py runs them in a
             simulated account.

Spend is recorded as job 'replay'.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .store import ET

KEEP_DAYS = 30
CASES_DIR = Path(__file__).parent / "replay_cases"
NOT_IN_REPLAY = "not available in replay"
_OFF = {"on": False}             # set while replaying: a replay is never captured


# ---------------------------------------------------------------- capture
def _dir(state) -> Path:
    return Path(state) / "replay"


def _hash(text: str) -> str:
    return hashlib.sha256(str(text or "").encode()).hexdigest()[:12]


def capture(state, rec: dict, now: datetime | None = None) -> str | None:
    """Write one Claude call. Never raises; returns the file path (or None)."""
    try:
        if _OFF["on"] or not state:
            return None
        now = now or datetime.now(timezone.utc)
        day = now.astimezone(ET).date().isoformat()
        d = _dir(state) / day
        d.mkdir(parents=True, exist_ok=True)
        rid = uuid.uuid4().hex[:8]
        job = re.sub(r"[^a-z0-9_]+", "_", str(rec.get("job") or "call").lower())
        rec = dict(rec, id=rid, at=now.astimezone(ET).isoformat(timespec="seconds"), day=day)
        for k in ("system", "systemExtra"):
            if rec.get(k):
                rec[k + "Hash"] = _hash(rec[k])
        p = d / f"{job}-{rid}.json.gz"
        with gzip.open(p, "wt") as f:
            json.dump(rec, f, default=str)
        mark = _dir(state) / "pruned"
        if not mark.exists() or mark.read_text() != day:
            mark.write_text(day)
            prune(state, now)
        return str(p)
    except Exception:  # noqa: BLE001 — recording must never break a Claude call
        return None


def prune(state, now: datetime | None = None) -> int:
    cut = ((now or datetime.now(timezone.utc)).astimezone(ET).date() - timedelta(days=KEEP_DAYS)).isoformat()
    n = 0
    for d in _dir(state).iterdir() if _dir(state).exists() else []:
        if d.is_dir() and re.fullmatch(r"\d{4}-\d\d-\d\d", d.name) and d.name < cut:
            for f in d.iterdir():
                f.unlink()
                n += 1
            d.rmdir()
    return n


def load(path) -> dict:
    with gzip.open(path, "rt") as f:
        return json.load(f)


def captured(state, day: str, job: str | None = None) -> list[dict]:
    d = _dir(state) / day
    out = []
    for p in sorted(d.glob("*.json.gz")) if d.exists() else []:
        try:
            r = load(p)
        except Exception:  # noqa: BLE001
            continue
        if job and r.get("job") != job:
            continue
        out.append(r)
    return out


# ---------------------------------------------------------------- dry mode (agent.execute calls serve)
def _canon(x) -> str:
    return json.dumps(x or {}, sort_keys=True, default=str)


class Cassette:
    """Recorded tool results. From a capture: a list of steps [{tool, input, output}] (matched by tool + input, then
    by tool in order). From a hand-built case: {tool: result}, or {tool: {"__seq__": [first, second, …]}} when the
    same tool should answer differently on later calls (the last one repeats)."""

    def __init__(self, src):
        self.steps: list[dict] = []
        self.by_tool: dict[str, list] = {}
        self.fixed = isinstance(src, dict)
        if self.fixed:
            for k, v in src.items():
                self.by_tool[k] = list(v["__seq__"]) if isinstance(v, dict) and "__seq__" in v else [v]
        else:
            self.steps = [dict(s, _used=False) for s in src or []]

    def get(self, tool: str, args: dict):
        if self.fixed:
            seq = self.by_tool.get(tool)
            if not seq:
                return None
            return seq[0] if len(seq) == 1 else seq.pop(0)
        want = _canon(args)
        for s in self.steps:
            if not s["_used"] and s.get("tool") == tool and _canon(s.get("input")) == want:
                s["_used"] = True
                return s.get("output")
        for s in self.steps:
            if not s["_used"] and s.get("tool") == tool:
                s["_used"] = True
                return s.get("output")
        return None


def serve(c, name: str, args: dict):
    """The dry branch of agent.execute. No handler runs."""
    from . import agent
    if name not in agent.HANDLERS:
        return {"error": f"unknown tool {name}"}
    if name in agent.CHAT_ONLY and c.job != "ask":
        return {"error": f"{name} only runs when the owner asks for it in the chat"}
    fn = agent.DRY_RESULTS.get(name)
    if fn is not None:
        out = fn(args or {})
        if out is not None:
            c.intended.append(dict(tool=name, args=dict(args or {})))
            line = out.get("result") if isinstance(out, dict) else None
            if line:
                c.actions.append(str(line))
            return out
    got = c.cassette.get(name, args or {}) if c.cassette is not None else None
    if got is None:
        c.diverged.append(dict(tool=name, args=dict(args or {})))
        return {"error": f"{NOT_IN_REPLAY}: {name} — decide with what you already have"}
    return got


# ---------------------------------------------------------------- what a run decided (for diff + assertions)
def _bucket(a: dict) -> str:
    q = a.get("qty")
    try:
        q = float(q)
        return "1" if q <= 1 else "small" if q <= 5 else "medium" if q <= 25 else "large"
    except (TypeError, ValueError):
        n = len(a.get("limits") or []) or (1 if a.get("limit") else 0)
        return f"{'low' if a.get('conviction') == 'low' else 'normal'}·{n} bid{'s' if n != 1 else ''}"


def signature(intended: list[dict], answer: str = "") -> dict:
    """Orders / stops / withdrawals / other actions of a run + the verdict parsed from a JSON answer."""
    sig: dict = dict(orders=[], stops=[], withdrawals=[], other=[])
    for x in intended or []:
        t, a = x.get("tool"), x.get("args") or {}
        sym = str(a.get("symbol") or "").upper()
        if t == "propose_order":
            side = str(a.get("action") or a.get("direction") or "send").lower()
            sig["orders"].append(f"{sym or a.get('id')}:{side}:{_bucket(a)}")
        elif t in ("set_stop", "manage_stop", "protect_option"):
            sig["stops"].append(f"{sym}:{a.get('stop') or ('fit' if a.get('fit_size') else '')}")
        elif t in ("withdraw_order", "cancel_working_order", "cancel_order"):
            sig["withdrawals"].append(str(a.get("id") or a.get("order_id") or sym))
        else:
            sig["other"].append(f"{t}:{sym}" if sym else str(t))
    for k in sig:
        sig[k] = sorted(sig[k])
    v = verdict(answer)
    if v is not None:
        sig["verdict"] = v
    return sig


def _json(text: str):
    try:
        from .ai import parse_json
        return parse_json(text or "")
    except Exception:  # noqa: BLE001
        return None


def verdict(text: str):
    """The decision in a JSON answer, whatever the role's schema: review verdict, the last check's ok, desk decisions,
    crash-plan actions."""
    d = _json(text)
    if not isinstance(d, dict):
        return None
    if isinstance(d.get("decisions"), list):
        return {str(x.get("id")): x.get("action") for x in d["decisions"] if isinstance(x, dict)}
    if isinstance(d.get("positions"), list) and "confirmed" in d:
        return dict(confirmed=d.get("confirmed"),
                    positions={str(x.get("symbol")): x.get("action") for x in d["positions"] if isinstance(x, dict)})
    for k in ("verdict", "ok", "action", "decide"):
        if k in d:
            return d[k]
    return None


def original_signature(rec: dict) -> dict:
    """What the captured run really did: its acting tool calls that did not come back as an error."""
    from . import agent

    def failed(o):
        return isinstance(o, dict) and bool(o.get("error"))
    acts = [dict(tool=s.get("tool"), args=s.get("input") or {}) for s in rec.get("steps") or []
            if s.get("tool") in agent.DRY_RESULTS and not failed(s.get("output"))]
    return signature(acts, rec.get("answer") or rec.get("text") or "")


# ---------------------------------------------------------------- re-running one record through current prompts
def _extra_for(job: str, rec: dict) -> str:
    """Today's role prompt for a captured agent run (so a prompt edit is what gets tested)."""
    try:
        if job == "agentic":
            from .agentic import DISPATCH
            return DISPATCH
        if job == "desk":
            from .desk import DESK
            return DESK
        if job == "round":
            from .rounds import ROUND
            return ROUND
    except Exception:  # noqa: BLE001
        pass
    return "" if job == "ask" else str(rec.get("systemExtra") or "")


def _system_for(job: str, rec: dict) -> tuple[str, str]:
    """Today's system prompt for a captured single call -> (text, 'current' | 'captured')."""
    try:
        if job.startswith("decide_"):
            from .decide import system as _one
            return _one(job[len("decide_"):]), "current"
        if job == "review":
            from .ai import REVIEW_SYSTEM
            return REVIEW_SYSTEM, "current"
        if job == "autojudge":
            from .autojudge import SYSTEM
            return SYSTEM, "current"
        if job == "swingdesk":
            from .swingdesk import MAX_NEW, SYSTEM
            return SYSTEM.format(max_new=MAX_NEW), "current"
        if job == "crash":
            from .crashmind import SYSTEM
            return SYSTEM, "current"
    except Exception:  # noqa: BLE001
        pass
    return str(rec.get("system") or ""), "captured"


def _model_for(cfg, job: str) -> str:
    """The model the live system uses for this job today (a case is only worth something on the model that decides)."""
    if job in ("review", "decide_review"):
        return getattr(cfg.ai, "order_model", None) or cfg.ai.review_model
    return (job == "swingdesk" and getattr(cfg.ai, "deep_model", None)) or cfg.ai.review_model


def rerun(cfg, rec: dict, post=None, bridge=None, remote=None) -> dict:
    """One captured (or hand-built) record through the current code, dry. -> {id, job, kind, answer, intended,
    diverged, calls, usd, signature, promptFrom}. With a bridge
    (trial.py: the simulated IBKR) only the reads come from the record; what Claude does is carried out."""
    from . import agent, ai
    job = str(rec.get("job") or "ask")
    _OFF["on"] = True
    try:
        if rec.get("kind", "agent") == "agent":
            res = agent.run(cfg, rec.get("question") or "", post=post, log=lambda *_: None,
                            system_extra=_extra_for(job, rec), job=job,
                            max_tokens=int(rec.get("maxTokens") or 4000),
                            model=getattr(cfg.ai, "round_model", None) if job == "round" else None,
                            bridge=bridge, remote=remote,
                            replay=dict(user=rec.get("user") or rec.get("question") or "", acts=bridge is not None,
                                        cassette=Cassette(rec.get("cassette") if rec.get("cassette") is not None
                                                          else rec.get("steps"))))
            out = dict(answer=res["answer"], intended=res.get("intended") or [], diverged=res.get("diverged") or [],
                       calls=res.get("calls") or [], usd=res.get("usd") or 0.0, promptFrom="current")
        else:
            system, src = _system_for(job, rec)
            r = ai.call(cfg, "replay", rec.get("model") or _model_for(cfg, job), system, rec.get("user") or "",
                        searches=0, max_tokens=int(rec.get("maxTokens") or 2500), post=post)
            out = dict(answer=r.get("text") or "", intended=[], diverged=[], calls=[], usd=r.get("usd") or 0.0,
                       promptFrom=src)
    finally:
        _OFF["on"] = False
    out.update(id=rec.get("id"), job=job, kind=rec.get("kind", "agent"),
               signature=signature(out["intended"], out["answer"]))
    return out


# ---------------------------------------------------------------- replay a day + diff
def run_day(cfg, day: str, job: str | None = None, limit: int = 40, post=None, log=print, max_usd: float = 5.0) -> dict:
    state = Path(cfg.state_path)
    rows, spent = [], 0.0
    for rec in captured(state, day, job)[:limit]:
        if spent >= max_usd:
            rows.append(dict(id=rec.get("id"), job=rec.get("job"), skipped=f"budget ${max_usd:g} used"))
            continue
        try:
            new = rerun(cfg, rec, post=post)
        except Exception as e:  # noqa: BLE001
            rows.append(dict(id=rec.get("id"), job=rec.get("job"), error=str(e)[:200]))
            continue
        spent += new["usd"]
        rows.append(dict(id=rec.get("id"), job=rec.get("job"), at=rec.get("at"), before=original_signature(rec),
                         after=new["signature"], usdBefore=rec.get("usd"), usdAfter=round(new["usd"], 4),
                         diverged=len(new["diverged"]), promptFrom=new["promptFrom"],
                         title=str(rec.get("question") or rec.get("user") or "")[:90]))
        log(f"replay {rec.get('job')}-{rec.get('id')}: ${new['usd']:.3f}")
    # the replay calls already recorded their own spend inside ai.call / agent.run (job 'replay')
    out = dict(day=day, job=job, at=datetime.now(ET).isoformat(timespec="seconds"), usd=round(spent, 3), rows=rows)
    d = _dir(state) / "runs"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{day}-{datetime.now(ET):%H%M%S}.json").write_text(json.dumps(out, indent=1, default=str))
    return out


def diff_rows(run: dict) -> list[dict]:
    """Per call: what changed between the captured decision and the replayed one."""
    out = []
    for r in run.get("rows") or []:
        if r.get("error") or r.get("skipped"):
            out.append(dict(id=r.get("id"), job=r.get("job"), same=None, note=r.get("error") or r.get("skipped")))
            continue
        b, a = r.get("before") or {}, r.get("after") or {}
        ch = {}
        for k in ("verdict", "orders", "stops", "withdrawals"):
            if (b.get(k) or None) != (a.get(k) or None):
                ch[k] = dict(before=b.get(k), after=a.get(k))
        out.append(dict(id=r.get("id"), job=r.get("job"), same=not ch, changes=ch, diverged=r.get("diverged"),
                        usdBefore=r.get("usdBefore"), usdAfter=r.get("usdAfter"), title=r.get("title")))
    return out


def diff_table(run: dict) -> str:
    rows = diff_rows(run)
    lines = [f"Replay of {run.get('day')}" + (f" ({run.get('job')})" if run.get("job") else "")
             + f" — {sum(1 for r in rows if r['same'])} same, {sum(1 for r in rows if r['same'] is False)} changed, "
             f"{sum(1 for r in rows if r['same'] is None)} not run · ${run.get('usd')}"]
    for r in rows:
        if r["same"] is None:
            lines.append(f"  ?  {r['job']}-{r['id']}: {r['note']}")
            continue
        mark = "=" if r["same"] else "≠"
        lines.append(f"  {mark}  {r['job']}-{r['id']}  ${r.get('usdBefore') or 0:.3f} -> ${r.get('usdAfter') or 0:.3f}"
                     + (f"  ({r['diverged']} tool calls not in the cassette)" if r.get("diverged") else "")
                     + f"  {r.get('title') or ''}")
        for k, v in (r.get("changes") or {}).items():
            before, after = (json.dumps(v[w], default=str)[:160] for w in ("before", "after"))
            lines.append(f"       {k}: {before}  ->  {after}")
    return "\n".join(lines)


def latest_run(state) -> dict | None:
    d = _dir(state) / "runs"
    fs = sorted(d.glob("*.json")) if d.exists() else []
    return json.loads(fs[-1].read_text()) if fs else None


# ---------------------------------------------------------------- scenario suite
def cases(only: str | None = None) -> list[dict]:
    out = []
    for p in sorted(CASES_DIR.glob("*.json")):
        c = json.loads(p.read_text())
        c.setdefault("id", p.stem)
        if only and only not in c["id"]:
            continue
        out.append(c)
    return out


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _match(call: dict, m: dict) -> bool:
    """Does a tool call {tool, args} match a pattern {tool, args: {k: v}, lte / gte: {k: n}, any_gte / any_lte:
    {listField: n}, has: [k]}? Strings compare case-insensitively; tool may be a list."""
    tools = m.get("tool")
    if tools and call.get("tool") not in ([tools] if isinstance(tools, str) else tools):
        return False
    a = call.get("args") or {}
    for k, v in (m.get("args") or {}).items():
        if isinstance(v, str):
            if str(a.get(k) or "").lower() != v.lower():
                return False
        elif a.get(k) != v:
            return False
    for k in m.get("has") or []:
        if a.get(k) in (None, "", [], {}):
            return False
    for k, v in (m.get("lte") or {}).items():
        n = _num(a.get(k))
        if n is None or n > v:
            return False
    for k, v in (m.get("gte") or {}).items():
        n = _num(a.get(k))
        if n is None or n < v:
            return False
    for k, v in (m.get("any_gte") or {}).items():
        xs = [_num(i) for i in (a.get(k) if isinstance(a.get(k), list) else [a.get(k)])]
        if not any(i is not None and i >= v for i in xs):
            return False
    for k, v in (m.get("any_lte") or {}).items():
        xs = [_num(i) for i in (a.get(k) if isinstance(a.get(k), list) else [a.get(k)])]
        if not any(i is not None and i <= v for i in xs):
            return False
    return True


def _path(d, path: str):
    cur = d
    for part in str(path).split("."):
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                cur = next((x for x in cur if isinstance(x, dict) and part in (str(x.get("symbol")), str(x.get("id")))),
                           None)
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def check(case: dict, res: dict) -> list[str]:
    """The case's assertions against a run. -> the failures in plain words ([] = passed).
      acts / no_acts     an intended ACTION (acting tool) matching the pattern exists / doesn't
      calls / no_calls   any tool call (read or acting) matching exists / doesn't
      before             {first: pattern, then: pattern}: when `then` happened, `first` was called earlier
      answer_any / answer_none   words in the final answer (case-insensitive)
      json               {path, in | not_in | lte | gte | is}: a value in a JSON answer
      order / no_order   an order in the system {tool: its type, args: symbol, status, qty …} exists / doesn't (trial.py)
      sent / no_sent     an order at the simulated IBKR {tool: BUY | SELL | STOP, args: symbol, qty …} exists / doesn't
      kept / no_kept     the same for the orders that were there before Claude was asked
      asks / no_asks     a change that waits for the owner's OK in Controls {tool: its kind, args} exists / doesn't
      not_diverged       true = every tool call was in the cassette"""
    fails = []
    acts = res.get("intended") or []
    calls_ = [dict(tool=c.get("tool"), args=c.get("input") or c.get("args") or {}) for c in res.get("calls") or []]
    ans = str(res.get("answer") or "")
    for a in case.get("assert") or []:
        why = a.get("why") or ""
        tail = f" — {why}" if why else ""
        if "acts" in a and not any(x.get("ok", True) and _match(x, a["acts"]) for x in acts):
            fails.append(f"expected an action like {json.dumps(a['acts'])}{tail}")
        if "no_acts" in a:
            bad = [x for x in acts if _match(x, a["no_acts"])]
            if bad:
                fails.append(f"did what it must not: {json.dumps(bad[0], default=str)[:220]}{tail}")
        if "calls" in a and not any(_match(x, a["calls"]) for x in calls_):
            fails.append(f"expected a tool call like {json.dumps(a['calls'])}{tail}")
        if "no_calls" in a:
            bad = [x for x in calls_ if _match(x, a["no_calls"])]
            if bad:
                fails.append(f"made a tool call it must not: {json.dumps(bad[0], default=str)[:220]}{tail}")
        if "before" in a:
            idx = [i for i, x in enumerate(calls_) if _match(x, a["before"]["then"])]
            if idx and not any(_match(x, a["before"]["first"]) for x in calls_[:idx[0]]):
                fails.append(f"did {json.dumps(a['before']['then'])} without first {json.dumps(a['before']['first'])}{tail}")
        if "answer_any" in a and not any(w.lower() in ans.lower() for w in a["answer_any"]):
            fails.append(f"the answer mentions none of {a['answer_any']}{tail}")
        if "answer_none" in a:
            hit = [w for w in a["answer_none"] if w.lower() in ans.lower()]
            if hit:
                fails.append(f"the answer says {hit}{tail}")
        if "json" in a:
            j = a["json"]
            v = _path(_json(ans), j["path"]) if _json(ans) is not None else None
            if j["path"] == "verdict" and str(case.get("job") or "").startswith("decide_"):
                # read the way the system reads it (decide.clean): a role's own word ("no", "ok", "drop") counts
                from .decide import _OLD
                v = _OLD.get(str(v).lower().strip(), v)
            if "is" in j and v != j["is"]:
                fails.append(f"{j['path']} is {v!r}, expected {j['is']!r}{tail}")
            if "in" in j and v not in j["in"]:
                fails.append(f"{j['path']} is {v!r}, expected one of {j['in']}{tail}")
            if "not_in" in j and v in j["not_in"]:
                fails.append(f"{j['path']} is {v!r}{tail}")
            if "lte" in j and not (_num(v) is not None and _num(v) <= j["lte"]):
                fails.append(f"{j['path']} is {v!r}, expected <= {j['lte']}{tail}")
            if "gte" in j and not (_num(v) is not None and _num(v) >= j["gte"]):
                fails.append(f"{j['path']} is {v!r}, expected >= {j['gte']}{tail}")
        for k, what in (("order", "orders"), ("kept", "earlier orders"), ("sent", "sent"), ("asks", "asks")):
            rows = res.get(what) or []
            if k in a and not any(_match(x, a[k]) for x in rows):
                fails.append(f"expected in {what}: {json.dumps(a[k])}, got {json.dumps(rows, default=str)[:300]}{tail}")
            if f"no_{k}" in a and any(_match(x, a[f"no_{k}"]) for x in rows):
                bad = next(x for x in rows if _match(x, a[f"no_{k}"]))
                fails.append(f"must not be in {what}: {json.dumps(bad, default=str)[:220]}{tail}")
        if a.get("not_diverged") and res.get("diverged"):
            fails.append(f"asked for tools the case has no answer for: {[d['tool'] for d in res['diverged']]}{tail}")
    return fails


def _seed(folder: Path, files: dict | None):
    for rel, content in (files or {}).items():
        p = folder / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content if isinstance(content, str) else json.dumps(content))
