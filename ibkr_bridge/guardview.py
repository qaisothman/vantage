"""The 'guard' doc for the app (Strategies tab -> Protection): what protects the money right now.

  control    the kill switch (paper / live paused?)
  brake      the loss brake of the real account (brake.py)
  guard      when it last checked, how many positions it watches, its rules, recent alerts
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path


def _read(p: Path) -> dict:
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except Exception:  # noqa: BLE001
        return {}


def build(bridge, now: datetime) -> dict:
    from . import brake, control
    sp = bridge.cfg.state_path
    ctl = control.load(sp)
    g = _read(sp / "guard.json")
    gc = bridge.cfg.guard
    b = brake.load(sp)
    return dict(
        asOf=now.isoformat(timespec="minutes"),
        control=dict(paper=ctl.get("paper") or {}, live=ctl.get("live") or {}),
        brake=dict(on=bool(b.get("on")), why=b.get("why"), peak=b.get("peak"), last=b.get("last")),
        guard=dict(enabled=bool(gc.enabled), checkedAt=g.get("checked_at"), watching=g.get("watching"),
                   intervalSec=gc.interval_sec,
                   rules=[f"SPY down {gc.market_drop:.1%} / {gc.market_drop * 2:.1%} on the day",
                          f"VIX up {gc.vix_jump:.0%} on the day",
                          f"bought option down {gc.option_day_drop:.0%} today or {gc.option_total_drop:.0%} from cost",
                          f"sold option worth {gc.short_option_mult:g}x its credit",
                          f"stock down {gc.stock_day_drop:.0%} on the day"],
                   alerts=list(reversed(g.get("log") or []))[:15]),
    )
