"""The brake: no new real-money trades after a large fall of the account.

If the real account falls live.brake_drawdown under its high, no new trade goes out until the owner resumes in the app.
Closing a trade is always allowed. The state is <state>/live_brake.json.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .files import Unreadable, read, write

FILE = "live_brake.json"


def load(state_dir: Path) -> dict:
    """A file that can't be read counts as a brake that is on: the account's high is lost, so the owner resumes it."""
    try:
        return read(Path(state_dir) / FILE, {})
    except Unreadable as e:
        return dict(on=True, why=str(e), unreadable=True)


def on(state_dir: Path) -> bool | str:
    """True, or the reason as text when it isn't the fall of the account."""
    b = load(state_dir)
    return b["why"] if b.get("unreadable") else bool(b.get("on"))


def update(state_dir: Path, net_liq: float, drawdown: float, now: datetime) -> dict:
    b = load(state_dir)
    peak = max(float(b.get("peak") or 0), net_liq)
    b.update(peak=round(peak, 2), last=round(net_liq, 2), at=now.isoformat(timespec="minutes"))
    if not b.get("on") and peak > 0 and net_liq <= peak * (1 - drawdown):
        b.update(on=True, since=b["at"], why=f"live account {net_liq / peak - 1:.0%} from its high ${peak:,.0f}")
    write(Path(state_dir) / FILE, json.dumps(b, indent=1))
    return b


def resume(state_dir: Path, net_liq: float | None, now: datetime) -> dict:
    b = load(state_dir)
    b.pop("unreadable", None)
    b.update(on=False, resumedAt=now.isoformat(timespec="minutes"))
    if net_liq:
        b["peak"] = round(net_liq, 2)          # the high restarts from here
    write(Path(state_dir) / FILE, json.dumps(b, indent=1))
    return b
