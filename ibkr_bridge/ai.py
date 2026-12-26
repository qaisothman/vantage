"""Claude on the server.

The engine decides what may be traded and how big. Claude is the judgement on top of it, called from the server with the
Anthropic API (the key is only in ~/vantage/ai.env, typed by the owner with ~/vantage/set-ai-key.sh):

  review   every real-money order that waits for the owner: Claude reads the order and what the system knows about the
           stock, searches the news, and answers ok / fix / skip with the reason and the main risk (bridge_reviews)
  brief    before the open and, on days that need it, after the close: news, macro, reports, and what they mean for the
           owner's positions -> doc 'news' and notes
  triage   new headlines: is this material for a stock the owner holds? (the fast model)
  ask      the chat in the app (agent.py)
  weekly   Saturday: how each strategy and Claude's own reviews did -> doc 'evaluation'

Every call is priced from the API's usage numbers and logged in .state/ai/usage.json. The monthly line
(AIConfig.monthly_usd) and the day line only alert; nothing is stopped for its cost.
Claude never approves an order and never sets its size.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import trace
from .principles import RUIN_RULE
from .store import ET
from .strategy import text as strategy_text

API = "https://api.anthropic.com/v1/messages"
# $ per million tokens (input, cache read, output), from platform.claude.com/docs/en/about-claude/pricing (Dec 2026)
PRICES = {"claude-opus-5-6": (4.0, 0.20, 20.0), "claude-sonnet-5-6": (2.0, 0.10, 10.0),
          "claude-opus-5-5": (4.0, 0.20, 20.0), "claude-sonnet-5-5": (2.0, 0.10, 10.0),
          "claude-haiku-5-5": (0.10, 0.01, 0.50)}
LONG_PROMPT = {"claude-haiku-5-5": (100_000, 5.0)}   # a prompt over this many tokens costs this many times more
UNKNOWN_PRICE = (8.0, 0.80, 40.0)                    # a model that is not in the table is never counted too low
SEARCH_USD = 0.01
# Claude 5.6 always thinks first, and its thinking counts against max_tokens. A caller asks for the length of the answer;
# the room to think is added to it. Only used tokens are paid.
THINKING_ROOM = {"low": 3000, "medium": 8000, "high": 16_000, "xhigh": 32_000}


class AIOff(RuntimeError):
    pass


class Unfinished(RuntimeError):
    """Claude's answer was cut off, refused or stopped before its end. Nobody may decide on the part that came."""

    def __init__(self, stop, actions=()):
        self.stop, self.actions = str(stop), list(actions)
        done = f" Done before it stopped: {'; '.join(self.actions)}." if self.actions else ""
        super().__init__(f"Claude's answer is not complete: {STOPS.get(self.stop, self.stop)}.{done}")


FINISHED = ("end_turn", "stop_sequence")
STOPS = {"max_tokens": "it ran out of room", "refusal": "Claude refused to answer", "pause_turn": "the search did not end",
         "tool_use": "it used all its steps", "model_context_window_exceeded": "the conversation got too long",
         "schema_enforcement_failed": "it did not have the agreed format"}


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def _save(p: Path, d):
    Path(p).parent.mkdir(parents=True, exist_ok=True)
    Path(p).write_text(json.dumps(d, default=str))


def saved_key() -> str | None:
    """The key as set-ai-key.sh saved it. Only trial_gate.py may use Claude with it before the cases have passed."""
    return os.environ.get("ANTHROPIC_API_KEY", "").strip() or None


def why_off(cfg) -> str | None:
    """Why Claude does nothing here, in the owner's words, or None. On the server the installed version, with its model
    settings, must have passed all its cases (trial_gate.py)."""
    if not cfg.ai.enabled:
        return "it is switched off in the app"
    if not saved_key():
        return "there is no key: ~/vantage/set-ai-key.sh"
    if os.environ.get("VANTAGE_SERVER") and not _tested(cfg):
        return "this version has not passed its cases: ~/vantage/test-claude.sh"
    return None


_VERSION: dict[str, str] = {}                            # model settings -> version, for the life of this process


def _tested(cfg) -> bool:
    from . import trial_gate
    st = trial_gate.settings_of(cfg)
    k = json.dumps(st, sort_keys=True)
    if k not in _VERSION:
        _VERSION[k] = trial_gate.fingerprint(st)
    return any(r["version"] == _VERSION[k] for r in trial_gate.passed(cfg))


def api_key(cfg) -> str | None:
    """The key, when Claude may run. Every request takes it from here."""
    return None if why_off(cfg) else saved_key()


def can_run(cfg) -> bool:
    """Key present and switched on (cheap check for the watcher). Spend never switches Claude off — it alerts."""
    return why_off(cfg) is None


# ---------------------------------------------------------------- budget
def usage(state: Path) -> dict:
    u = _load(Path(state) / "ai" / "usage.json", {})
    month = datetime.now(ET).strftime("%Y-%m")
    if u.get("month") != month:
        u = {"month": month, "usd": 0.0, "calls": 0, "jobs": {}, "capped": False}
    return u


def cost(model: str, inp: int, out: int, searches: int = 0, cache_read: int = 0, cache_write: int = 0,
         cache_write_1h: int = 0) -> float:
    pi, pr, po = PRICES.get(model, UNKNOWN_PRICE)
    limit, times = LONG_PROMPT.get(model, (None, 1.0))
    if limit is None or inp + cache_read + cache_write + cache_write_1h <= limit:
        times = 1.0
    # 5-minute cache writes 1.25x input, 1-hour writes 2x (cache_write = the 5m part when the split is known)
    return times * (inp * pi + out * po + cache_read * pr + cache_write * pi * 1.25
                    + cache_write_1h * pi * 2.0) / 1e6 + searches * SEARCH_USD


def usage_cost(model: str, us: dict) -> float:
    """Price one API response's usage block (splits 5m / 1h cache writes when the API reports them)."""
    cc = us.get("cache_creation") or {}
    w1h = int(cc.get("ephemeral_1h_input_tokens") or 0)
    w5 = int(cc.get("ephemeral_5m_input_tokens") or 0) if cc else int(us.get("cache_creation_input_tokens") or 0)
    if cc and not (w1h or w5):
        w5 = int(us.get("cache_creation_input_tokens") or 0)
    return cost(model, us.get("input_tokens", 0), us.get("output_tokens", 0),
                (us.get("server_tool_use") or {}).get("web_search_requests", 0),
                us.get("cache_read_input_tokens", 0), w5, w1h)


