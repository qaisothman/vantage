"""Which exact order did the owner see?

Every waiting order goes to the app with a version: a fingerprint of the fields that decide what IBKR gets. The tap
sends it back, and the server refuses an approval for any other version. Text about the order (the reasons, a score)
is not part of it.
"""
from __future__ import annotations

import hashlib
import json

ABOUT = ("rationale", "source", "meta")
# the notes that change the order itself: the rule decides how an emergency sale is sent, the daily range the stop's limit
IN_THE_ORDER = ("rule",)


class OrderChanged(ValueError):
    """The order is not the one that was approved. It keeps waiting."""


def order_version(intent: dict) -> str:
    meta = intent.get("meta") or {}
    stop = meta.get("stop") if isinstance(meta.get("stop"), dict) else {}
    order = {k: v for k, v in intent.items() if k not in ABOUT and v is not None}
    order["notes"] = {k: meta[k] for k in IN_THE_ORDER if meta.get(k)} | ({"atr": stop["atr"]} if stop.get("atr") else {})
    return hashlib.sha256(json.dumps(_plain(order), sort_keys=True, default=str).encode()).hexdigest()[:16]


def _plain(v):
    """5 and 5.0 are the same number."""
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    return round(float(v), 6) if isinstance(v, (int, float)) and not isinstance(v, bool) else v


def must_match(intent: dict, seen: str | None) -> None:
    if seen and order_version(intent) != seen:
        from .broker import describe
        try:
            now = " It is now: " + " ".join(x.strip() for x in describe(intent)[:3])
        except (KeyError, ValueError, TypeError):
            now = ""
        raise OrderChanged(f"the order changed after you opened it.{now} Look at it again in Orders.")
