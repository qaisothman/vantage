"""System controls: lets Claude and the owner run the system itself, not only the orders.

Agent tools get_system / set_switch / set_limit / run_job / restart_service; system problems are routed to
Claude's dispatcher so it can fix them on its own:

  switches  a part of the real-money system OFF / ON: a strategy (swingdesk, claude, reentry...), hedges, or a module
            below. A strategy that is OFF makes no new real-money openings (Bridge._check); exits, stops and the
            owner's own asks are never blocked. Claude may turn a part OFF on its own judgement (that cuts risk) and
            back ON when Claude itself turned it off; a part the owner turned off comes back only on the owner's
            word. Protection can only be switched off on the owner's word.
  limits    newNames (new system positions a week): Claude may LOWER it on its own; raising it needs the owner's
            word and never passes the hard cap.
  jobs      run any compute / proposal job now (see JOBS): they only read, write docs or create proposals;
            orders are placed by the watcher's autopilot (only the placing IBKR client can change an order
            later).
  services  restart the watcher, the protect process or the price stream (never IB Gateway: its re-login
            needs the owner's phone). The server's watchdog (cron, every 10 min) carries it out, at most
            once an hour per service.
  health    snapshot(): the system check (jobhealth), heartbeats, stream / gateway, recent errors the
            watcher logged, AI spend, switches + limits, desk / agentic queue.
Reserved for the owner, by design: going live and the standing approvals (the server's ibkr.json, the
owner's scripts), moving money, the IBKR login, and the hard limits of LiveConfig (risk per trade, the loss brake, no
naked options).
State .state/ai/sysctl.json, restart requests .state/restart_request.json, watcher errors
.state/watch_errors.json.
"""
from __future__ import annotations

import fcntl
import json
import subprocess
import sys
import time as _time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .store import ET
from .owner import NeedsOwner, owner_ask as _owner_ask
from .files import Unreadable, read, write

OPENINGS = ("stock_buy", "option_buy", "csp_open", "put_spread_open", "cc_open", "debit_spread_open")
FEATURES = {"hedge": lambda it, m: bool(m.get("hedge"))}
# The automatic parts that act on existing holdings, and Claude's roles, each with its own switch. OFF = that
# module skips its run (module_on() at its entry).
# group: protect (sells / stop moves on holdings), claude (Claude's automatic roles).
MODULES = {
    "stop_check": dict(title="Stop check", group="protect",
                       what="Twice a day: sizes each holding's stop to its volatility and your account."),
    "fixer": dict(title="Positions fixer", group="protect",
                  what="Adds a stop to a holding that has none; trims stops that cover more shares than you hold."),
    "earnings_exit": dict(title="Earnings exit", group="protect",
                          what="15:40 ET: sells swing trades and bought options that report tonight."),
    "overnight_trim": dict(title="Overnight trim", group="protect",
                           what="On a severe night: trims the holdings that fall most."),
    "crash": dict(title="Crash / shock protocol", group="protect", emergency=True,
                  what="The market or the futures fall hard: Claude decides what to sell, and what to buy back after."),
    "stop_chaser": dict(title="Gap stop-chaser", group="protect", emergency=True,
                        what="A stop that gapped through its limit gets re-priced so it actually sells."),
    "night_stop": dict(title="Overnight stop", group="protect", emergency=True,
                       what="20:00–04:00: sells through IBKR's overnight venue when a real trade is under your stop."),
    "dispatcher": dict(title="Claude acts on alerts", group="claude",
                       what="Tripwires, news, market moves: Claude decides and acts. Off = plain notifications."),
    "checkins": dict(title="Claude check-ins", group="claude",
                     what="Claude looks at the session on a cadence set by how busy it is."),
    "rounds": dict(title="Decision rounds", group="claude",
                   what="Three times a day the strongest Claude decides every holding: hold, trim, sell or raise the stop."),
    "swingdesk": dict(title="Swing desk", group="claude",
                      what="Finds the setups of the strategy twice a day, and Claude judges them. A good one becomes "
                           "an order that waits for your tap, and the plan runs the exits."),
    "desk": dict(title="Claude's desk", group="claude",
                 what="Strategy ideas go to Claude first (take / wait / drop). Off = they go straight to review."),
}
PROTECTION = {"hedge"} | {k for k, v in MODULES.items() if v["group"] == "protect"}
LIMITS = {"newNames": dict(default=3, hard=10, low=0, what="new system positions a week on real money")}
SERVICES = ("watch", "stream", "protect")
RESTART_EVERY_S = 3600

