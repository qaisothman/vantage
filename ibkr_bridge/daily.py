"""
The morning pipeline. The `daily` container starts it every 30 minutes; it runs once per trading day:

    sync (both accounts) -> scorecard (fills and stop-outs first) -> exits (closes to review) -> the orders to the app

  - only on trading days, between 08:30 and 15:30 New York time
  - once per New York date (a marker file is written after success)
  - without IB Gateway it fails, writes no marker and tries again at the next start

Nothing is sent to IBKR from here.
"""
from __future__ import annotations

import subprocess
import sys
import traceback
from datetime import datetime, time
from pathlib import Path

from .config import load_config
from .mcal import is_trading_day
from .store import ET

VANTAGE = Path(__file__).resolve().parent.parent
FROM, UNTIL = time(8, 30), time(15, 30)
STEPS = [["sync"], ["scorecard"], ["exits"]]
TO_APP = ["remote", "push"]
STEP_TIMEOUT_S = 900


def log(state: Path, msg: str):
    line = f"{datetime.now(ET):%Y-%m-%d %H:%M:%S ET}  {msg}"
    print(line)
    with open(state / "daily.log", "a") as f:
        f.write(line + "\n")


def due(state: Path, now: datetime) -> bool:
    return is_trading_day(now) and FROM <= now.time() < UNTIL and not marker(state, now).exists()


def marker(state: Path, now: datetime) -> Path:
    return state / f"daily-{now.date()}.done"


def main(force: bool = False, now: datetime | None = None, run=subprocess.run) -> int:
    state = load_config().state_path
    from .remote import moved_to_server
    if moved_to_server(state):
        return 0                         # the server runs it
    now = now or datetime.now(ET)
    if not force and not due(state, now):
        return 0
    for step in STEPS + ([TO_APP] if (state / "remote.json").exists() else []):
        name = " ".join(step)
        try:
            r = run([sys.executable, "-m", "ibkr_bridge", *step], cwd=VANTAGE, capture_output=True, text=True,
                    timeout=STEP_TIMEOUT_S)
        except Exception:  # noqa: BLE001
            log(state, f"{name}: crashed\n{traceback.format_exc()}")
            return 1
        if r.returncode != 0:
            log(state, f"{name}: failed, again at the next start\n{r.stdout[-2000:]}\n{r.stderr[-2000:]}")
            return 1
        log(state, f"{name}: ok" + (f"\n{r.stdout.strip()}" if step == ["exits"] and r.stdout.strip() else ""))
    marker(state, now).write_text(now.isoformat())
    return 0


if __name__ == "__main__":
    sys.exit(main(force="--force" in sys.argv))
