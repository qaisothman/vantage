"""What `~/vantage/status.sh` shows from inside the containers: the connections, Claude, the real account.
Reads only: no order, no message to the app, no change to the health counters."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from .store import now_utc


def ibkr(cfg, live: bool) -> tuple[str, str]:
    from .broker import IBKRBroker
    try:
        b = IBKRBroker(cfg, readonly=True, live=live)
        try:
            b.account_state()
        finally:
            b.close()
        return "ok", "connected"
    except Exception as e:  # noqa: BLE001
        return "FAIL", f"no connection ({str(e)[:120]}): ~/vantage/login.sh" + (" --real" if live else "")


def database(remote) -> tuple[str, str]:
    if remote is None:
        return "FAIL", "remote.json is missing: run tools/setup_database.py, then deploy/setup.sh"
    try:
        remote.decisions()
        return "ok", "answers"
    except Exception as e:  # noqa: BLE001
        return "FAIL", str(e)[:200]


def heartbeats(state: Path, now: datetime) -> tuple[str, str]:
    """The watcher and the protect process each write a file on every round. An old file = a stuck process."""
    late = []
    for name, limit in (("watch", 360), ("protect", 180)):          # seconds; sentinel.sh restarts it at the same age
        try:
            age = now.timestamp() - (state / f"{name}_heartbeat").stat().st_mtime
            if age > limit:
                late.append(f"{name} stopped {age / 60:.0f} minutes ago")
        except OSError:
            late.append(f"{name} has not started")
    return ("FAIL", "; ".join(late)) if late else ("ok", "watch and protect are on time")


def claude(cfg) -> tuple[str, str]:
    from .ai import why_off
    why = why_off(cfg)
    return ("off", why) if why else ("ok", "on, this version has passed its cases")


def paper_check(cfg) -> tuple[str, str]:
    from .papercheck import last
    ok, text = last(cfg.state_path)
    return ("ok", text) if ok else ("FAIL" if cfg.live.enabled else "off", f"{text}: ~/vantage/paper-check.sh")


def rows(cfg, remote, now: datetime | None = None) -> list[tuple[str, str, str]]:
    now = now or now_utc()
    out = [("IBKR paper", *ibkr(cfg, False)), ("Database", *database(remote)),
           ("Heartbeats", *heartbeats(cfg.state_path, now)),
           ("Paper check", *paper_check(cfg)), ("Claude", *claude(cfg))]
    if cfg.live.enabled:
        out.append(("IBKR real", *ibkr(cfg, True)))
        free = [k for k in ("exits", "ladders", "claude") if getattr(cfg.standing, k)]
        out.append(("Real account", "ok", f"on: goes out without your tap: {', '.join(free)} (standing.sh)" if free else
                    "on: every new trade waits for your tap"))
    else:
        out.append(("Real account", "off", "off"))
    return [(state, name, text) for name, state, text in out]


def show(cfg, remote) -> int:
    r = rows(cfg, remote)
    for state, name, text in r:
        print(f"  {state:<5} {name:<16} {text}", flush=True)
    return int(any(state == "FAIL" for state, _, _ in r))
