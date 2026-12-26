"""Scan now: a full run of the swing desk, started from the app.

bridge_requests kind 'scan' -> live.process_requests -> start(): at most one full run every GAP_MIN minutes, scheduled runs
and runs asked for in the chat included. It starts `python -m ibkr_bridge scannow --rid X`, which runs the desk and answers
the request. New plans ring by themselves; a scan that finds nothing leaves one silent message. A scan never orders anything.
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from .store import ET

GAP_MIN = 20


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def _desk(state) -> Path:
    p = Path(state) / "swingdesk"
    p.mkdir(parents=True, exist_ok=True)
    return p


def last_full_run_min(state, now: datetime | None = None) -> float | None:
    """Minutes since the last full run (finished, or started from the app or the chat and still going)."""
    now = now or datetime.now(ET)
    runs = (_load(_desk(state) / "plans.json", {}) or {}).get("runs") or []
    started = _load(_desk(state) / "chat_runs.json", [])
    started = [r for r in started if isinstance(r, dict)] if isinstance(started, list) else []
    ages = []
    for r in list(runs) + started:
        if not isinstance(r, dict) or r.get("only"):
            continue
        try:
            t = datetime.fromisoformat(str(r["at"]))
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
            ages.append((now - t).total_seconds() / 60)
        except (KeyError, TypeError, ValueError):
            pass
    ages = [a for a in ages if a >= -1]
    return min(ages) if ages else None


def start(cfg, rid: str, now: datetime | None = None, spawn=None) -> tuple[str, str]:
    """-> (request status, message). 'pending' = a scan process was started and answers the request itself."""
    state = Path(cfg.state_path)
    now = now or datetime.now(ET)
    try:
        from . import sysctl
        if not sysctl.module_on(state, "swingdesk"):
            return "done", "The swing desk is switched off in Controls. Turn it on to scan."
    except Exception:  # noqa: BLE001
        pass
    if _desk_busy(state):
        return "done", "The swing desk is busy right now. Try again in a few minutes."
    age = last_full_run_min(state, now)
    if age is not None and age < GAP_MIN:
        return "done", (f"The swing desk ran {max(0, round(age))} min ago. Its plans are in the list. "
                        f"Next scan in {max(1, round(GAP_MIN - age))} min.")
    mk = _desk(state) / "chat_runs.json"
    started = _load(mk, [])
    started = [r for r in started if isinstance(r, dict)] if isinstance(started, list) else []
    try:
        (spawn or _spawn)(state, rid)
    except Exception as e:  # noqa: BLE001
        return "error", f"The scan couldn't start ({e})"
    try:
        mk.write_text(json.dumps((started + [dict(at=now.astimezone(timezone.utc).isoformat(timespec="seconds"),
                                                  only=None, by="app scan")])[-20:]))
    except OSError:
        pass
    return "pending", "Scanning the watch list. This takes a few minutes."


def _desk_busy(state) -> bool:
    """A run holds the desk's lock."""
    import fcntl
    try:
        with open(_desk(state) / "run.lock", "w") as lk:
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(lk, fcntl.LOCK_UN)
    except OSError:
        return False
    return False


def _spawn(state, rid: str) -> None:
    subprocess.Popen([sys.executable, "-m", "ibkr_bridge", "scannow", "--rid", str(rid)],
                     stdout=open(_desk(state) / "run.log", "a"), stderr=subprocess.STDOUT, start_new_session=True,
                     cwd=str(Path(__file__).resolve().parent.parent))


DID_NOT_RUN = ("failed", "Claude failed", "a desk run is going", "the swing desk is switched off", "no history")


def summary(result: str) -> str:
    """The result line of swingdesk.run_job in plain words."""
    if result.startswith(DID_NOT_RUN):
        return f"The scan didn't finish: {result}"
    if result.startswith(("0 new", "no setup")):
        return "Scan done: no new setup worth a plan."
    if " new (" in result:
        n, rest = result.split(" new (", 1)
        names = rest.split(")", 1)[0]
        return f"Scan done: {n} new plan{'s' if n != '1' else ''}: {names}. Each rings you when its entry trades."
    return f"Scan done: {result[:200]}."


def run(cfg, remote, rid: str | None = None, run_job=None, log=print) -> str:
    """The scan process: the desk's run, then the answer to the request."""
    from . import swingdesk
    try:
        result = str((run_job or swingdesk.run_job)(cfg, remote, slot="scan", log=log))
    except Exception as e:  # noqa: BLE001
        result = f"failed: {e}"
    msg, ran = summary(result), not result.startswith(DID_NOT_RUN)
    if remote is None:
        return msg
    if rid:
        try:
            remote.request_done(rid, "done" if ran else "error", msg, None)
        except Exception as e:  # noqa: BLE001
            log(f"scan: request not answered ({e})")
    nothing = " new (" not in result or result.startswith("0 new")
    if ran and nothing:
        try:
            remote.alert("Scan done: nothing new", msg, "SCAN", "normal", "orders", book="real", push=False, route=False)
        except Exception as e:  # noqa: BLE001
            log(f"scan: message not sent ({e})")
    return msg
