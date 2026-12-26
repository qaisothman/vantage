"""IB Gateway health check for the server watchdog (deploy/watchdog.sh, cron every 10 minutes).

IBKR logs the gateway out every week (Sunday) and whenever the owner logs in elsewhere; the automatic
re-login can get stuck at the login screen. This connects to paper and (if enabled) live; after two
failed checks in a row it answers RESTART (the host script restarts the ib-gateway container) and
pushes "approve the IBKR login on your phone". At most one restart per hour (paper) / two hours (live).
"""
from __future__ import annotations

import json
import time
from datetime import datetime

from .store import ET


def _try(cfg, live: bool) -> bool:
    from .broker import IBKRBroker
    try:
        b = IBKRBroker(cfg, readonly=True, live=live)
        b.account_state()
        b.close()
        return True
    except Exception:  # noqa: BLE001
        return False


def check(cfg, remote) -> str:
    p = cfg.state_path / "health.json"
    st = json.loads(p.read_text()) if p.exists() else {}
    now = time.time()
    et = datetime.now(ET)
    from .mcal import is_trading_day
    # Trading days and Sundays (IBKR's weekly reset), 07:00-18:00 ET; not Saturdays (IBKR maintenance)
    weekday_hours = (is_trading_day(et) or et.weekday() == 6) and 7 <= et.hour < 18
    paper_ok = _try(cfg, False)
    live_ok = _try(cfg, True) if cfg.live.enabled else True
    st["paper_fail"] = 0 if paper_ok else st.get("paper_fail", 0) + 1
    st["live_fail"] = 0 if live_ok else st.get("live_fail", 0) + 1
    since = now - st.get("last_restart", 0)
    restart = (st["paper_fail"] >= 2 and since > 3600) or (st["live_fail"] >= 2 and weekday_hours and since > 7200)
    if restart:
        st["last_restart"] = now
        try:
            if remote:
                remote.alert("IBKR login needed — approve on your phone",
                             ("Paper and real accounts" if not paper_ok else "The real account") +
                             " disconnected from the server; it's logging in again now. Approve the IBKR Mobile prompt.",
                             "IBKR", "high", "system")
        except Exception:  # noqa: BLE001
            pass
    st["checked"] = et.isoformat(timespec="minutes")
    st["paper_ok"], st["live_ok"] = paper_ok, live_ok
    p.write_text(json.dumps(st, indent=1))
    return ("RESTART " if restart else "OK ") + f"paper={'up' if paper_ok else 'down'} live={'up' if live_ok else 'down'}"


LOGIN_FILE = "gateway_login_request.json"


def request_login(state, by: str = "Owner (app)") -> str:
    """The owner's tap in the app: ask the host sentinel (cron, every minute) to restart the gateway, which makes
    IBKR send the login approval to their phone. At most once per 10 minutes (a second tap while one is pending
    just waits)."""
    from pathlib import Path
    p = Path(state) / LOGIN_FILE
    now = time.time()
    try:
        old = json.loads(p.read_text())
    except Exception:  # noqa: BLE001
        old = {}
    done = Path(state) / "gateway_login_done.json"
    try:
        last = json.loads(done.read_text()).get("ts", 0)
    except Exception:  # noqa: BLE001
        last = 0
    if old and now - old.get("ts", 0) < 600:
        return "Already logging in — approve the IBKR prompt on your phone (it arrives within ~2 minutes)."
    if now - last < 600:
        return ("The server just logged in again a few minutes ago — approve the IBKR prompt on your phone. "
                "If nothing arrived, try again in 10 minutes.")
    p.write_text(json.dumps(dict(ts=now, at=datetime.now(ET).isoformat(timespec="seconds"), by=by)))
    return ("Logging in to IBKR now — within ~2 minutes IBKR Key on your phone asks you to approve. "
            "Prices and orders come back a minute after you approve.")
