"""Who counts as the owner.

The owner's identity is the START of the `by` string, never text inside it: "Owner", or "Owner (<how>)" for the
app tap, the kill switch, Sell now and a change the owner asked for in the chat. Nothing an automatic path composes
begins that way. An ORDER is approved only by a tap, and so is a change that adds risk: protection off, a higher limit,
a part back on that the owner switched off (yourcall.app_tap, NeedsOwner).

A substring test is not safe: Bridge.autopilot builds `by` as "standing approval (rule) · checked by Claude:
<Claude's one-line reason>", and that reason can mention the owner. An AUTOMATIC approval would then pass as
the owner's tap, send over-limit orders and waive soft limits and hands-off.
"""
from __future__ import annotations

PREFIX = "Owner"


class NeedsOwner(ValueError):
    """Only the owner's tap in the app may do this (yourcall.app_tap). Claude can prepare it (changes.py)."""


def is_owner(by) -> bool:
    s = str(by or "").strip()
    return s == PREFIX or s.startswith(PREFIX + " (")


def confirmed_by_owner(detail) -> bool:
    """An 'approved' event's detail ("confirmed by <by>") — was it the owner's tap?"""
    s = str(detail or "").strip()
    if s.startswith("confirmed by "):
        s = s[len("confirmed by "):]
    return is_owner(s)


def owner_ask(meta) -> bool:
    """meta.asked means "the owner asked for this order in the chat". place_orders also sets it on orders Claude
    made on its own (dispatcher, a plan Claude armed for itself) and marks those meta.auto: they must not get
    what the owner's asks get (past the owner's switches, the market-status holds, the weekly cap)."""
    m = meta or {}
    return bool(m.get("asked")) and not m.get("auto")


def desk_plan(meta) -> bool:
    """A swing-desk plan's entry: sized by its grade, sent only by the owner's tap (needs_tap). The market status
    doesn't hold it: the tap decides, and the push states the status. It is not an owner ask: the report card's cut and
    hands-off still apply."""
    m = meta or {}
    return m.get("strategy") == "swingdesk" and bool(m.get("needs_tap")) and not m.get("auto")


def clean(text) -> str:
    """Free text that will be appended to a `by` string: it must never look like the owner's name."""
    return str(text or "").replace("Owner", "user").replace("owner", "user")
