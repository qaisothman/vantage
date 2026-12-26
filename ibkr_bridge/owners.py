"""One owner per holding.

The long-term funds (config.LONG_TERM_FUNDS) have no stop and no exit rule: only the account owner sells them.

guard(): a real-money sale of such a fund that is only a plan / Claude / opinion sale (executor P2 / P3) is not
refused and not sent: it becomes an order that waits for the account owner's tap (meta.over_limit "owner: ...";
standing rules, the autopilot and Claude can't send it, the tap can). The account owner's direct order (P0) and
emergencies (P1: crash protocol, gapped stop, night stop, ...) pass untouched.
"""
from __future__ import annotations

from .config import LONG_TERM_FUNDS

PREFIX = "owner: "


def owner_of(symbol: str) -> str | None:
    """Who alone sells this holding; None = the ordinary exits apply."""
    return "your long-term funds" if str(symbol or "").upper() in LONG_TERM_FUNDS else None


def guard(state, store, intent: dict) -> dict | None:
    """The sale parked for the owner's tap, or None (another holding / direct order / emergency)."""
    from .executor import priority, P2, P3
    if intent.get("type") != "stock_sell" or intent.get("account") != "live":
        return None
    owner = owner_of(intent.get("symbol"))
    if not owner or priority(intent) not in (P2, P3):
        return None
    m = intent.get("meta") or {}
    rule = m.get("rule") or m.get("strategy") or "a plan / Claude"
    why = (f"{PREFIX}{str(intent['symbol']).upper()} is one of {owner}, which no rule sells — this sale "
           f"({rule}) waits for your tap")
    return {**intent, "rationale": f"{why}. " + str(intent.get("rationale") or ""),
            "meta": {**m, "over_limit": list(m.get("over_limit") or []) + [why], "tier": "approve", "owner": owner}}