# name -> argv after `python -m ibkr_bridge` ({sym} = the ticker Claude names)
JOBS = {
    "brief_am": ["ai", "brief", "am"], "brief_pm": ["ai", "brief", "pm"], "weekly": ["ai", "weekly"],
    "reviews": ["ai", "review"], "desk": ["desk"], "nightly": ["nightly"],
    "indicators": ["indicators"], "events": ["events"], "overnight": ["overnight", "--quiet"],
    "headlines": ["newsfeed", "--quiet"], "lists": ["lists"], "analysis": ["analysis", "{sym}"], "chain": ["chain", "{sym}"],
    "journal": ["journal"], "evidence": ["evidence"], "sleeves": ["sleeves"],
    "stopaudit_preview": ["stopaudit", "--dry"], "drill": ["drill"], "jobhealth": ["jobhealth", "--quiet"],
}
JOB_TIMEOUT_S = 160


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def _path(state) -> Path:
    p = Path(state) / "ai" / "sysctl.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


@contextmanager
def _edit(state):
    p = _path(state)
    with open(p.with_suffix(".lock"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            st = read(p, {})                     # damaged: refuse to change it, or every other switch would be lost
            st.setdefault("switches", {})
            st.setdefault("limits", {})
            st.setdefault("log", [])
            yield st
            st["log"] = st["log"][-100:]
            write(p, json.dumps(st, indent=1, default=str))
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def load(state) -> dict:
    """Raises files.Unreadable when the file is damaged: "nothing is switched off" would be a guess."""
    st = read(_path(state), {})
    st.setdefault("switches", {})
    st.setdefault("limits", {})
    return st


def _now() -> str:
    return datetime.now(ET).isoformat(timespec="minutes")


def _is_owner(by: str) -> bool:
    from .owner import is_owner
    return is_owner(by)


def _tapped(by: str) -> bool:
    from .yourcall import app_tap
    return app_tap(by)


# ------------------------------------------------------------------ switches
def parts_of(intent: dict) -> list[str]:
    """Which switches an opening belongs to (strategy name + features)."""
    m = intent.get("meta") or {}
    out = [n for n, f in FEATURES.items() if f(intent, m)]
    try:
        from .scorecard import strategy_of
        s = strategy_of(intent)
    except Exception:  # noqa: BLE001
        s = None
    for s_ in (s, m.get("strategy")):
        if s_ == "hedge":                       # the feature above decides
            continue
        if s_ and s_ not in out:
            out.append(str(s_))
    return out


def _active(sw: dict, now: datetime | None = None) -> bool:
    if sw.get("on", True):
        return False
    until = sw.get("until")
    if until:
        try:
            if (now or datetime.now(ET)) >= datetime.fromisoformat(until):
                return False
        except (TypeError, ValueError):
            pass
    return True


def part_off(state, part: str, now: datetime | None = None) -> bool:
    try:
        sw = load(state)["switches"].get(part)
        return bool(sw) and _active(sw, now)
    except Exception:  # noqa: BLE001 — unreadable: violation() refuses new buys, everything else goes on
        return False


def violation(state, intent: dict, now: datetime | None = None) -> str | None:
    """A NEW real-money opening of a part that is switched off -> why it's refused. Exits, stops and the
    owner's asks pass."""
    if intent.get("account") != "live" or intent.get("type") not in OPENINGS:
        return None
    m = intent.get("meta") or {}
    if _owner_ask(m) or m.get("kill_request"):
        return None
    sws = load(state)["switches"]
    for part in parts_of(intent):
        sw = sws.get(part)
        if sw and _active(sw, now):
            who = "Owner" if _is_owner(sw.get("by")) else "Claude"
            return (f"{part} is switched OFF by {who}" + (f" until {sw['until'][:16]}" if sw.get("until") else "")
                    + (f": {sw.get('why')}" if sw.get("why") else ""))
    return None


def set_switch(state, part: str, on: bool, by: str, why: str = "", hours: float | None = None) -> str:
    part = str(part or "").strip().lower()
    if not part:
        raise ValueError("which part? a strategy name or one of " + ", ".join(FEATURES))
    tapped = _tapped(by)
    with _edit(state) as st:
        cur = st["switches"].get(part) or {}
        if not on:
            if part in PROTECTION and not tapped:
                raise NeedsOwner(f"{part} is protection — only the owner can switch it off")
            if part not in MODULES and part not in FEATURES and not part.replace("_", "").isalnum():
                raise ValueError(f"unknown part {part!r}")
            until = ((datetime.now(ET) + timedelta(hours=float(hours))).isoformat(timespec="minutes")
                     if hours else None)
            st["switches"][part] = dict(on=False, by=by, why=str(why)[:300], at=_now(), until=until)
            line = f"{part} OFF" + (f" for {float(hours):g} h" if hours else "") + (f" — {why}" if why else "")
        else:
            if cur and not cur.get("on", True) and _is_owner(cur.get("by")) and not tapped:
                raise NeedsOwner(f"the owner switched {part} off ({cur.get('why') or 'no reason given'}) — only their tap "
                                 f"turns it back on")
            if part not in FEATURES and part in cuts(state) and not tapped:
                raise NeedsOwner(f"the report card cut {part} — only the owner can bring it back")
            st["switches"].pop(part, None)
            line = f"{part} ON" + (f" — {why}" if why else "")
        st["log"].append(dict(at=_now(), by=by, what=line))
    return line


def cuts(state) -> dict:
    """Strategies the report card cut (report.save_cuts -> .state/evidence/cut.json)."""
    c = _load(Path(state) / "evidence" / "cut.json", {}) or {}
    return {k: v for k, v in c.items() if isinstance(v, dict)} if isinstance(c, dict) else {}


def module_on(state, name: str, now: datetime | None = None) -> bool:
    """Is this module running? (False only when switched OFF and not expired.) Never raises."""
    try:
        sw = load(state)["switches"].get(name)
        return not (sw and _active(sw, now))
    except Exception:  # noqa: BLE001
        return True


def controls_doc(state, store=None, cfg=None) -> dict:
    """Everything the app's Controls screen shows: kill switch, hands-off, modules, strategies, features, limits."""
    state = Path(state)
    try:
        st = load(state)
    except Unreadable as e:                       # the pause button and the kill switch below still show and work
        st = dict(switches={}, limits={}, log=[dict(at=_now(), by="system", what=f"{e}: no new real-money buys")])
    sws = st["switches"]
    cut = cuts(state)

    def row(key, title, what, group, **extra):
        sw = sws.get(key) or {}
        off = bool(sw) and _active(sw)
        return dict(key=key, title=title, what=what, group=group, on=not off,
                    by=("Owner" if _is_owner(sw.get("by")) else "Claude") if off else None,
                    why=sw.get("why") if off else None, until=sw.get("until") if off else None,
                    at=sw.get("at") if off else None, cut=key in cut, **extra)

    mods = [row(k, v["title"], v["what"], v["group"], emergency=bool(v.get("emergency"))) for k, v in MODULES.items()]
    feats = [row("hedge", "Hedges", "Bought index puts that offset your stocks: Claude or you can propose one.", "protect")]
    try:
        from .scorecard import label_of
    except Exception:  # noqa: BLE001
        label_of = None
    names = list(getattr(getattr(cfg, "live", None), "strategies", None) or [])
    for k in list(sws) + list(cut):
        if k not in names and k not in MODULES and k not in FEATURES:
            names.append(k)
    strats = []
    for n in names:
        if n in ("hedge", "ask") or n in MODULES:      # a row of its own above; the owner's orders have no switch
            continue
        try:
            title = label_of(n) if label_of else n
        except Exception:  # noqa: BLE001
            title = n
        strats.append(row(n, str(title or n), "New real-money buys from this strategy.", "strategy"))
    hands = {}
    try:
        from . import handsoff
        snap = _load(state / "ibkr_live_snapshot.json", {})
        held = []
        for p in snap.get("all_positions") or []:
            sym = str(p.get("symbol") or "").upper()
            if float(p.get("qty") or 0) > 0 and sym and sym not in held:
                held.append(sym)
        d = handsoff.load(state)
        hands = dict(mine=d.get("mine") or {"on": False},
                     holdings=[dict(symbol=s, on=bool((d["symbols"].get(s) or {}).get("on")),
                                    yours=handsoff.opened_by_owner(store, s, state),
                                    covered=bool(handsoff.active(state, s, store))) for s in held],
                     note="The stop already at IBKR stays and still fires. Crash protocol, gap stop-chaser and the "
                          "overnight stop still act. Your own Sell / asks still go through.")
    except Exception:  # noqa: BLE001
        pass
    kill = {}
    try:
        from . import control
        kill = control.load(state)
    except Exception:  # noqa: BLE001
        pass
    lims = [dict(key=k, value=limit(state, k), default=LIMITS[k]["default"], hard=LIMITS[k]["hard"],
                 low=LIMITS[k]["low"], what=LIMITS[k]["what"]) for k in LIMITS]
    try:
        from .changes import waiting
        ask = [{k: r[k] for k in ("id", "text", "why", "at")} for r in waiting(state)]
    except Unreadable:
        ask = []
    return dict(asOf=datetime.now(timezone.utc).isoformat(timespec="seconds"), waiting=ask, handsOff=hands, modules=mods,
                features=feats, strategies=strats, limits=lims, kill=kill, log=st.get("log", [])[-15:])


def publish_controls(state, remote, store=None, cfg=None) -> dict:
    d = controls_doc(state, store, cfg)
    if remote is not None:
        remote.publish("controls", d)
    return d


def apply_request(state, note: dict, by: str = "Owner (app)", remote=None) -> str:
    """App request kind 'control': {'what': 'switch'|'handsoff'|'limit'|'change', ...} — the owner's tap."""
    what = str(note.get("what") or "")
    if what == "change":                          # a change Claude prepared in the chat (changes.py)
        from . import changes
        return changes.answer(state, str(note.get("id") or ""), bool(note.get("on")), remote)
    if what == "handsoff":
        from . import handsoff
        return handsoff.apply_request(state, note, by=by)
    if what == "switch":
        return set_switch(state, str(note.get("key") or ""), bool(note.get("on")), by,
                          str(note.get("why") or "from the Controls screen"), note.get("hours"))
    if what == "limit":
        return set_limit(state, str(note.get("key") or ""), float(note.get("value")), by, "from the Controls screen")
    raise ValueError(f"unknown control {what!r}")


# ------------------------------------------------------------------ limits
def limit(state, name: str):
    spec = LIMITS[name]
    try:
        v = load(state)["limits"].get(name)
    except Unreadable:                            # violation() refuses every new buy meanwhile
        return spec["default"]
    try:
        v = float(v["value"]) if isinstance(v, dict) else (float(v) if v is not None else None)
    except (TypeError, ValueError):
        v = None
    if v is None:
        return spec["default"]
    v = max(spec["low"], min(spec["hard"], v))
    return int(v) if name == "newNames" else v


def set_limit(state, name: str, value: float, by: str, why: str = "") -> str:
    if name not in LIMITS:
        raise ValueError(f"unknown limit {name} (one of {', '.join(LIMITS)})")
    spec = LIMITS[name]
    v = float(value)
    if not spec["low"] <= v <= spec["hard"]:
        raise ValueError(f"{name} must be between {spec['low']:g} and the hard cap {spec['hard']:g}")
    cur = limit(state, name)
    if v > cur and not _tapped(by):
        raise NeedsOwner(f"raising {name} ({cur:g} -> {v:g}) adds risk — only the owner's tap does it")
    with _edit(state) as st:
        st["limits"][name] = dict(value=v, by=by, why=str(why)[:300], at=_now())
        line = f"{name} {cur:g} -> {v:g} ({spec['what']})" + (f" — {why}" if why else "")
        st["log"].append(dict(at=_now(), by=by, what=line))
    return line


def live_cfg(state, lc):
    """LiveConfig with the new-names limit from the controls applied (a higher one only when it was set there)."""
    try:
        from dataclasses import replace
        n = limit(state, "newNames")
        if n < int(lc.max_new_week) or load(state)["limits"].get("newNames"):        # raised only by the owner's tap
            return replace(lc, max_new_week=int(n))
    except Exception:  # noqa: BLE001
        pass
    return lc


# ------------------------------------------------------------------ jobs + services
def run_job(state, name: str, symbol: str | None = None, timeout: float = JOB_TIMEOUT_S, runner=None) -> dict:
    if name not in JOBS:
        raise ValueError(f"unknown job {name}")
    argv = list(JOBS[name])
    if any("{sym}" in a for a in argv):
        s = str(symbol or "").upper().strip()
        if not s or len(s) > 10 or not s.replace("-", "").replace(".", "").isalnum():
            raise ValueError(f"{name} needs a ticker")
        argv = [a.replace("{sym}", s) for a in argv]
    cmd = [sys.executable, "-m", "ibkr_bridge", *argv]
    t0 = _time.time()
    if runner is not None:
        code, out = runner(cmd)
    else:
        try:
            r = subprocess.run(cmd, cwd=str(Path(__file__).resolve().parent.parent), capture_output=True, text=True,
                               timeout=timeout)
            code, out = r.returncode, (r.stdout or "") + (r.stderr or "")
        except subprocess.TimeoutExpired as e:
            code = -1
            out = f"still running after {timeout:.0f}s (it keeps going in the background): " + str(e.stdout or "")[-500:]
    res = dict(job=name, ok=code == 0, code=code, seconds=round(_time.time() - t0, 1), tail=str(out)[-1800:])
    with _edit(state) as st:
        st.setdefault("jobs", []).append(dict(at=_now(), job=name, ok=res["ok"], seconds=res["seconds"]))
        st["jobs"] = st["jobs"][-50:]
    return res


def request_restart(state, service: str, why: str, by: str) -> str:
    if service not in SERVICES:
        raise ValueError(f"only {', '.join(SERVICES)} can be restarted from here (IB Gateway needs the owner's phone)")
    p = Path(state) / "restart_request.json"
    req = _load(p, {}) or {}
    done = load(state).get("restarted", {})
    last = done.get(service)
    if last and _time.time() - float(last) < RESTART_EVERY_S:
        raise ValueError(f"{service} was restarted less than an hour ago — check get_system instead")
    req[service] = dict(why=str(why)[:200], by=by, at=_now())
    write(p, json.dumps(req))
    with _edit(state) as st:
        st.setdefault("restarted", {})[service] = _time.time()
        st["log"].append(dict(at=_now(), by=by, what=f"restart {service} requested — {why}"))
    return f"{service} restart requested (the server's watchdog does it within 10 minutes): {why}"


# ------------------------------------------------------------------ watcher errors
ERROR_WORDS = ("skipped", "failed", "error", "refused", "traceback", "couldn't", "timeout", "waiting for ib gateway")


def note_error(state, line: str):
    """The watcher's log lines that look like trouble -> a small ring Claude can read (docker logs it can't)."""
    low = str(line).lower()
    if not any(w in low for w in ERROR_WORDS):
        return
    p = Path(state) / "watch_errors.json"
    try:
        rows = _load(p, [])
        rows.append(dict(at=datetime.now(ET).isoformat(timespec="seconds"), line=str(line)[:400]))
        write(p, json.dumps(rows[-300:]))
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------------ health
def _age_min(p: Path) -> float | None:
    try:
        return round((_time.time() - Path(p).stat().st_mtime) / 60, 1)
    except OSError:
        return None


def _protect_status(state) -> dict:
    """The protect process (protect.py): taps, tripwires, stops, guard. Down = the watcher runs them itself."""
    try:
        from .protect import status
        return status(state)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:200]}


