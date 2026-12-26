"""Protect: everything that protects money runs in its OWN process with a 5-second tick and a heartbeat, so a
slow or stuck watcher (a hung IBKR request, one bad row) can't take protection down with it.

What runs here (each tick, in this order):
  1. the owner's taps in the app (approve / reject / resize / reprice) and the urgent app buttons (Sell now,
     pause, resume, close everything) — seconds instead of up to a minute
  2. tempo meter + Claude's tripwires (tempo.py / tripwires.py)
  3. what the owner told Claude in the chat (chatops) and the working orders Claude cancelled
     (agentic.process_cancels)
  4. alerts on closing prices, sold options that were assigned, the swing desk (runs, triggers, exits)
  5. the emergency line outside regular hours, the stop chaser, one exit per holding (executor.py)
  6. every guard interval in market hours: the guard, the earnings gap guard (15:40), the crash protocol, sold options
     at risk of assignment, Claude's price alerts

Ownership: this process holds `.state/locks/protect.lock` for its whole life. The watcher runs these same jobs
itself only when it can take that lock — protect not deployed, crashed, or restarting — so they never run
twice and never stop. Orders: protect connects to IBKR with the watcher's client id (only the client that
placed an order may move or cancel it); locks.client_lock keeps the two to one connection at a time.
sentinel.sh restarts protect when its heartbeat (`.state/protect_heartbeat`) is older than 3 minutes.
CLI: `python -m ibkr_bridge protectd` (docker service `protect`; `protect` is the option-exit backfill).
"""
from __future__ import annotations

import json
import os
import time as _time
from datetime import datetime, time
from pathlib import Path

from .config import settings_file
from .store import ET, now_utc

TICK_HOT = 5          # s — open sessions, stressed tempo
TICK_IDLE = 15        # s — nights / weekends: tripwires, chat actions, taps still answered
TAPS_IDLE = 30        # s — how often taps + urgent requests are polled when idle (one RPC each)
HEARTBEAT = "protect_heartbeat"
STALE_S = 180         # heartbeat older than this = protect is stuck (sentinel restarts it)


# ---------------------------------------------------------------- ownership
def claim(state, wait: float = 0.0):
    """-> token when this process may run protection now (release it), else None (the protect process has it)."""
    from .locks import _HELD, acquire, protect_lock
    import sys
    key = str(protect_lock(state))
    if key in _HELD:                      # never stack up: one hold per process, released in one go
        return key
    return acquire(protect_lock(state), wait=wait, note=" ".join(sys.argv[1:3]))


def release(token):
    from .locks import release_all
    release_all(token)


def heartbeat_age(state) -> float | None:
    p = Path(state) / HEARTBEAT
    try:
        d = json.loads(p.read_text())
        return max(0.0, _time.time() - float(d.get("ts") or 0))
    except Exception:  # noqa: BLE001
        return None


def status(state) -> dict:
    """For get_system / the system check: is the protect process alive and how far along."""
    from .locks import held_elsewhere, protect_lock
    p = Path(state) / HEARTBEAT
    try:
        d = json.loads(p.read_text())
    except Exception:  # noqa: BLE001
        d = {}
    age = heartbeat_age(state)
    owned = held_elsewhere(protect_lock(state))
    return dict(running=bool(owned and age is not None and age < STALE_S), heartbeatAgeS=None if age is None else round(age),
                lockHeld=owned, lastTick=d.get("at"), tickS=d.get("tick"), lastGuard=d.get("guardAt"),
                errors=d.get("errors") or [])


# ---------------------------------------------------------------- the passes
def session_open(now: datetime) -> bool:
    """04:00-20:15 New York on trading days (extended hours included)."""
    from .remote import _tday
    et = now.astimezone(ET)
    return _tday(et) and time(4, 0) <= et.time() <= time(20, 15)


