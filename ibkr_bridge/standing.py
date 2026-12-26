"""Standing approvals: rule sets the owner approves once, so real-money orders of those kinds go out without a
separate approval for each order.

Switch: the top-level "standing" key of ~/vantage/ibkr.json, written ONLY by ~/vantage/standing.sh, which
the owner runs (config.StandingConfig; overrides.json can't change it). All off by default.

  exits     closes that REDUCE risk: a plan's exit, spread closes, profit-taking buy-backs of sold options, protective
            stops. Not guard panic closes (meta.rule 'guard'), not rolls (they reopen).
  ladders   the other bids of an order the owner asked for at several prices, once the owner approved one of them
  claude    buys that Claude's review marked OK today

Caps: opening trades auto-approved per New York day <= day_usd (stock notional / put collateral). Every
auto-approval still runs the full risk re-check on fresh account data (Bridge.approve) and is logged
"approved by standing approval (<rule>)". New risky ideas (swings, option buys, anything over a limit) always wait for the
owner's approval. Ledger: <state>/standing.json.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .files import Unreadable, read, write
from .owner import owner_ask
from .store import ET

CLOSES = ("stock_sell", "option_close", "put_spread_close", "debit_spread_close")
OPENINGS = ("stock_buy", "csp_open", "cc_open", "put_spread_open", "option_buy", "debit_spread_open")


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def ledger(state: Path, now: datetime) -> dict:
    """What was sent without a tap today. Raises when the file is damaged: a count that starts again at
    zero would allow the day's amount twice."""
    led = read(Path(state) / "standing.json", {})
    day = now.astimezone(ET).date().isoformat()
    if led.get("day") != day:
        led.update(day=day, day_usd=0.0)
    led.setdefault("log", [])
    return led


def usd(intent: dict) -> float:
    t = intent.get("type")
    q = float(intent.get("qty") or 0)
    if t in ("stock_buy", "stock_sell"):
        return q * float(intent.get("limit") or 0)
    if t == "csp_open":
        return q * float(intent.get("strike") or 0) * 100
    if t == "put_spread_open":
        return q * abs(float(intent.get("short_strike") or 0) - float(intent.get("long_strike") or 0)) * 100
    if t in ("option_buy", "debit_spread_open"):
        return q * float(intent.get("limit") or 0) * 100
    return 0.0          # covered calls / closes don't use new money


def approved_by_owner(store, pid: str) -> bool:
    from .owner import confirmed_by_owner
    return any(confirmed_by_owner(e.get("detail"))
               for e in store.events_for(pid, "approved"))


def rule_for(cfg, store, p: dict) -> str | None:
    """Which standing rule covers this live proposal (None = it waits for the owner's approval)."""
    s = cfg.standing
    it = p["intent"]
    m = it.get("meta") or {}
    t = it.get("type")
    if t == "option_roll":
        return None
    if owner_ask(m) and t != "stock_stop":
        return None                                  # prepared in the chat: only the owner's tap sends it (a sale too)
    if s.exits and t in CLOSES and m.get("rule") not in ("guard", "own_exit_now"):
        return "exits"  # own_exit_now: an exit plan the owner asked for, never an automatic close
    if s.exits and t == "stock_stop" and not m.get("owner_word"):
        # a protective stop on shares held, whatever its source (stop check, Claude's dispatcher, chat): it only
        # reduces risk, so every strategy name is covered, not only 'protect'.
        # Bridge._check refuses one under a working stop; Claude still judges it in the shared order check.
        return "exits"
    if s.exits and t == "option_buy" and m.get("hedge") and str(it.get("right", "")).upper()[:1] == "P":
        return "exits"                               # a put hedge on what the owner holds (premium capped by hedge_max_pct)
    if s.ladders and t == "stock_buy" and m.get("ladder"):
        for q in store.list(statuses=("approved", "submitted", "filled"), limit=500):
            qm = q["intent"].get("meta") or {}
            if qm.get("ladder") == m["ladder"] and q["id"] != p["id"] and approved_by_owner(store, q["id"]):
                return "ladders"
    if getattr(s, "claude", False) and t == "stock_buy" and it.get("account") == "live" \
            and risk_tier(it) == "auto":
        return "claude"                              # sure_gate decides: Claude's OK from today
    return None