def snapshot(state) -> dict:
    state = Path(state)
    jh = _load(state / "jobhealth" / "doc.json", {})
    errs = _load(state / "watch_errors.json", [])
    st = load(state)
    out = dict(
        nowNewYork=datetime.now(ET).strftime("%a %d %b %H:%M"),
        systemCheck=dict(ok=jh.get("ok"), checked=jh.get("checked"), problems=jh.get("problems"),
                         headline=jh.get("headline")),
        heartbeats=dict(watcherMin=_age_min(state / "watch_heartbeat"),
                        streamMin=_age_min(state / "stream" / "quotes.json"),
                        snapshotMin=_age_min(state / "ibkr_live_snapshot.json"),
                        journalMin=_age_min(state / "journal" / "fills.json"),
                        protectMin=_age_min(state / "protect_heartbeat")),
        recentErrors=errs[-25:],
        switches={k: v for k, v in st["switches"].items() if not v.get("on", True)},
        limits={k: dict(value=limit(state, k), default=LIMITS[k]["default"], hard=LIMITS[k]["hard"],
                        set=st["limits"].get(k)) for k in LIMITS},
        controlLog=st.get("log", [])[-10:], jobsRun=st.get("jobs", [])[-8:],
        restartPending=_load(state / "restart_request.json", {}),
        protect=_protect_status(state),
        jobsYouCanRun=sorted(JOBS), partsYouCanSwitch=sorted(FEATURES) + sorted(MODULES) + ["<any strategy name>"],
    )
    try:
        from . import control
        out["killSwitch"] = control.load(state)
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import tempo
        out["tempo"] = {k: tempo.doc(state).get(k) for k in ("level", "session", "cadence")}
    except Exception:  # noqa: BLE001
        pass
    try:
        u = _load(state / "ai" / "usage.json", {})
        out["aiSpend"] = dict(month=u.get("month"), usd=u.get("usd"), today=(u.get("days") or {}).get(
            datetime.now(ET).date().isoformat()))
    except Exception:  # noqa: BLE001
        pass
    try:                                            # the dispatcher's gatekeeper (gate.py)
        from . import gate
        out["gatekeeper"] = gate.report(state)
    except Exception:  # noqa: BLE001
        pass
    try:
        out["agenticQueue"] = len(_load(state / "agentic" / "queue.json", []))
        d = _load(state / "desk" / "log.json", [])
        out["deskLast"] = d[-1] if d else None
    except Exception:  # noqa: BLE001
        pass
    out["cutByReportCard"] = cuts(state)
    return out