def taps_pass(bridge, remote, now, log) -> int:
    """App decisions + the urgent app buttons. -> how many handled."""
    from .remote import process, push
    from .live import URGENT_KINDS, process_requests
    n = 0
    try:
        for pid, st in process(bridge, remote, now):
            log(f"app decision {pid} -> {st}")
            n += 1
    except Exception as e:  # noqa: BLE001 — the decision stays pending and is retried next tick
        log(f"app decision waiting: {e}")
    try:
        made = process_requests(bridge, remote, now=now, only=URGENT_KINDS)
        for rid, st in made:
            log(f"app request {str(rid)[:8]} -> {st}")
        if made:
            n += len(made)
            push(bridge, remote, now)
            from .guardview import build as guard_doc
            remote.publish("guard", guard_doc(bridge, now))
    except Exception as e:  # noqa: BLE001
        log(f"urgent app requests skipped: {e}")
    return n


_LAST: dict[str, float] = {}
EVERY = dict(extstop=15, closealerts=300, assigned=300)      # s; the rest runs on every tick


def _due(name: str) -> bool:
    every = EVERY.get(name, 0)
    t = _time.time()
    if every and t - _LAST.get(name, 0.0) < every:
        return False
    _LAST[name] = t
    return True


def fast_pass(bridge, remote, now, log) -> dict:
    """Tripwires, cancels, chat actions, the swing desk, the emergency line, the stop chaser. -> {ext, hot}"""
    from .remote import push
    out = dict(ext=False, hot=False)
    try:                                           # a quiet order that still waits rings even if the watcher
        from . import quiet as _quiet              # is down (quiet.late_taps; one process at a time, once per order)
        _quiet.late_taps(bridge, remote, now, log=log)
    except Exception as e:  # noqa: BLE001
        log(f"late taps skipped: {e!r}")
    try:
        from .tempo import cycle as tempo_cycle
        tempo_cycle(bridge, remote, now, log=log)
    except Exception as e:  # noqa: BLE001
        log(f"tempo cycle skipped: {e!r}")
    try:
        from .agentic import process_cancels
        if process_cancels(bridge, remote, log=log):
            push(bridge, remote, now)
    except Exception as e:  # noqa: BLE001
        log(f"cancels skipped: {e}")
    try:
        from .chatops import process as chat_process
        if chat_process(bridge, remote, log=log):
            push(bridge, remote, now)
    except Exception as e:  # noqa: BLE001
        log(f"chat actions skipped: {e}")
    try:                                               # "closes above / below" alerts, after the close
        from .agent import check_close_alerts, close_window
        if close_window(now) is not None and _due("closealerts"):
            check_close_alerts(bridge.cfg.state_path, remote, log=log, bridge=bridge, now=now)
    except Exception as e:  # noqa: BLE001
        log(f"close alerts skipped: {e!r}")
    try:                                               # a sold option assigned -> one push (assignrisk.py)
        if _due("assigned"):
            from .assignrisk import check_assigned
            check_assigned(bridge, remote, now, log=log)
    except Exception as e:  # noqa: BLE001
        log(f"assignment watch skipped: {e!r}")
    try:                                               # the swing desk (swingdesk.py) — run slots,
        from . import swingdesk                        # plan triggers, orders for the owner's tap, plan exits for shares
        for line in swingdesk.cycle(bridge, remote, now, log=log):
            log(line)
    except Exception as e:  # noqa: BLE001
        log(f"swing desk skipped: {e!r}")
    try:                                               # emergency line outside regular hours
        from . import extstop
        for line in (extstop.cycle(bridge, remote, now, log=log) if _due("extstop") else []):
            log(line)
    except Exception as e:  # noqa: BLE001
        log(f"extstop skipped: {e!r}")
    try:
        from . import stopchase
        out["ext"] = stopchase.session(now) is not None
        for line in stopchase.run(bridge, remote, now=now, log=log):
            log(line)
    except Exception as e:  # noqa: BLE001
        log(f"stopchase skipped: {e!r}")
    try:                                               # one owner, one exit per holding: fix the board's dangers
        from . import executor
        if executor.cycle(bridge, remote, now, log=log):
            push(bridge, remote, now)
    except Exception as e:  # noqa: BLE001
        log(f"executor skipped: {e!r}")
    try:
        from .tempo import current as _tempo_now
        out["hot"] = (_tempo_now(bridge.cfg.state_path).get("level") or "calm") in ("stressed", "storm")
    except Exception:  # noqa: BLE001
        pass
    return out