def is_buyback(it: dict) -> bool:
    """A buy that goes back into a stock after a sale or a stop: the crash plan's buy-backs and those Claude proposes.
    They are prepared, but never go out without the owner's approval."""
    if it.get("type") not in ("stock_buy", "option_buy", "debit_spread_open"):
        return False
    m = it.get("meta") or {}
    return m.get("strategy") == "reentry" or any(m.get(k) for k in ("reentry", "reentry_of", "crash_buyback"))


def risk_tier(it: dict) -> str:
    """'auto' (may go out under the owner's standing rules) or 'approve' (always waits for the owner's tap)."""
    from .accounts import LEVERAGED
    m = it.get("meta") or {}
    t = it.get("type")
    if m.get("over_limit") or m.get("tap_only") or m.get("needs_tap"):
        return "approve"                             # over a soft limit / every new buy is the owner's call (yourcall.py)
    if is_buyback(it):
        return "approve"
    if t == "option_buy" and m.get("hedge") and str(it.get("right", "")).upper()[:1] == "P":
        return "auto"                                # protection, not a bet
    if t == "stock_buy" and m.get("claude_decided") \
            and str(it.get("symbol", "")).upper() not in LEVERAGED:
        return "auto"                                # Claude decided it; leveraged funds wait
    if t in CLOSES or t == "stock_stop":
        return "auto"
    return "approve"


def check(cfg, store, p: dict, now: datetime) -> tuple[str | None, str | None]:
    """-> (rule, None) when it may be auto-approved now, (rule, why_not) when a cap stops it, (None, None) when
    no rule covers it."""
    rule = rule_for(cfg, store, p)
    if not rule:
        return None, None
    it = p["intent"]
    if (it.get("meta") or {}).get("desk_pending"):
        return rule, "waiting for Claude's desk"
    if (it.get("meta") or {}).get("over_limit"):
        return rule, "over a limit — waits for your tap"
    amount = usd(it) if it.get("type") in OPENINGS else 0.0
    if not amount:
        return rule, None
    try:
        led = ledger(cfg.state_path, now)
    except Unreadable as e:
        return rule, f"{e}, so today's standing budget isn't known"
    if rule not in ("ladders", "exits"):
        why = sure_gate(cfg.state_path, p, now)
        if why:
            return rule, why
    if led["day_usd"] + amount > cfg.standing.day_usd:
        return rule, f"today's standing budget ${cfg.standing.day_usd:,.0f} used"
    return rule, None


# New money goes out without the owner's approval ONLY when every check in sure_gate agrees; anything short of that waits.
def sure_gate(state, p: dict, now: datetime) -> str | None:
    """None = a sure thing the autopilot may place; else why it waits for the owner's tap."""
    it = p["intent"]
    rv = _load(Path(state) / "ai" / "reviews.json", {}).get(p["id"]) or {}
    today = now.astimezone(ET).date().isoformat()
    if rv.get("verdict") != "ok":
        return ("Claude's review says " + rv["verdict"]) if rv.get("verdict") else "waiting for Claude's review"
    if str(rv.get("at", ""))[:10] < today:
        return "Claude's OK is from an earlier day"
    try:                                # an 'ok' counts only as far as Claude's graded record supports it
        from .trust import gate as _trust      # (trust.py: its buy calls vs SPY; weak = it filters, the owner decides)
        why = _trust(state, it, now)
        if why:
            return why
    except Exception:  # noqa: BLE001 — an unreadable record never blocks; the review's verdict stands
        pass
    return None


def record(cfg, p: dict, rule: str, now: datetime):
    try:
        led = ledger(cfg.state_path, now)
    except Unreadable:                     # check() lets only exits through then
        return
    it = p["intent"]
    amount = usd(it) if it.get("type") in OPENINGS else 0.0
    led["day_usd"] = round(led["day_usd"] + amount, 2)
    led["log"] = (led["log"] + [dict(at=now.isoformat(timespec="minutes"), id=p["id"], rule=rule,
                                     symbol=it.get("symbol"), type=it.get("type"), usd=round(amount, 2))])[-200:]
    write(Path(cfg.state_path) / "standing.json", json.dumps(led, indent=1))


def summary(cfg) -> dict:
    s = cfg.standing
    return dict(rules={k: getattr(s, k, False) for k in ("exits", "ladders", "claude")}, dayUsd=s.day_usd)