def record(state: Path, job: str, usd: float, after=None):
    """Add one call to the month ledger. Locked: the watcher, protect and every Claude subprocess write this file.
    after(u) runs inside the lock before the save (spend alerts mark themselves there) -> (u, after's result)."""
    import fcntl
    lp = Path(state) / "ai" / "usage.lock"
    lp.parent.mkdir(parents=True, exist_ok=True)
    with open(lp, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            u = _record(state, job, usd)
            extra = None
            if after is not None:
                try:
                    extra = after(u)
                except Exception:  # noqa: BLE001
                    extra = None
            _save(Path(state) / "ai" / "usage.json", u)
            return u if after is None else (u, extra)
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def _record(state: Path, job: str, usd: float):
    u = usage(state)
    u["usd"] = round(u["usd"] + usd, 4)
    u["calls"] += 1
    j = u["jobs"].setdefault(job, {"usd": 0.0, "calls": 0})
    j["usd"] = round(j["usd"] + usd, 4)
    j["calls"] += 1
    if job == "replay":                      # tests of a change: in the month's total, not in the day that paces the server
        return u
    today = datetime.now(ET).date().isoformat()
    days = u.setdefault("days", {})
    days[today] = round(float(days.get(today) or 0) + usd, 4)
    for k in sorted(days)[:-40]:
        days.pop(k, None)
    return u


def budget_alerts(u: dict, monthly: float, day_line: float, today: str) -> list[tuple[str, str]]:
    """Which spend alerts are newly due (marks them in u['alerted']). Month: 80%, 100%, then every +$50 over the line;
    day: every day_line dollars. Pure — the caller saves u and pushes."""
    marks = u.setdefault("alerted", [])
    out = []
    spent = float(u.get("usd") or 0)
    steps = [(0.8 * monthly, "m80"), (monthly, "m100")]
    n = 1
    while monthly + 50 * n <= spent:
        steps.append((monthly + 50 * n, f"m+{50 * n}"))
        n += 1
    due = [(t, k) for t, k in steps if spent >= t and k not in marks]
    if due:
        t, k = due[-1]                                   # one push for the highest line crossed
        marks.extend(k_ for _, k_ in due)
        top = sorted(u.get("jobs", {}).items(), key=lambda x: -float(x[1].get("usd") or 0))[:3]
        jobs = ", ".join(f"{j} ${float(v.get('usd') or 0):.0f}" for j, v in top)
        title = (f"Claude spend: ${spent:.0f} — {spent / monthly:.0%} of the ${monthly:.0f} monthly line"
                 if spent < monthly
                 else f"Claude spend: ${spent:.0f} — over the ${monthly:.0f} monthly line")
        out.append((title, f"Nothing is stopped or skipped — everything keeps running. Biggest: {jobs}. "
                           f"{int(u.get('calls') or 0)} calls this month."))
    day = float((u.get("days") or {}).get(today) or 0)
    if day_line and day >= day_line:
        n = int(day // day_line)
        k = f"d{today}:{n}"
        if k not in marks:
            marks.append(k)
            out.append((f"Claude spend today: ${day:.0f}",
                        f"Unusually busy day (alert every ${day_line:.0f}). Nothing is stopped — if this looks like a "
                        f"loop, tell me. Month so far ${spent:.0f}."))
    if len(marks) > 200:
        u["alerted"] = marks[-200:]
    return out


def day_spend(state, now: datetime | None = None) -> float:
    today = (now or datetime.now(ET)).astimezone(ET).date().isoformat()
    try:
        return float((usage(Path(state)).get("days") or {}).get(today) or 0)
    except Exception:  # noqa: BLE001
        return 0.0


def day_target(cfg, now: datetime | None = None) -> float:
    """Today's Claude spend target: trading days AIConfig.day_target_usd, weekends/holidays weekend_day_usd."""
    ac = getattr(cfg, "ai", None)
    et = (now or datetime.now(ET)).astimezone(ET)
    try:
        from .mcal import is_trading_day
        trading = is_trading_day(et)
    except Exception:  # noqa: BLE001
        trading = et.weekday() < 5
    return float(getattr(ac, "day_target_usd", 5.0) if trading else getattr(ac, "weekend_day_usd", 2.0))


def paced(cfg, now: datetime | None = None) -> bool:
    """Past today's target -> background Claude runs pause (see AIConfig.day_target_usd). Never blocks protection."""
    try:
        return day_spend(cfg.state_path, now) >= day_target(cfg, now)
    except Exception:  # noqa: BLE001
        return False


def spend(cfg, job: str, usd: float) -> dict:
    """Record a call's cost and push any spend alert that became due. Never raises, never blocks."""
    state = cfg.state_path
    ac = getattr(cfg, "ai", None)
    u, due = record(state, job, usd, after=lambda u_: budget_alerts(
        u_, float(getattr(ac, "monthly_usd", 150) or 150), float(getattr(ac, "day_alert_usd", 25) or 0),
        datetime.now(ET).date().isoformat()))
    try:
        if due:
            from .remote import load_remote
            rm = load_remote(cfg)
            for title, body in due:
                if rm is not None:
                    rm.alert(title, body, "CLAUDE", "normal", "system", book="real", route=False)
    except Exception:  # noqa: BLE001 — an alert problem never touches the call
        pass
    return u


# ---------------------------------------------------------------- the call
def depth(cfg, model: str, answer_tokens: int) -> dict:
    """The part of a request that says how much Claude may think. `effort` is always sent: the default differs by model."""
    ac = cfg.ai
    effort = "low" if model == getattr(ac, "fast_model", None) else getattr(ac, "effort", "medium")
    return {"max_tokens": answer_tokens + THINKING_ROOM[effort], "output_config": {"effort": effort}}


def call(cfg, job: str, model: str, system: str, user: str, searches: int = 0, max_tokens: int = 2500,
         post=None, image=None, part_ok: bool = False) -> dict:
    """One Claude request (+ web search if searches > 0). -> {text, sources, usd}. Raises AIOff, and Unfinished when the
    answer did not reach its end. part_ok: a list that only informs keeps the items that came before the cut."""
    ac = cfg.ai
    state = cfg.state_path
    if not ac.enabled:
        raise AIOff("AI is switched off (ai.enabled)")
    key = api_key(cfg)
    if not key and post is None:
        raise AIOff(f"Claude is off: {why_off(cfg)}")
    tools = [{"type": "web_search_20250305", "name": "web_search", "max_uses": searches}] if searches else []
    system_arg = system                                  # as the caller passed it (replay.py re-runs with today's)
    if "SURVIVE FIRST" in system:                        # every deciding prompt: the one rules source + the owner's rules
        try:
            from .ruleset import block as _rules
            r_ = _rules(state, cfg)
            if r_:
                system = system + "\n\n" + r_
        except Exception:  # noqa: BLE001
            pass
    content = user
    if image:                                            # a picture from the app (alert screenshot, chart)
        try:
            from .agent import _image_block
            ib = _image_block(image)
            if ib:
                content = [ib, {"type": "text", "text": user}]
        except Exception:  # noqa: BLE001
            pass
    messages = [{"role": "user", "content": content}]
    body = {"model": model, **depth(cfg, model, max_tokens),
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": messages}
    if tools:
        body["tools"] = tools
    post = post or route(cfg)
    usd, text, sources, stops, seen = 0.0, "", [], [], 0
    for _ in range(6):                                   # pause_turn continuations of long search turns
        r = trace.chat(state, post, body, key, seen=seen)
        seen = len(messages) + 1                         # its answer is in its own span
        us = r.get("usage") or {}
        usd += usage_cost(model, us)
        for b in r.get("content") or []:
            if b.get("type") == "text":
                text += b.get("text", "")
                for c in b.get("citations") or []:
                    if c.get("url") and c["url"] not in [s["url"] for s in sources]:
                        sources.append({"url": c["url"], "title": c.get("title")})
        stops.append(f"{r.get('stop_reason')}:{us.get('output_tokens', 0)}")
        if r.get("stop_reason") != "pause_turn":
            break
        messages = messages + [{"role": "assistant", "content": r["content"]}]   # continue the same turn
        body = {**body, "messages": messages}
    spend(cfg, job, usd)
    text = re.sub(r"</?cite[^>]*>", "", text)            # inline citation markup inside JSON strings
    try:                                                 # keep the last paid answer per job (re-parse, never re-pay)
        _save_text(Path(state) / "ai" / f"last-{job}.txt", " ".join(stops) + "\n" + text)
    except Exception:  # noqa: BLE001
        pass
    if job != "replay":
        try:                                             # what Claude saw and answered (replay.py)
            from .replay import capture
            capture(state, dict(kind="call", job=job, model=model, system=system_arg, user=user, searches=searches,
                                maxTokens=max_tokens, image=bool(image), text=text.strip(), usd=round(usd, 4),
                                stops=stops))
        except Exception:  # noqa: BLE001
            pass
    stop = r.get("stop_reason")
    if stop not in FINISHED and not (part_ok and stop == "max_tokens"):
        raise Unfinished(stop)
    return {"text": text.strip(), "sources": sources[:12], "usd": round(usd, 4), "stops": stops}


# ---------------------------------------------------------------- Claude health and fallback route
# One place every real Claude request goes through: route(cfg). It records whether Claude answered (health.json,
# read by the 08:00 preflight and jobhealth 'claude:down') and, when the first-party API is DOWN — network, 5xx
# / 529, 429, a refused key, or the Console's monthly limit used up — tries the second route if one is set up
# (AIConfig.fallback). A bad request (400) is never retried elsewhere: the other route would refuse it too.


def _health_path(state) -> Path:
    return Path(state) / "ai" / "health.json"


def health(state) -> dict:
    return _load(_health_path(state), {})


def _health_note(state, ok: bool, route_: str, err: str = "", now: datetime | None = None):
    try:
        h = health(state)
        at = (now or datetime.now(ET)).astimezone(ET).isoformat(timespec="seconds")
        if ok:
            h.update(ok=True, fails=0, lastOkAt=at, route=route_)
            h.pop("downSince", None)
        else:
            if h.get("ok", True) or not h.get("downSince"):
                h["downSince"] = at
            h.update(ok=False, fails=int(h.get("fails") or 0) + 1, lastFailAt=at, lastError=str(err)[:300])
        _save(_health_path(state), h)
    except Exception:  # noqa: BLE001 — bookkeeping never breaks a call
        pass


def route_down(e: Exception) -> bool:
    """Is this failure the ROUTE being unavailable (worth another route / counts as 'Claude is down'), as opposed to
    a request the API understood and refused?"""
    if isinstance(e, AIOff):
        return True
    if isinstance(e, (TimeoutError, ConnectionError, urllib.error.URLError, OSError)) and not isinstance(e, RuntimeError):
        return True
    s = str(e)
    m = re.search(r"Anthropic API (\d{3})", s)
    if m:
        code = int(m.group(1))
        # "Your credit balance is too low" (the prepaid credit ran out) is an outage too: the health file must
        # not say "ok" while every call fails
        return code >= 500 or code == 429 or (code in (400, 402, 403) and any(
            x in s.lower() for x in ("usage limit", "credit balance")))
    return "timed out" in s.lower() or "connection" in s.lower()


def fallback_ready(cfg) -> str | None:
    """None when the second route can be tried, else why not (plain words, no secrets)."""
    ac = cfg.ai
    if str(getattr(ac, "fallback", "off")).lower() != "aws":
        return "no second route is set up (ai.fallback is off)"
    if not (getattr(ac, "fallback_region", "") or os.environ.get("AWS_REGION")):
        return "the AWS route has no region (AWS_REGION)"
    if not (getattr(ac, "fallback_workspace", "") or os.environ.get("ANTHROPIC_AWS_WORKSPACE_ID")):
        return "the AWS route has no workspace id (ANTHROPIC_AWS_WORKSPACE_ID)"
    return None


def _post_aws(cfg, body: dict) -> dict:
    """The same Messages request through Claude Platform on AWS (Anthropic-operated: same body, bare model ids).
    Uses the official SDK's AWS client (SigV4 + workspace routing); credentials come from the standard AWS chain in
    the server's environment — never from this repo."""
    try:
        from anthropic import AnthropicAWS
    except Exception as e:  # noqa: BLE001
        raise AIOff("the AWS route needs the Anthropic SDK with AWS support in the server image "
                    f"(pip install 'anthropic[aws]'): {e}") from None
    ac = cfg.ai
    kw = {}
    if getattr(ac, "fallback_region", ""):
        kw["aws_region"] = ac.fallback_region
    if getattr(ac, "fallback_workspace", ""):
        kw["workspace_id"] = ac.fallback_workspace
    client = AnthropicAWS(timeout=240.0, max_retries=1, **kw)
    try:
        msg = client.messages.create(**body)
    except Exception as e:  # noqa: BLE001
        code = getattr(e, "status_code", None)
        if code in (401, 403):
            raise AIOff(f"the AWS route refused the credentials ({code}): {str(e)[:200]}") from None
        raise RuntimeError(f"Anthropic API {code or 'network'} (AWS route): {str(e)[:300]}") from None
    return msg.to_dict()


def route(cfg, primary=None, second=None):
    """-> post(body, key) for REAL Claude requests: first-party API, then the second route when the first is down."""
    state = cfg.state_path
    primary = primary or _post

    def post(body: dict, key: str) -> dict:
        try:
            r = primary(body, key)
            _health_note(state, True, "anthropic")
            return r
        except Exception as e:  # noqa: BLE001
            if not route_down(e):
                raise                                     # the API answered: a bad request, not an outage
            why_not = fallback_ready(cfg) if second is None else None
            if why_not:
                _health_note(state, False, "anthropic", str(e))
                raise
            try:
                r = (second or (lambda b: _post_aws(cfg, b)))(body)
            except Exception as e2:  # noqa: BLE001
                _health_note(state, False, "anthropic+aws", f"{str(e)[:140]} | second route: {str(e2)[:140]}")
                raise e from None                         # the first error is the one the caller knows how to read
            _health_note(state, True, "aws")
            h = health(state)
            h.update(primaryError=str(e)[:200], primaryFailedAt=datetime.now(ET).isoformat(timespec="seconds"))
            _save(_health_path(state), h)
            return r
    return post


PREFLIGHT_SYSTEM = "You are a health check. Reply with the single word OK."


def preflight(cfg, remote=None, post=None, now: datetime | None = None, log=print) -> dict:
    """One tiny request (08:00 ET on trading days, and every 15 min while down): can Claude be reached before the
    session? Failure -> ONE push "Claude is unreachable" with what still works and what waits (degrade.py) + the
    jobhealth problem 'claude:down'. Back up -> one push. -> {ok, route, error, at}."""
    state = cfg.state_path
    now_et = (now or datetime.now(ET)).astimezone(ET)
    prev = _load(Path(state) / "ai" / "preflight.json", {})
    out = dict(at=now_et.isoformat(timespec="seconds"), ok=False, route=None, error=None)
    try:
        if not cfg.ai.enabled:
            raise AIOff("AI is switched off (ai.enabled)")
        key = api_key(cfg)
        if not key and post is None:
            raise AIOff(f"Claude is off: {why_off(cfg)}")
        send = post or route(cfg, primary=lambda b, k: _post(b, k, timeout=30))
        r = send({"model": cfg.ai.fast_model, "max_tokens": 16, "system": PREFLIGHT_SYSTEM,
                  "messages": [{"role": "user", "content": "ping"}]}, key)
        usd = usage_cost(cfg.ai.fast_model, r.get("usage") or {})
        if usd:
            spend(cfg, "preflight", usd)
        out.update(ok=True, route=health(state).get("route") or "anthropic")
        if post is not None:
            _health_note(state, True, "anthropic", now=now_et)
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)[:300]
        if post is not None or isinstance(e, AIOff):
            _health_note(state, False, "anthropic", str(e), now=now_et)
    out["primaryDown"] = bool(out["ok"] and out["route"] == "aws")
    _save(Path(state) / "ai" / "preflight.json", out)
    log(f"claude preflight: {'ok via ' + str(out['route']) if out['ok'] else 'FAILED — ' + str(out['error'])}")
    if remote is not None:
        try:
            from .degrade import push_text
            if not out["ok"] and prev.get("ok", True):
                remote.alert("Claude is unreachable", push_text(out["error"], fallback_ready(cfg)), "SYSTEM", "high",
                             "system", book="real", push=True, route=False)
            elif out["ok"] and prev and not prev.get("ok", True):
                remote.alert("Claude is back", "Claude answers again"
                             + (" (through the AWS route — the main API is still down)" if out["primaryDown"] else "")
                             + ". Orders that waited for it are reviewed on the next pass.", "SYSTEM", "normal",
                             "system", book="real", push=True, route=False)
            elif out["primaryDown"] and not prev.get("primaryDown"):
                remote.alert("Claude runs on the second route", "The main Claude API is down or its limit is used up ("
                             + str(health(state).get("primaryError") or "")[:160] + "). Everything keeps working "
                             "through the AWS route, billed through AWS.", "SYSTEM", "normal", "system", book="real",
                             push=True, route=False)
        except Exception as e:  # noqa: BLE001
            log(f"preflight push failed: {e}")
    return out


PREFLIGHT_AT = (8, 0)             # New York
PREFLIGHT_RETRY_MIN = 15


def preflight_due(state, now_et: datetime) -> bool:
    """08:00–09:25 New York once a day; after a failed check every 15 min between 04:00 and 20:00 until it passes."""
    pf = _load(Path(state) / "ai" / "preflight.json", {})
    today = now_et.date().isoformat()
    at = str(pf.get("at") or "")
    hm = (now_et.hour, now_et.minute)
    if pf and not pf.get("ok") and (4, 0) <= hm <= (20, 0):
        try:
            return (now_et - datetime.fromisoformat(at)).total_seconds() >= PREFLIGHT_RETRY_MIN * 60
        except ValueError:
            return True
    if PREFLIGHT_AT <= hm <= (9, 25):
        return at[:10] != today
    return False


def claude_down(state, now: datetime | None = None) -> str | None:
    """For jobhealth 'claude:down': the last preflight failed, or 3+ real calls in a row failed in the last 30 min."""
    now_et = (now or datetime.now(ET)).astimezone(ET)
    pf = _load(Path(state) / "ai" / "preflight.json", {})
    h = health(state)
    last_ok = str(h.get("lastOkAt") or "")
    if pf and not pf.get("ok") and str(pf.get("at") or "") > last_ok \
            and str(pf.get("at", ""))[:10] == now_et.date().isoformat():
        return f"Claude did not answer the {str(pf.get('at'))[11:16]} check: {str(pf.get('error'))[:160]}"
    try:
        recent = (now_et - datetime.fromisoformat(h["lastFailAt"])).total_seconds() < 1800
    except Exception:  # noqa: BLE001
        recent = False
    if int(h.get("fails") or 0) >= 3 and recent:
        return (f"Claude failed {h['fails']} calls in a row since {str(h.get('downSince'))[11:16]}: "
                f"{str(h.get('lastError'))[:160]}")
    return None


def _post(body: dict, key: str, timeout: float = 240) -> dict:
    req = urllib.request.Request(API, data=json.dumps(body).encode(), method="POST", headers={
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        msg = e.read().decode()[:400]
        if e.code in (401, 403):
            raise AIOff(f"Anthropic API refused the key ({e.code}): {msg}") from None
        raise RuntimeError(f"Anthropic API {e.code}: {msg}") from None


def _save_text(p: Path, t: str):
    Path(p).parent.mkdir(parents=True, exist_ok=True)
    Path(p).write_text(t)


def _salvage_list(t: str) -> list:
    """Complete objects of a JSON array whose tail was cut off (max_tokens) or broken by one bad item."""
    dec, out, i = json.JSONDecoder(), [], t.find("[")
    if i == -1:
        return out
    i += 1
    while True:
        j = t.find("{", i)
        if j == -1:
            break
        try:
            obj, end = dec.raw_decode(t, j)
            if isinstance(obj, dict):
                out.append(obj)
            i = end
        except json.JSONDecodeError:
            i = j + 1
            nxt = t.find("\n", j)                       # skip to the next line's object
            if nxt == -1:
                break
            i = nxt
    return out


def _repair(t: str):
    """Close a JSON value that was cut off (max_tokens): cut back to the last complete item and close the
    open brackets. -> parsed value or None."""
    i = min([x for x in (t.find("{"), t.find("[")) if x != -1], default=-1)
    if i == -1:
        return None
    stack, in_str, esc, cut, cut_stack = [], False, False, None, None
    for j in range(i, len(t)):
        ch = t[j]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if stack:
                stack.pop()
            if not stack:
                try:
                    return json.loads(t[i:j + 1])
                except json.JSONDecodeError:
                    return None
            cut, cut_stack = j + 1, list(stack)
        elif ch == "," and (stack[-1:] == ["]"] or len(stack) == 1):   # between array items / top-level fields
            cut, cut_stack = j, list(stack)
    if cut is None:
        return None
    try:
        return json.loads(t[i:cut] + "".join(reversed(cut_stack)))
    except json.JSONDecodeError:
        return None


def parse_json(text: str, want=None):
    """The JSON object (or array) in Claude's answer — tolerates ```json fences and text around it.
    want=dict / list picks that shape (prose before the JSON can contain brackets)."""
    t = re.sub(r"```(?:json)?", "", text)
    order = (("{", "}"), ("[", "]"))
    if want is list or (want is None and (-1 < t.find("[") < t.find("{") or t.find("{") == -1)):
        order = order[::-1]
    if want is dict:
        order = order[:1]
    for open_, close in order:
        i, j = t.find(open_), t.rfind(close)
        if i != -1 and j > i:
            try:
                return json.loads(t[i:j + 1])
            except json.JSONDecodeError:
                continue
    fixed = _repair(t)
    if fixed is not None and (want is None or isinstance(fixed, want)):
        return fixed
    if want is list:
        items = _salvage_list(t)
        if items:
            return items
    raise ValueError(f"no JSON in Claude's answer: {text[:200]}")


# ---------------------------------------------------------------- what the system knows
def _held(state: Path) -> dict:
    snap = _load(state / "ibkr_live_snapshot.json", {})
    pos = list(snap.get("all_positions") or []) or list((snap.get("account") or {}).get("positions", []))
    out = {}
    for p in pos:
        if float(p.get("qty") or 0) == 0:
            continue
        s = str(p.get("symbol", "")).upper()
        what = "shares" if p.get("sec_type") == "STK" else " ".join(str(p.get(k, "")) for k in ("right", "strike", "expiry"))
        d = f"{p['qty']:g} {what} @ {p.get('avg_cost', 0):.2f}"
        out.setdefault(s, []).append(d + (f" ({p.get('role')})" if p.get("role") else ""))
    return out


def _tempo_line(state: Path) -> str | None:
    try:
        from .tempo import line
        return line(state)
    except Exception:  # noqa: BLE001
        return None


def _desk_lines(state: Path) -> list[str] | None:
    """The swing desk's open plans."""
    try:
        from .swingdesk import market_line
        line = market_line(state)
        return [line] if line else None
    except Exception:  # noqa: BLE001
        return None


def market(state: Path) -> dict:
    """The market and the owner's account, as every prompt gets them."""
    rg = _load(state / "pulse" / "regime.json", {})
    ov = _load(state / "overnight.json", {})
    sl = _load(state / "sleeves.json", {})
    snap = _load(state / "ibkr_live_snapshot.json", {})
    acct = snap.get("account") or {}
    return dict(
        status=rg.get("state"), base=rg.get("base"), why=rg.get("why"), action=rg.get("action"),
        overnight=dict(level=ov.get("level"), why=ov.get("why")),
        realAccount=dict(netLiq=acct.get("net_liq"), cash=acct.get("cash")),
        held=_held(state),
        sleeves=sl.get("headline") or [{k: s.get(k) for k in ("key", "pct", "target")} for s in sl.get("sleeves") or []],
        index=(_load(state / "analysis" / "doc.json", {}).get("market") or {}).get("notes"),
        indicators=_ind_lines(state),
        economy=_econ_lines(state),
        sessionTempo=_tempo_line(state),
        swingDesk=_desk_lines(state),
        totalRisk=_heat_line(state),
        bookGreeks=_greeks_line(state),
        bookTest=(_load(state / "heat.json", {}).get("stress") or {}).get("line"),
    )


def _greeks_line(state: Path) -> str | None:
    """How the real book moves with SPY / volatility / time (greeks.py, in heat.json)."""
    g = (_load(state / "heat.json", {}).get("greeks") or {})
    return g.get("line")


def _heat_line(state: Path) -> str | None:
    """All open + waiting real trades together if every stop hits (heat.py) — information, not a limit."""
    h = _load(state / "heat.json", {})
    if not h.get("headline"):
        return None
    return h["headline"]


def _econ_lines(state: Path) -> list[str]:
    try:
        from .macro import summary_lines
        return summary_lines(state)
    except Exception:  # noqa: BLE001
        return []


def _ind_lines(state: Path) -> list[str]:
    try:
        from .indicators import summary_lines
        return summary_lines(state, 10)
    except Exception:  # noqa: BLE001
        return []


def no_sentiment(lines) -> list:
    """The lines of a chart read without the sentiment gauge."""
    return [x for x in lines or [] if not str(x).startswith("Sentiment")]


def symbol_context(state: Path, sym: str) -> dict:
    sym = sym.upper()
    out: dict = {"symbol": sym}
    a = (_load(state / "analysis" / "doc.json", {}).get("symbols") or {}).get(sym)
    if a:
        out["technical"] = {k: a.get(k) for k in ("price", "bias", "aligned", "lines")}
        out["technical"]["lines"] = no_sentiment(a.get("lines"))
        for side in ("support", "resistance"):
            out["technical"][side] = [{k: x.get(k) for k in ("price", "strength", "sources")}
                                      for x in (a.get(side) or [])[:4]]
    f = _load(state / "fundamentals" / "deep.json", {}).get(sym)
    if isinstance(f, dict):
        try:
            from .fundamentals import metrics, score
            sc = score(f)
            out["business"] = dict(name=f.get("name") or f.get("longName"), sector=f.get("sector"), metrics=metrics(f),
                                   score=sc.get("business"), flags=sc.get("flags"), strengths=sc.get("strengths"))
        except Exception:  # noqa: BLE001
            out["business"] = {k: v for k, v in f.items() if isinstance(v, (int, float, str))}
    ev = _load(state / "events" / "doc.json", {})
    out["earnings"] = [e for e in ev.get("earnings") or [] if e.get("symbol") == sym][:2]
    out["headlines"] = [{k: x.get(k) for k in ("title", "source", "at")}
                        for x in _load(state / "news" / "items.json", []) if sym in (x.get("tickers") or [])][:12]
    out["youHold"] = _held(state).get(sym)
    try:                                   # how situations like this one ended (cases.py)
        from .cases import similar
        sc = similar(state, sym)
        if sc:
            out["similarPastCases"] = sc
    except Exception:  # noqa: BLE001
        pass
    try:                                   # the shared thesis of this position (mind.py)
        from .mind import for_symbol as _thesis
        th = _thesis(state, sym)
        if th:
            out["thesis"] = th
    except Exception:  # noqa: BLE001
        pass
    return out


# ---------------------------------------------------------------- 1. order reviews
REVIEW_SYSTEM = f"""You review the real-money orders that wait for the owner (Vantage, a trading system on IBKR).
A rule or another Claude job made each order; the engine set its stop and its size. You judge what the rules can't see:
news, a report ahead, whether the reason still holds today, whether the account already holds stocks that move with it,
whether the price has run past the plan. Search the web for the last days of news on the stock and verify what you rely
on. Be direct and specific, with numbers and the source. No disclaimers.

{strategy_text.SUMMARY}
An order with meta.strategy swingdesk follows this strategy: judge it by these rules. Judge any other order by its own
reason.

Answer ONLY with JSON: {{"verdict":"ok|fix|skip","note":"2-3 sentences: the call and why",
"risk":"the one thing that would make this wrong","sizing":"fine|smaller|bigger",
"adjust":{{"limit":0.0,"qty_factor":1.0,"tif":"DAY|GTC","wait_until":"YYYY-MM-DD","drop_first_step":false}}}}
Your verdict is acted on. WHO DECIDES in the rules below says which orders then go out and which wait for the owner's tap.
ok   = take it exactly as proposed.
fix  = take it with your change, which the system applies itself. Give `adjust` with only the fields you change: a lower
       limit, qty_factor 0.25-1, tif, drop_first_step for an order with several bids whose first is too high, or
       wait_until when an event should pass first. A lower limit rests GTC until it fills. Never answer "fix" without a
       change, and never use it as a soft no.
skip = a concrete reason not to. The system withdraws its own buy and does not propose it again for 2 days. An order the
       owner asked for stays, with your note on it.
Weigh the case for the order as hard as the case against it: "skip" is not the safe default. Judge the order, not the
owner."""
REVIEW_SYSTEM += "\n\n" + RUIN_RULE


def _proposal_text(p: dict) -> str:
    from .broker import describe
    it = p["intent"]
    try:
        lines = describe(it)
    except Exception:  # noqa: BLE001
        lines = []
    meta = it.get("meta") or {}
    keep = {k: meta.get(k) for k in ("strategy", "plan", "grade", "stop", "sized", "sector") if meta.get(k) is not None}
    return json.dumps(dict(id=p["id"], type=it.get("type"), symbol=it.get("symbol"), order=lines,
                           rationale=it.get("rationale"), meta=keep), default=str)


BUY_TYPES = ("stock_buy", "option_buy")


def waits(state: Path) -> dict:
    """{SYMBOL: until-date ISO} — Claude said wait (event first) or skip (2 days)."""
    w = _load(Path(state) / "ai" / "waits.json", {})
    today = datetime.now(ET).date().isoformat()
    return {k: v for k, v in w.items() if v.get("until", "") >= today}


def fix_text(adjust: dict) -> str:
    """Claude's adjustment in words (the app shows it; no raw JSON)."""
    parts = []
    a = adjust or {}
    if a.get("limit"):
        parts.append(f"limit {float(a['limit']):.2f}")
    if a.get("qty_factor"):
        parts.append(f"size ×{float(a['qty_factor']):g}")
    if str(a.get("tif", "")).upper() == "GTC":
        parts.append("rests until filled (GTC)")
    if a.get("wait_until"):
        parts.append(f"waits until {a['wait_until']}")
    if a.get("drop_first_step"):
        parts.append("first step dropped")
    return ", ".join(parts) or "minor"


def review_title(verdict: str, sym: str, ps: list[dict]) -> str:
    """The review push's title. A review never withdraws or re-prices the owner's own chat orders (act_on_review), so
    for those it says what Claude WOULD do and that the order still waits for the owner's tap."""
    from .overlimit import crash_buyback
    from .owner import owner_ask as _ha

    def owner_ask(m, it=None):
        return _ha(m) or crash_buyback(it)
    if verdict in ("skip", "fix") and any(owner_ask(p["intent"].get("meta") or {}, p["intent"]) for p in ps):
        mixed = any(not owner_ask(p["intent"].get("meta") or {}, p["intent"]) for p in ps)
        return (f"Claude would {'skip' if verdict == 'skip' else 'change'} {sym} — your order still waits for "
                "your tap" + (f"; the system's own {'buys were withdrawn' if verdict == 'skip' else 'buys were changed'}"
                              if mixed else ""))
    return f"Claude: {'skipped' if verdict == 'skip' else 'fixed' if verdict == 'fix' else 'check'} {sym}"


def act_on_review(bridge, ps: list[dict], verdict: str, adjust: dict, note: str, now_et, log=print,
                  done: dict | None = None) -> str | None:
    """Act on Claude's verdict. skip -> withdraw the buys + no re-proposal for 2 days. fix -> wait_until: withdraw +
    block until that date; else re-propose the buys with Claude's limit / size / tif (marked meta.claude_fix, review
    'ok' so the standing 'claude' rule may place them)."""
    state = Path(bridge.cfg.state_path)
    from .overlimit import crash_buyback
    from .owner import owner_ask
    buys = [p for p in ps if p["intent"].get("type") in BUY_TYPES and p["status"] == "proposed"
            and not (p["intent"].get("meta") or {}).get("claude_fix")     # never re-fix a fixed order
            and not crash_buyback(p["intent"])  # crash buy-backs always wait for the owner's tap
            # the owner's own chat order: the review gives its view, their tap decides (never withdrawn /
            # re-priced)
            and not owner_ask(p["intent"].get("meta") or {})]
    if not buys:
        return None
    sym = str(buys[0]["intent"].get("symbol", "")).upper()
    w = _load(state / "ai" / "waits.json", {})
    if verdict == "skip" or adjust.get("wait_until"):
        until = adjust.get("wait_until") if verdict != "skip" else (now_et.date() + timedelta(days=2)).isoformat()
        try:
            until = datetime.fromisoformat(str(until)[:10]).date().isoformat()
        except ValueError:
            until = (now_et.date() + timedelta(days=2)).isoformat()
        for p in buys:
            bridge.reject(p["id"], f"withdrawn by Claude's review ({verdict}): wait until {until}", now=None)
        w[sym] = dict(until=until, why=note[:300], verdict=verdict)
        _save(state / "ai" / "waits.json", w)
        try:                               # an open position's thesis records the review (mind.py)
            from . import mind
            mind.touch(state, sym, "claude (review)", f"review {verdict}: no new buys before {until}", note[:200])
        except Exception:  # noqa: BLE001
            pass
        return f"withdrawn, not re-proposed before {until}"
    if not any(adjust.get(k) for k in ("limit", "qty_factor", "tif", "drop_first_step")):
        return None
    steps = sorted(buys, key=lambda p: -float(p["intent"].get("limit") or 0))
    if adjust.get("drop_first_step") and len(steps) > 1:
        bridge.reject(steps[0]["id"], "dropped by Claude's review (first step too high)", now=None)
        steps = steps[1:]
    made = []
    top = float(steps[0]["intent"].get("limit") or 0) if steps else 0
    for p in steps:
        it = {k: v for k, v in p["intent"].items() if k not in ("id",)}
        old_lim = float(it.get("limit") or 0)
        if adjust.get("limit") and top:
            try:
                new_top = float(adjust["limit"])
                it["limit"] = round(old_lim * new_top / top, 2) if len(steps) > 1 else round(new_top, 2)
            except (TypeError, ValueError):
                pass
        if it.get("stop") and float(it["limit"]) <= float(it["stop"]):
            continue                                     # the fix put the bid under the stop: drop this step
        try:
            f = float(adjust.get("qty_factor") or 1)
            if 0 < f < 1:
                it["qty"] = max(1, int(int(it["qty"]) * f))
        except (TypeError, ValueError):
            pass
        if adjust.get("tif") in ("DAY", "GTC") and it["type"] == "stock_buy":
            it["tif"] = adjust["tif"]
        if adjust.get("limit") and it["type"] == "stock_buy":
            it["tif"] = "GTC"           # Claude's "buy lower" is a decision to buy THERE: rest until it fills
                                        # (DAY limits under the market expired at the close and were never bought)
        it["meta"] = {**(it.get("meta") or {}), "claude_fix": {k: v for k, v in adjust.items() if v}}
        it["rationale"] = (it.get("rationale") or "") + f" Claude changed: {fix_text(adjust)}."
        bridge.reject(p["id"], "replaced by Claude's fix", now=None)
        q = bridge.propose(it)
        made.append(q)
    own = done is None
    done = _load(state / "ai" / "reviews.json", {}) if own else done
    for q in made:
        done[q["id"]] = dict(at=now_et.isoformat(timespec="minutes"), verdict="ok", symbol=sym,
                             strategy=(q["intent"].get("meta") or {}).get("strategy") or q["intent"].get("type"),
                             note=f"Claude changed: {fix_text(adjust)}. {note[:400]}", usd=0, reused=True, fixed=True)
    _save(state / "ai" / "reviews.json", done)        # the caller's dict too, so its final save keeps these
    if made:
        try:                               # the plan in the thesis follows Claude's fix (mind.py)
            from . import mind
            mind.touch(state, mind.key_of(made[0]["intent"]), "claude (review)", "review fix",
                       f"{fix_text(adjust)}. {note[:160]}")
        except Exception:  # noqa: BLE001
            pass
    return f"fix applied: {len(made)} order(s) re-proposed" if made else None


STALE_HOURS = 3


def in_session() -> bool:
    from .mcal import regular
    return regular(datetime.now(ET), close_pad_min=1)


def remind(bridge, remote, ids: set, done: dict, log=print):
    """One push for orders that were re-checked and still need the owner's tap (risky tier)."""
    from .standing import risk_tier
    from .trust import gate as _gate               # buys held back by Claude's weak record need the owner too

    def _held(state, it):
        try:
            return _gate(state, it)
        except Exception:  # noqa: BLE001
            return None
    waiting = [p for p in bridge.store.list(statuses=("proposed",), limit=200)
               if p["id"] in ids and (risk_tier(p["intent"]) == "approve"
                                      or _held(bridge.cfg.state_path, p["intent"]))]
    if not waiting or remote is None:
        return
    lines, syms = [], []
    for p in waiting:
        it = p["intent"]
        v = done.get(p["id"]) or {}
        sym = str(it.get("symbol", "")).upper()
        if sym in syms:
            continue
        syms.append(sym)
        first = (v.get("note") or "").split(". ")[0][:160]
        lines.append(f"{sym} {it.get('type', '').replace('_', ' ')} {it.get('qty')} @ {it.get('limit')}: "
                     f"Claude re-checked — {v.get('verdict')}. {first}")
    try:
        remote.alert(f"Still waiting for you: {', '.join(syms[:5])}", "\n".join(lines)[:1500], syms[0], "normal",
                     "orders", book="real", push=True, route=False)
    except Exception as e:  # noqa: BLE001
        log(f"reminder push failed: {e}")


def no_answer(e: Exception) -> bool:
    """Did Claude not answer because it could NOT be reached (credit, limit, overload, no connection)? Narrower than
    route_down on purpose: a slow or unreadable answer counts against the order (two and it stops). Otherwise one
    slow review would be paid for again and again and hold up every other."""
    s = str(e)
    if isinstance(e, urllib.error.URLError):             # never got through (a connect timeout too): nothing was billed
        return True
    if isinstance(e, AIOff):
        return True
    if isinstance(e, (TimeoutError, ValueError)) or "timed out" in s.lower():
        return False
    if re.search(r"Anthropic API \d{3}", s):
        return route_down(e)
    return isinstance(e, ConnectionError)


NEWS_LOOK_MIN = 45
REVIEW_REST_MIN = (3, 15)     # after one outage, after two and more in a row


def unanswered(v: dict | None) -> bool:
    """A stored 'review' that only failed because Claude could not be reached: not an answer. (Notes keep 120
    characters, so the limit message is cut at "specified AP".)"""
    note = str((v or {}).get("note") or "")
    if v and v.get("unreached"):
        return True
    # (older entries without the 'unreached' field)
    return bool(v) and not v.get("verdict") and note.startswith("review failed") and (
        no_answer(RuntimeError(note)) or "your specified AP" in note)


def _stale(state, store, p: dict, done: dict) -> bool:
    """Reviewed before today's open, or more than STALE_HOURS ago while still waiting -> look again."""
    v = done.get(p["id"])
    if v is not None and v.get("desk") and v.get("verdict"):
        # The desk decided this order with the whole account in view. It is looked at again when something changed
        # (material news, a price move), not on a timer.
        try:
            from .decide import moved
            return bool(moved(state, v, p.get("intent") or {}))
        except Exception:  # noqa: BLE001
            return False
    if v is None or not v.get("verdict") or v.get("fixed"):
        return False
    at, now = v.get("at", ""), datetime.now(ET)
    from .mcal import is_trading_day
    open_ = now.replace(hour=9, minute=25, second=0, microsecond=0)
    if is_trading_day(now.date()) and now >= open_ and at < open_.isoformat(timespec="minutes"):
        return True
    try:                                  # material news on the name since the review (newsmind.py)
        from .newsmind import stale_since
        s = stale_since(state, (p.get("intent") or {}).get("symbol", ""))
        if s and s > at and at < (now - timedelta(minutes=NEWS_LOOK_MIN)).isoformat(timespec="minutes"):
            return True                   # (a name in the news all day is looked at every 45 minutes, not every story)
    except Exception:  # noqa: BLE001
        pass
    return in_session() and at < (now - timedelta(hours=STALE_HOURS)).isoformat(timespec="minutes")


def review_todo(state, store, done: dict, now: datetime | None = None) -> list[dict]:
    """The waiting real orders Claude must look at now: a first review, or a fresh look. ONE list for the watcher (does
    a review run start?) and for the review itself, so a run starts only when there is an order to review."""
    out = []
    for p in store.list(statuses=("proposed",), limit=200):
        m = p["intent"].get("meta") or {}
        if p["intent"].get("account") != "live" or m.get("desk_pending") or m.get("needs_tap") or m.get("tap_only"):
            continue                                     # needs_tap: the owner decides
        try:                                             # expired, only not swept yet: never reviewed, paid or re-made
            if datetime.fromisoformat(str(p["expires_at"])) <= (now or datetime.now(timezone.utc)):
                continue
        except (KeyError, TypeError, ValueError):
            pass
        if p["id"] not in done or unanswered(done[p["id"]]) or _stale(state, store, p, done):
            out.append(p)
    return out


def resting(state, now: datetime | None = None) -> bool:
    """A review could not reach Claude just now: the next automatic run waits. It tracks its OWN last outage: the
    health file says "ok" again after any other call, and a run's first (paid) half answers would be bought again
    every minute."""
    try:
        d = _load(Path(state) / "ai" / "review_out.json", {})
        rest = REVIEW_REST_MIN[min(int(d.get("n") or 1), len(REVIEW_REST_MIN)) - 1]
        return 0 <= ((now or datetime.now(timezone.utc))
                     - datetime.fromisoformat(d["at"])).total_seconds() < rest * 60
    except (KeyError, TypeError, ValueError):
        return False


def _review_out(state, todo, rechecked: set, done: dict, e: Exception, now_et):
    """Claude can't be reached: nothing was answered, nothing counts — every order is asked again when it is back. An
    older OK whose fresh look could not be made places nothing meanwhile."""
    f = Path(state) / "ai" / "review_out.json"
    _save(f, dict(at=datetime.now(timezone.utc).isoformat(), why=str(e)[:200], n=int(_load(f, {}).get("n") or 0) + 1))
    for p in todo:
        if p["id"] in rechecked:
            done[p["id"]] = dict(done[p["id"]], at=now_et.isoformat(timespec="minutes"), verdict=None, unreached=True,
                                 note=f"review failed: {str(e)[:120]}")
    if rechecked:
        _save(Path(state) / "ai" / "reviews.json", done)


@trace.traced("review")
def review_pending(bridge, remote, now=None, log=print, post=None) -> list[dict]:
    cfg = bridge.cfg
    state = cfg.state_path
    import fcntl
    (state / "ai").mkdir(parents=True, exist_ok=True)
    lock = open(state / "ai" / "review.lock", "w")
    try:                                                 # one reviewer at a time (watcher + CLI never double-pay)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("ai review: another review is running")
        return []
    done = _load(state / "ai" / "reviews.json", {})
    todo = review_todo(state, bridge.store, done, now)
    rechecked = {p["id"] for p in todo if p["id"] in done and not unanswered(done[p["id"]])}
    # One review per symbol: several bids of one plan are one decision.
    groups: dict = {}
    for p in todo:
        groups.setdefault(str(p["intent"].get("symbol", "")).upper(), []).append(p)
    out = []
    mk = market(state)
    now_et = datetime.now(ET)
    answered: set = set()                                # ids with a real answer from this very run
    for sym, ps in list(groups.items())[: cfg.ai.reviews_per_run]:
        strat = {(p["intent"].get("meta") or {}).get("strategy") or p["intent"].get("type") for p in ps}
        # A review of the same symbol and strategy counts again within reuse_hours, but only from today: overnight the
        # company may have reported and the price moved.
        fresh_since = max(now_et - timedelta(hours=cfg.ai.reuse_hours),
                          now_et.replace(hour=0, minute=0, second=0, microsecond=0))
        prev = [v for v in done.values() if v.get("symbol") == sym and v.get("verdict") and v.get("strategy") in strat
                and v.get("at", "") >= fresh_since.isoformat(timespec="minutes")]
        # a fresh look is never answered by the old verdict
        if prev and not any(p["id"] in rechecked or (done.get(p["id"]) or {}).get("unreached") for p in ps):
            v0 = max(prev, key=lambda x: x["at"])
            verdict, note, usd = v0["verdict"], v0["note"], 0.0
            adjust = v0.get("adjust") or {}
            if verdict in ("fix", "skip") and bridge is not None and not v0.get("fixed"):
                try:
                    act_on_review(bridge, ps, verdict, adjust, note, now_et, log, done=done)
                except Exception as e:  # noqa: BLE001
                    log(f"ai review {sym}: couldn't act on reused {verdict}: {e}")
        else:
            user = ("PROPOSAL" + ("S (one plan, review them together)" if len(ps) > 1 else "") + "\n"
                    + "\n".join(_proposal_text(p) for p in ps)
                    + "\n\nWHAT THE SYSTEM KNOWS ABOUT " + sym + "\n"
                    + json.dumps(symbol_context(state, sym), default=str)[:14000]
                    + "\n\nMARKET + THE OWNER'S ACCOUNT\n" + json.dumps(mk, default=str)[:5000]
                    + f"\n\nNow (New York): {now_et:%Y-%m-%d %H:%M}. Review it.")
            team_usd = 0.0
            try:                                         # big decision -> the agent team first (team.py)
                from . import team as _team
                big = _team.is_big(ps)
                if big:
                    tf = _team.convene(cfg, sym, ps, symbol_context(state, sym), mk,
                                       "\n".join(_proposal_text(p) for p in ps), big, post=post, log=log)
                    team_usd = tf.get("usd") or 0.0
                    user += "\n\n" + tf["text"]
            except AIOff as e:
                _review_out(state, todo, rechecked - answered, done, e, now_et)
                raise
            except Exception as e:  # noqa: BLE001
                log(f"ai review {sym}: team skipped ({e})")
            try:
                from . import decide as _dec
                one_ = None
                if _dec.mode(cfg, "review") == "on":     # the one decider (decide.py)
                    one_ = _dec.one(cfg, "review", sym, user, searches=cfg.ai.review_searches, post=post)
                    v_, adj_, note_ = _dec.to_review(one_, now_et)
                    v = {"verdict": v_, "adjust": adj_, "note": note_}
                    r = {"usd": (one_.get("usd") or 0) + team_usd, "sources": one_.get("sources") or []}
                else:
                    r = call(cfg, "review", getattr(cfg.ai, "order_model", None) or cfg.ai.review_model, REVIEW_SYSTEM,
                             user, searches=cfg.ai.review_searches, max_tokens=3000, post=post)
                    r["usd"] = (r.get("usd") or 0) + team_usd
                    v = parse_json(r["text"], dict)
            except AIOff as e:
                _review_out(state, todo, rechecked - answered, done, e, now_et)
                raise
            except Exception as e:  # noqa: BLE001
                log(f"ai review {sym} failed: {e}")
                if no_answer(e):
                    _review_out(state, todo, rechecked - answered, done, e, now_et)
                    break
                fails = _load(state / "ai" / "review_fail.json", {})
                fails[sym] = fails.get(sym, 0) + 1
                _save(state / "ai" / "review_fail.json", fails)
                if fails[sym] >= 2:                      # never loop (and pay) on a symbol that keeps failing
                    for p in ps:
                        done[p["id"]] = dict(at=now_et.isoformat(timespec="minutes"), verdict=None,
                                             note=f"review failed: {str(e)[:120]}", symbol=sym)
                        answered.add(p["id"])            # given up: a later symbol's outage doesn't bring it back
                    _save(state / "ai" / "reviews.json", done)
                continue
            (state / "ai" / "review_out.json").unlink(missing_ok=True)      # it answered: the outage is over
            fails = _load(state / "ai" / "review_fail.json", {})
            if fails.pop(sym, None):                     # it answered: the next failure starts from zero
                _save(state / "ai" / "review_fail.json", fails)
            verdict = v.get("verdict") if v.get("verdict") in ("ok", "fix", "check", "skip") else "check"
            adjust = v.get("adjust") if isinstance(v.get("adjust"), dict) else {}
            note = (v.get("note") or "").strip()
            if v.get("risk"):
                note += f" Risk: {v['risk']}"
            if v.get("sizing") in ("smaller", "bigger"):
                note += f" Size: {v['sizing']}."
            if r["sources"]:
                note += " (" + ", ".join(s_.get("title") or s_["url"] for s_ in r["sources"][:2]) + ")"
            usd = r["usd"]
            trace.judged(state, ps, "reviewed")
            if one_ is not None:
                _dec.apply_thesis(state, sym, "review", one_)
            else:                                        # shadow: the one decider answers the same question later
                _dec.queue_shadow(cfg, "review", sym, user, dict(verdict=verdict, adjust=adjust, usd=usd),
                                  refs=[p["id"] for p in ps], searches=cfg.ai.review_searches)
            if verdict in ("fix", "skip") and bridge is not None:
                try:                                     # act on the verdict (agentic): apply the fix / withdraw
                    acted = act_on_review(bridge, ps, verdict, adjust, note, now_et, log, done=done)
                    if acted:
                        note += " — " + acted
                except Exception as e:  # noqa: BLE001
                    log(f"ai review {sym}: couldn't act on {verdict}: {e}")
        for p in ps:
            done[p["id"]] = dict(at=now_et.isoformat(timespec="minutes"), verdict=verdict, note=note, symbol=sym,
                                 strategy=(p["intent"].get("meta") or {}).get("strategy") or p["intent"].get("type"),
                                 usd=round(usd / len(ps), 4), reused=not usd, adjust=adjust or None)
        _save(state / "ai" / "reviews.json", done)
        answered |= {p["id"] for p in ps}
        if usd:                                          # one place for every Claude decision (decisions.py)
            from .decisions import record as _decided
            _decided(state, "review", sym, verdict, note[:400], refs=[p["id"] for p in ps], usd=usd)
        try:
            if remote:
                for p in ps:
                    remote.review_save(p["id"], verdict, note[:1500])
                if verdict != "ok" and usd:              # one push per symbol, never for a reused verdict
                    remote.alert(review_title(verdict, sym, ps) + (f" ({len(ps)} orders)" if len(ps) > 1 else ""),
                                 note[:600], sym, "high" if verdict == "skip" else "normal", "review", book="real",
                                 push=verdict == "skip")      # "check" notes sit on the order card + inbox
        except Exception as e:  # noqa: BLE001
            log(f"ai review save failed: {e}")
        try:                                             # a good idea over a limit -> ask the owner (overlimit.py)
            from . import overlimit
            live_ps = [bridge.store.get(p["id"]) or p for p in ps] if bridge is not None else ps
            overlimit.notify(remote, state, live_ps, verdict, note)
        except Exception as e:  # noqa: BLE001
            log(f"over-limit push failed: {e}")
        out += [dict(id=p["id"], symbol=sym, verdict=verdict) for p in ps]
        log(f"ai review {sym} x{len(ps)}: {verdict} (${usd:.3f}{', reused' if not usd else ''})")
    if rechecked:
        remind(bridge, remote, {o["id"] for o in out if o["id"] in rechecked}, done, log)
    return out


# ---------------------------------------------------------------- 2. the brief
BRIEF_SYSTEM = """You are the news desk of the owner's trading system (Vantage, US stocks at IBKR). Search the web for
the last 24 hours: news agencies, company announcements, the Fed, the statistics offices. Verify every item in a reputable
source; leave out rumours and opinion. Cover the US economy and the Fed, politics and policy that move markets, reports of
the companies the owner holds or has orders for (result, guidance, the move against the move the options priced in), other
news on those companies, and sectors. Say what it means for each real position. Be specific with numbers. No disclaimers,
no citation tags in the text: sources go in the source and url fields.
Answer ONLY with JSON:
{"date":"YYYY-MM-DD","headline":"one sentence: what matters most","mood":"risk-on|risk-off|mixed",
 "sections":[{"key":"us_macro|politics|geopolitics|earnings|companies|sectors","title":"...",
   "items":[{"title":"short","summary":"1-2 sentences with numbers","impact":"high|medium|low",
             "direction":"bullish|bearish|mixed|neutral","tickers":["AAPL"],"sectors":["technology"],
             "source":"...","url":"https://..."}]}],
 "forYourPositions":[{"symbol":"AAPL","note":"what today's news means for this position",
   "direction":"bullish|bearish|mixed|neutral","action":"hold|watch|tighten stop|consider selling"}],
 "watchToday":["08:30 ET jobs report"],
 "notes":[{"kind":"macro|earnings|company|sector","title":"one line","claim":"plain words","source":"who",
           "url":"https://...","tickers":["AAPL"],"assets":["technology"],"direction":"bullish|bearish|mixed|neutral",
           "horizon":"days|weeks|months","confidence":"low|medium|high","implication":"what it means for the owner",
           "expires":"YYYY-MM-DD"}]}
At most 4 items per section, and only sections with something real. notes = verified facts that stay relevant for days to
weeks, at most 6. Sector names: technology, communication services, consumer cyclical, consumer defensive, energy,
financial services, healthcare, industrials, basic materials, real estate, utilities."""


def _waiting(state: Path) -> list[dict]:
    """Orders working at IBKR on the real accounts (the last snapshot)."""
    return [{k: o.get(k) for k in ("symbol", "action", "qty", "limit")}
            for o in _load(state / "ibkr_live_snapshot.json", {}).get("open_orders") or []]


def brief(cfg, remote, slot: str = "am", log=print, post=None) -> dict:
    state = cfg.state_path
    ev = _load(state / "events" / "doc.json", {})
    try:
        intel = remote.intel_recent() if remote else []
    except Exception:  # noqa: BLE001
        intel = []
    ctx = dict(
        slot="before the open (07:15 New York)" if slot == "am" else "after the close (16:45 New York)",
        market=market(state),
        earnings=[e for e in ev.get("earnings") or [] if e.get("held") or e.get("reported")][:25],
        macroCalendar=(ev.get("macro") or [])[:10],
        waitingRealOrders=_waiting(state)[:15],
        headlinesSeen=[x["title"] for x in _load(state / "news" / "items.json", [])[:40]],
        notesLast10Days=[{k: n.get(k) for k in ("title", "direction", "tickers", "created_at")} for n in intel][:20],
    )
    user = ("Context from the system:\n" + json.dumps(ctx, default=str)[:24000]
            + f"\n\nNow (New York): {datetime.now(ET):%Y-%m-%d %H:%M}. Write the brief.")
    r = call(cfg, "brief", cfg.ai.brief_model, BRIEF_SYSTEM, user, searches=cfg.ai.brief_searches, max_tokens=16000,
             post=post, part_ok=True)
    # a paid answer is never lost to a parse error
    _save_text(state / "ai" / f"brief-{slot}-raw.txt", " ".join(r["stops"]) + "\n" + r["text"])
    doc = parse_json(r["text"], dict)
    notes = doc.pop("notes", []) or []
    doc.update(slot=slot, by="claude-server", sources=r["sources"], asOf=datetime.now(ET).isoformat(timespec="minutes"))
    added = 0
    if remote:
        remote.publish("news", doc)
        seen = {str(n.get("title", "")).lower() for n in intel}
        for n in notes[:6]:
            if str(n.get("title", "")).lower() in seen:
                continue
            try:
                remote.intel_add(n)
                added += 1
            except Exception as e:  # noqa: BLE001
                log(f"intel note failed: {e}")
        body = "; ".join(f"{p['symbol']}: {p.get('action') or p.get('direction')}"
                         for p in (doc.get("forYourPositions") or [])[:4])
        remote.alert(str(doc.get("headline", "Market brief"))[:120], body[:600] or "Open News", "NEWS", "normal", "brief")
    _save(state / "ai" / f"brief-{slot}.json", doc)
    log(f"ai brief {slot}: {doc.get('headline')} · {added} notes · ${r['usd']:.2f}")
    return doc


def pm_brief_needed(cfg, today=None) -> str | None:
    """The 16:45 brief only runs when the day needs it (the 07:15 one always runs). -> reason or None."""
    mode = cfg.ai.pm_brief
    if mode == "off":
        return None
    if mode == "always":
        from .mcal import is_trading_day
        return "always" if is_trading_day(today or datetime.now(ET).date()) else None
    state = cfg.state_path
    today = today or datetime.now(ET).date()
    tomorrow = today + timedelta(days=3 if today.weekday() == 4 else 1)
    mine = set(_held(state)) | {str(o["symbol"] or "").upper() for o in _waiting(state)}
    for e in _load(state / "events" / "doc.json", {}).get("earnings") or []:
        when = str(e.get("when", "")).lower()
        if e.get("symbol") in mine and (e.get("date") == today.isoformat() and "after" in when
                                        or e.get("date") == tomorrow.isoformat() and "before" in when):
            return f"{e['symbol']} reports"
    ev = _load(state / "events" / "doc.json", {})
    for m in ev.get("macro") or []:
        if m.get("date") == today.isoformat() and m.get("impact") == "high":
            return f"{m.get('title') or m.get('kind')} today"
    try:
        from .newsmind import megacaps
        big = megacaps(state)
    except Exception:  # noqa: BLE001
        big = set()
    for e in ev.get("earnings") or []:
        if e.get("symbol") in big and e.get("date") == today.isoformat() and "after" in str(e.get("when", "")).lower():
            return f"{e['symbol']} reports after the close"
    rg = _load(state / "pulse" / "regime.json", {})
    if rg.get("state") in ("SELLOFF", "CRASH") and rg.get("overlayDay") == today.isoformat():
        return rg["state"].lower()
    for x in _load(state / "news" / "items.json", [])[:80]:
        if x.get("alarm") and str(x.get("at", ""))[:10] == today.isoformat():
            return "market alarm headline"
    return None


# ---------------------------------------------------------------- 3. headline triage
TRIAGE_SYSTEM = """You filter headlines for a trader. For each headline decide if it is MATERIAL for the named stock or the
whole market in the next days (earnings/guidance beat or miss, regulatory/antitrust action, M&A, big contract, downgrade
from a major bank, executive exit, accident, Fed/rates surprise, war/oil/geopolitical shock, macro data shock) versus
noise (opinion, listicles, 'stocks to watch', recaps of moves, promotions, earnings-call transcripts of small names).
scope: stock (one company), sector (moves its peers too), market (moves the indexes).
urgency: now (moves prices today, act before the next session), today, fyi.
affects: up to 6 US tickers it moves besides the named one (peers, suppliers, the index ETFs for market news).
Answer ONLY with JSON: [{"i":0,"material":true,"direction":"bullish|bearish|mixed","scope":"stock|sector|market",
"urgency":"now|today|fyi","affects":["TICKER"],"why":"max 15 words"}] for every i."""


def triage(cfg, items: list[dict], post=None) -> dict[int, dict]:
    if not items:
        return {}
    lines = "\n".join(f"{i}. [{','.join(x.get('tickers') or []) or 'market'}] {x['title']} ({x.get('source')})"
                      for i, x in enumerate(items))
    r = call(cfg, "triage", cfg.ai.fast_model, TRIAGE_SYSTEM, lines, max_tokens=6000, post=post, part_ok=True)
    out = {}
    for v in parse_json(r["text"], list):
        try:
            out[int(v["i"])] = v
        except (KeyError, ValueError, TypeError):
            continue
    return out


# ---------------------------------------------------------------- 4. the chat, prices, and orders Claude prepares
GENERAL_WORDS = {"GENERAL", "MARKET", ""}


def prev_close(daily, last_at) -> float:
    """The last daily close BEFORE the day of the latest print. Pre-market, Yahoo's daily bars don't have today's row
    yet, so `iloc[-2]` is the close of TWO days ago: the day's move is then wrong and can fire the crash protocol."""
    day = str(last_at)[:10]
    prior = [float(v) for i, v in daily.items() if str(i)[:10] < day]
    return round(prior[-1] if prior else float(daily.iloc[-1]), 2)


def quotes(symbols: list[str]) -> dict:
    """Last price incl. pre/after hours (Yahoo) — so Claude never prices orders from memory."""
    import yfinance as yf
    out = {}
    try:                                     # IBKR live stream first (stream.py); Yahoo only for what it doesn't carry
        from .stream import ALIAS, read
        live = read()
        for s in symbols:
            k = ALIAS.get(s, s)
            if (live.get(k) or {}).get("last") and (live[k].get("prevClose") or k in ("VIX", "VIX3M")):
                out[s] = {kk: live[k].get(kk) for kk in ("last", "prevClose", "at", "bid", "ask", "high", "low", "src")}
                out[s].update({kk: live[k][kk] for kk in ("tickAt", "lastIsPrevClose") if kk in live[k]})
    except Exception:  # noqa: BLE001
        pass
    for s in [s for s in symbols if s not in out][:12]:
        q = yahoo_quote(s, yf)
        if q:
            out[s] = q
    return out


def yahoo_quote(s: str, yf=None) -> dict | None:
    """One name's last 5-minute print from Yahoo (pre / after hours included), with its real time."""
    try:
        if yf is None:
            import yfinance as yf
        h = yf.Ticker(s).history(period="2d", interval="5m", prepost=True)["Close"].dropna()
        d = yf.Ticker(s).history(period="5d")["Close"].dropna()
        return dict(last=round(float(h.iloc[-1]), 2), prevClose=prev_close(d, h.index[-1]), at=str(h.index[-1])[:16])
    except Exception:  # noqa: BLE001
        return None


def _size_buys(bridge, orders: list[dict], state: Path) -> list[str]:
    """The engine's size and stop for the buys, in place: Claude picks the bids, sizing.py the rest. One symbol is one
    position, however many bids it has. -> lines about the buys that came out at zero."""
    from . import sizing
    lines, groups = [], {}
    for o in orders:
        if str(o.get("action", "")).lower() == "buy" and o.get("limit"):
            groups.setdefault(str(o.get("symbol", "")).upper(), []).append(o)
    for sym, bids in groups.items():
        hints = [x["stop"] for x in bids if x.get("stop") is not None]
        try:
            res = sizing.ladder(state, sym, [float(x["limit"]) for x in bids], min(map(float, hints)) if hints else None,
                                getattr(getattr(bridge, "cfg", None), "live", None),
                                next((x["conviction"] for x in bids if x.get("conviction")), None))
        except Exception as e:  # noqa: BLE001
            res = dict(error=str(e))
        if res.get("error"):
            continue                                     # Claude's own size stays; the risk check judges it
        by = dict(zip(res["limits"], res["qtys"]))
        for x in bids:
            x.update(qty=by.get(round(float(x["limit"]), 2), 0), stop=res["stop"], _sized=res)
        if res["total"] == 0:
            lines.append(f"{sym}: not prepared — the risk budget (${res['riskUsd']:,.0f}) is smaller than one "
                         f"share's risk to the stop {res['stop']:.2f}")
    return lines


def _night_session(now: datetime) -> bool:
    """IBKR's overnight session: Sunday to Thursday from 20:00 New York, until 03:50."""
    if now.hour >= 20:
        return now.weekday() in (6, 0, 1, 2, 3)
    return now.weekday() < 5 and (now.hour, now.minute) < (3, 50)


def place_orders(bridge, orders: list[dict], question: str, state: Path, made: list | None = None) -> list[str]:
    """Turn the orders Claude prepared into real-money proposals. The risk check judges each one, and nothing is approved
    here. made: filled with the proposals that were created (a refused order is a line, not an order)."""
    bids = []                                            # one order per bid
    for o in orders:
        limits = o.get("limits") if str(o.get("action", "")).lower() == "buy" else None
        bids += [dict(o, limit=x, limits=None) for x in limits] if limits else [dict(o, limits=None)]
    orders = bids
    lines = [] if getattr(bridge, "keep_qty", False) else _size_buys(bridge, orders, state)
    stamp = datetime.now(ET).strftime("%H%M%S%f")
    rungs: dict[str, int] = {}
    ladder_usd: dict[str, float] = {}                    # each bid carries the total of its symbol: risk.py judges the
    for o in orders:                                     # smallest buy on the whole position
        if str(o.get("action", "")).lower() == "buy" and not o.get("skip"):
            try:
                s_ = str(o.get("symbol", "")).upper()
                ladder_usd[s_] = ladder_usd.get(s_, 0.0) + float(o.get("qty") or 0) * float(o.get("limit") or 0)
            except (TypeError, ValueError):
                pass
    for o in orders:
        act, sym = str(o.get("action", "")).lower(), str(o.get("symbol", "")).upper()
        try:
            qty, limit = int(float(o.get("qty") or 0)), round(float(o.get("limit") or 0), 2)
        except (TypeError, ValueError):
            continue
        if o.get("_sized") and qty < 1:
            continue                                     # a bid the engine sized to zero
        if o.get("skip"):
            continue                                     # a bid already working at IBKR, sized as part of the whole
        if not sym.replace("-", "").isalpha() or qty < 1 or limit <= 0 and act != "stop":
            lines.append(f"{sym or '?'}: skipped (incomplete order)")
            continue
        # The owner's tap on one bid sends the other bids of the same ladder. Claude's own orders get one ladder per call,
        # so that tap never covers a later order of the same stock.
        own = o.get("auto") or o.get("strategy") or (o.get("meta_extra") or {}).get("alert")
        meta = {"strategy": o.get("strategy") or "ask",
                "by": o.get("by") or "claude", "asked": not o.get("strategy"),
                "ladder": f"ask-{sym}-{datetime.now(ET).date().isoformat()}" + (f"-{stamp}" if own else ""),
                "ladderUsd": round(ladder_usd.get(sym, 0.0), 2),
                "ask": question[:200],
                "why": str(o.get("why") or "")[:200]}
        meta.update(o.get("meta_extra") or {})
        if act == "buy" and o.get("strategy") and o.get("auto"):     # several bids of one plan are one entry (risk.py)
            rungs[sym] = rungs.get(sym, 0) + 1
            meta["rung"] = rungs[sym]
        if o.get("auto") or meta.get("claude_decided"):  # Claude's own order: hands-off and exit priority must not read
            meta["auto"] = True                          # it as the owner's word
        base = dict(symbol=sym, qty=qty, account="live", purpose="sleeve", source="ask_claude",
                    rationale=(o.get("rationale") or f"Claude (Ask): {o.get('why') or ''}").strip(), meta=meta)
        if act == "buy":
            try:
                stop = round(float(o.get("stop")), 2)
            except (TypeError, ValueError):
                lines.append(f"{sym}: skipped (a buy needs a stop)")
                continue
            it = dict(base, type="stock_buy", limit=limit, stop=stop,
                      tif="GTC" if str(o.get("tif", "")).upper() == "GTC" else "DAY")
            if o.get("_sized"):
                from .stops import meta as stop_meta
                sz = o["_sized"]
                meta["stop"] = stop_meta(sz["policy"])
                meta["sized"] = {k: sz[k] for k in ("riskUsd", "riskPct", "total", "reasons")}
                it["rationale"] = (it["rationale"] + " · " + sz["why"])[:600]
        elif act == "sell":
            it = dict(base, type="stock_sell", limit=limit)
            if _night_session(datetime.now(ET)):         # a sale made at night goes out now, not at 04:00
                it["overnight"] = True
        elif act == "stop":
            try:
                st_ = round(float(o.get("stop")), 2)
            except (TypeError, ValueError):
                continue
            from . import protection
            prot = protection.of(state, getattr(bridge, "store", None)).get((True, sym))
            if protection.at_ibkr(prot) and not o.get("replace"):
                lines.append(f"{sym}: already protected — {prot['why']}. No new stop prepared "
                             f"(ask to replace it if you want a different level).")
                continue
            it = dict(base, type="stock_stop", stop=st_, limit=round(float(o.get("limit") or st_), 2))
        else:
            continue
        it.update(o.get("intent_extra") or {})
        p = bridge.propose(it)
        if p["status"] == "proposed":
            if made is not None:
                made.append(p)
            lines.append(f"{act.upper()} {qty} {sym} @ {limit if act != 'stop' else it['stop']:.2f} — "
                         + _goes(bridge, p))
        else:
            lines.append(f"{act.upper()} {qty} {sym}: refused by the risk check — {p.get('message') or 'see Orders'}")
    return lines


def _goes(bridge, p: dict) -> str:
    """Say whether the order needs the owner's tap or goes out on its own under a standing rule. This is a prediction;
    the autopilot's "Autopilot placed" push confirms."""
    try:
        m = p["intent"].get("meta") or {}
        if m.get("over_limit"):
            return "waits for your tap in Orders (" + "; ".join(m["over_limit"])[:160] + ")"
        if m.get("needs_tap") or m.get("tap_only"):
            return "waits for your tap in Orders"
        from .standing import check, is_buyback
        if is_buyback(p["intent"]):
            return "waits for your tap in Orders (buy-backs always do)"
        rule, why_not = check(bridge.cfg, bridge.store, p, datetime.now(ET))
        if rule and not why_not:
            return f"goes out on its own (standing '{rule}' rule) unless the checks at the one door refuse it"
        if rule and why_not:
            return f"waits for your tap in Orders ({why_not})"
    except Exception:  # noqa: BLE001
        pass
    return "waiting for your tap in Orders"


def ask(cfg, symbol: str, question: str = "", post=None, bridge=None, remote=None, image=None) -> dict:
    """A question from the app: one run of the agent with its tools (agent.py), saved for the chat's history."""
    from . import agent
    state = cfg.state_path
    general = str(symbol or "").upper() in GENERAL_WORDS
    sym = None if general else str(symbol).upper()
    q = question or ("What do you make of this picture?" if image else
                     "What's going on in the market and with my money today?" if general else
                     f"Should I buy {sym}?")
    res = agent.run(cfg, q, bridge=bridge, remote=remote, symbol=sym, post=post, image=image)
    ans = dict(symbol=sym or "GENERAL", question=q, answer=res["answer"],
               orders=sum(1 for x in res["actions"] if x.split(" ")[0] in ("BUY", "SELL", "STOP")) or len(res["actions"]),
               actions=res["actions"], tools=res["tools"], sources=[], at=datetime.now(ET).isoformat(timespec="minutes"),
               image=bool(image))
    hist = _load(state / "ai" / "answers.json", [])
    _save(state / "ai" / "answers.json", ([ans] + hist)[:30])
    return ans


# ---------------------------------------------------------------- 5. weekly evaluation
WEEKLY_SYSTEM = """You are the weekly evaluator of the owner's trading system (Vantage). Judge only from the data you get:
the result of each strategy against holding SPY, the number of closed trades behind it (under 15 is too early: say so
instead of naming winners), whether Claude's own reviews predicted what happened, and the risk (open risk, loss brake,
guard). No disclaimers.
Answer ONLY with JSON:
{"weekOf":"YYYY-MM-DD","headline":"one sentence","overall":"keep|adjust|pause","sampleNote":"...",
 "strategies":[{"name":"...","verdict":"keep|watch|cut","note":"1-2 sentences with numbers"}],
 "reviewerNote":"...","actions":["concrete, max 4"]}"""


def weekly(cfg, remote, log=print, post=None) -> dict:
    from . import brake
    state = cfg.state_path
    live = _load(state / "scorecard_live.json", {})
    ctx = dict(market=market(state), evidence=_load(state / "evidence" / "doc.json", {}), brake=brake.load(state),
               reviews=list(_load(state / "ai" / "reviews.json", {}).values())[-60:],
               scorecardLive=live.get("summary") or live.get("groups"))
    user = ("Data:\n" + json.dumps(ctx, default=str)[:30000]
            + f"\n\nToday: {datetime.now(ET):%Y-%m-%d}. Evaluate the week.")
    r = call(cfg, "weekly", cfg.ai.deep_model, WEEKLY_SYSTEM, user, max_tokens=5000, post=post)
    doc = parse_json(r["text"], dict)
    doc.update(by="claude-server", asOf=datetime.now(ET).isoformat(timespec="minutes"))
    if remote:
        remote.publish("evaluation", doc)
        remote.alert("Weekly: " + str(doc.get("headline", ""))[:100],
                     "; ".join(doc.get("actions") or [])[:600] or "Open Strategies", "PORTFOLIO", "normal", "review")
    _save(state / "ai" / "weekly.json", doc)
    log(f"ai weekly: {doc.get('overall')} · ${r['usd']:.2f}")
    return doc


# ---------------------------------------------------------------- status doc
def status_doc(cfg) -> dict:
    state = cfg.state_path
    u = usage(state)
    rv = _load(state / "ai" / "reviews.json", {})
    recent = sorted(rv.values(), key=lambda x: x.get("at", ""), reverse=True)[:12]
    b = {s: _load(state / "ai" / f"brief-{s}.json", {}) for s in ("am", "pm")}
    w = _load(state / "ai" / "weekly.json", {})
    return dict(
        asOf=datetime.now(ET).isoformat(timespec="minutes"), keySet=bool(saved_key()), enabled=cfg.ai.enabled,
        off=why_off(cfg),
        spend=dict(month=u["month"], usd=round(u["usd"], 2), cap=cfg.ai.monthly_usd, calls=u["calls"], jobs=u["jobs"]),
        models=dict(review=cfg.ai.review_model, brief=cfg.ai.brief_model, deep=cfg.ai.deep_model, fast=cfg.ai.fast_model),
        lastBrief={s: dict(at=d.get("asOf"), headline=d.get("headline")) for s, d in b.items() if d},
        reviews=recent, answers=_load(state / "ai" / "answers.json", [])[:10],
        weekly=dict(at=w.get("asOf"), headline=w.get("headline")) if w else None,
        jobs=["Reviews every real-money plan before you tap — one review per stock",
              "Brief 07:15 New York every weekday; 16:45 only when your names report, the market sells off or an alarm hits",
              "Headline filter: pushes only what's material for your names",
              "Ask Claude about any ticker",
              "Weekly evaluation Saturday 10:00"],
    )


def publish_status(cfg, remote):
    if remote:
        remote.publish("ai", status_doc(cfg))