def guard_pass(bridge, remote, now, log):
    """The market guard, every guard interval in market hours: alerts and ready-made closes when things go wrong, the
    earnings gap guard, the crash protocol, sold options at risk of assignment, price alerts."""
    from .remote import _tday, push
    try:
        from .guard import run as guard_run
        lg = lambda m: log(f"{now.astimezone(ET):%H:%M:%S} {m}")
        try:                                  # a failing watch never takes down the crash protocol or the alerts
            g = guard_run(bridge, remote, now, log=lg)
        except Exception as e:  # noqa: BLE001
            g = {"closes": []}
            lg(f"guard watch skipped: {e!r}")
            try:                              # one push a day, not every 2 min
                _gm = bridge.cfg.state_path / f"guard-failing-{now.astimezone(ET).date().isoformat()}"
                if not _gm.exists():
                    _gm.write_text(repr(e))
                    remote.alert("Guard failing", f"The guard watch crashed: {e!r}. The crash protocol "
                                 "and the alerts still run.", "SYSTEM", "high", "system", push=True)
            except Exception:  # noqa: BLE001
                pass
        try:                                  # 15:40 ET: swing positions out before their own earnings
            _etn = now.astimezone(ET)
            _mk = bridge.cfg.state_path / "gapguard" / f"done-{_etn.date().isoformat()}"
            if _tday(_etn) and (15, 40) <= (_etn.hour, _etn.minute) < (15, 58) and not _mk.exists():
                _mk.parent.mkdir(parents=True, exist_ok=True)
                _mk.write_text(_etn.isoformat(timespec="minutes"))
                from .gapguard import earnings as _gg_earn
                if _gg_earn(bridge, remote, now, log=lg).get("sold"):
                    bridge.autopilot(now=now)
        except Exception as e:  # noqa: BLE001
            lg(f"earnings gap guard skipped: {e!r}")
        try:                                  # market crash: sell before the stops (crash.py)
            from .crash import run as crash_run
            if crash_run(bridge, remote, now, log=lg).get("made"):
                bridge.autopilot(now=now)
        except Exception as e:  # noqa: BLE001
            lg(f"crash protocol skipped: {e!r}")
        try:                                  # sold options at risk of early assignment (assignrisk.py;
            from .assignrisk import run as assign_run   # afternoon slot only, once a day per leg)
            if assign_run(bridge, remote, now, log=lg).get("made"):
                bridge.autopilot(now=now)
        except Exception as e:  # noqa: BLE001
            lg(f"assignment check skipped: {e!r}")
        try:                                  # price alerts Claude set for the owner (agent.set_alert)
            from .agent import check_alerts
            check_alerts(bridge.cfg.state_path, remote, log=lg, bridge=bridge)
        except Exception as e:  # noqa: BLE001
            lg(f"alerts skipped: {e}")
        if g["closes"]:
            push(bridge, remote, now)
        from .guardview import build as guard_doc
        remote.publish("guard", guard_doc(bridge, now))
    except Exception as e:  # noqa: BLE001
        log(f"{now.astimezone(ET):%H:%M:%S} guard skipped: {e}")


# ---------------------------------------------------------------- the loop
def _fingerprint():
    files = [*Path(__file__).parent.glob("*.py"), *Path(__file__).parent.glob("strategy/*.py"), settings_file()]
    return tuple((str(f), f.stat().st_mtime if f.exists() else 0) for f in files)


_WAKE: dict = {}          # the Realtime tap listener's status (wake.py), shown in the heartbeat


def _beat(state, now, tick, guard_at, errors):
    try:
        p = Path(state) / HEARTBEAT
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(ts=_time.time(), at=now.isoformat(timespec="seconds"), pid=os.getpid(),
                                       tick=tick, guardAt=guard_at, errors=errors[-5:], wake=dict(_WAKE))))
        os.replace(tmp, p)
    except OSError:
        pass


def loop(bridge, remote, log=print):
    """The protect process. Exits when its code changes (docker restarts it on the new code)."""
    from .remote import market_hours, moved_to_server
    state = bridge.cfg.state_path
    if moved_to_server(state):
        log("the cloud server runs Vantage — protect stays idle here")
        while moved_to_server(state):
            _time.sleep(300)
        return
    errors: list[str] = []

    def raw(m):                           # the guard block stamps its own times
        log(m)
        _note(m)

    def lg(m):
        log(f"{now_utc().astimezone(ET):%H:%M:%S} {m}")
        _note(m)

    def _note(m):
        if str(m).startswith("protect:"):
            return
        if any(w in str(m) for w in ("skipped", "failed", "error", "waiting")):
            errors.append(f"{now_utc().astimezone(ET):%H:%M} {str(m)[:200]}")
            del errors[:-20]
            try:
                from .sysctl import note_error
                note_error(state, f"protect: {m}")
            except Exception:  # noqa: BLE001
                pass

    def _auto_push(title, body, ticker):
        try:
            remote.alert(title, body, ticker, "high", kind="orders", book="real", push=True)
        except Exception as e:  # noqa: BLE001
            lg(f"autopilot push failed: {e}")
    bridge.notify = _auto_push            # real-money autopilot actions ring, like in the watcher

    lg("protect: waiting for the watcher to hand over protection")
    token = None
    while token is None:                  # the watcher holds it for at most one loop
        token = claim(state, wait=60)
        _beat(state, now_utc(), None, None, errors)
    lg("protect: running (taps, tripwires, chat actions, swing desk, stop chaser, guard)")
    started = _fingerprint()
    guard_at, taps_at = 0.0, 0.0
    try:
        while True:
            if _fingerprint() != started:
                lg("protect: code/config changed — restarting to pick it up")
                return
            if moved_to_server(state):
                return
            now = now_utc()
            t = _time.time()
            open_ = session_open(now)
            gat = datetime.fromtimestamp(guard_at, tz=ET).isoformat(timespec="seconds") if guard_at else None
            _beat(state, now, "taps", gat, errors)          # a long pass that progresses keeps the heartbeat fresh
            if open_ or t - taps_at >= TAPS_IDLE:
                taps_at = t
                taps_pass(bridge, remote, now, lg)
            _beat(state, now, "fast", gat, errors)
            f = fast_pass(bridge, remote, now, lg)
            if bridge.cfg.guard.enabled and market_hours(now) and t - guard_at >= bridge.cfg.guard.interval_sec:
                guard_at = t
                _beat(state, now, "guard", gat, errors)
                guard_pass(bridge, remote, now, raw)
            tick = TICK_HOT if (open_ or f.get("ext") or f.get("hot")) else TICK_IDLE
            _beat(state, now, tick, datetime.fromtimestamp(guard_at, tz=ET).isoformat(timespec="seconds")
                  if guard_at else None, errors)
            from .wake import sleep as wake_sleep, shared as wake_shared
            if wake_sleep(remote, tick, log=lg):        # an app tap: handle it now, not at the next poll
                taps_at = 0.0
            try:
                w = wake_shared(remote)
                _WAKE.update(w.status() if w else {})
            except Exception:  # noqa: BLE001
                pass
    finally:
        release(token)
