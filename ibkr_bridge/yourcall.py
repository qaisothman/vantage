"""The owner's call: on a buy that only the owner can send, the rules are warnings, not refusals.

EVERY NEW BUY IS THE OWNER'S CALL: Bridge.propose marks each real-money buy meta.tap_only (tap_only()), except put hedges
while their switch is on (automatic()). No standing rule and no background Claude can send a marked buy; only the owner's
tap in the app does.

So the rules (market status, size of one name and of one trade, the weekly count, the option-bet cap, costs, the
report card's cut, a thesis do-not) are written on the order as warnings, and the owner decides. What still stops such a buy
(KEEP):
  - not enough cash (no margin)
  - the owner's pause switch
  - an order that is wrong in itself: malformed fields, a stop at or above the price, an expired option, an option with
    too few days left, a buy in the night session, the wrong account, a missing IBKR permission
  - a check that could not be made

"Only the owner can send it" (owner_only) = a real-money buy with meta.tap_only or meta.needs_tap, one the owner asked for in
the chat (owner.owner_ask), or one from the trade-check page (meta.check). It carries meta.over_limit = the warnings, which
keeps every automatic path away from it (overlimit.blocked_for).

Claude prepares orders in the chat and can't approve one: a model reads the owner's words, and text from a web page or a
file can look like them.
"""
from __future__ import annotations

from .owner import owner_ask

BUYS = ("stock_buy", "option_buy", "debit_spread_open")

# substrings of violations that stay hard even on the owner's tap
KEEP = (
    # money that isn't there, and an account read that came back empty (the cash check can't be made)
    "cash is free", "exceeds free cash", "not cash-secured", "net liquidation is zero",
    # the owner's own switch
    "new trades are paused from the app",
    # the order itself is wrong
    "unknown intent type", "missing fields", "qty must be", "limit must be", "qty and limit must",
    "must be below the limit", "stop-limit price must be", "is in the past", "right must be C or P",
    "must be ABOVE the long strike", "must be BELOW the long strike", "it can't make money",
    "not a sane put price", "not a sane call price", "days left loses its value too fast",
    # no stop can rest at IBKR in the night session
    "no buys in the night session",
    # wrong account / live off / permissions
    "live trading is off", "the paper rules", "is a paper account", "not one of your configured real accounts",
    "checked against", "permission", "not a live trade", "not a core live order",
    # it can't be judged at all
    "couldn't check",
)


def is_buy(intent: dict | None) -> bool:
    return (intent or {}).get("type") in BUYS


def owner_only(intent: dict | None) -> bool:
    """A real-money buy that only the owner's own tap can send."""
    it = intent or {}
    m = it.get("meta") or {}
    if it.get("account") != "live" or not is_buy(it):
        return False
    if m.get("tap_only") or m.get("needs_tap"):         # nothing automatic can send it, whoever made it
        return True
    if m.get("auto"):
        return False
    return owner_ask(m) or bool(m.get("check"))


def automatic(intent: dict | None, state=None) -> bool:
    """A buy the system makes by itself: a hedge, while its switch is on. Everything else is the owner's call."""
    it = intent or {}
    m = it.get("meta") or {}
    if not (m.get("hedge") or m.get("strategy") == "hedge") or m.get("needs_tap"):
        return False
    if state is not None:
        try:
            from .sysctl import violation as _off
            if _off(state, it):
                return False
        except Exception:  # noqa: BLE001 — can't tell: the owner's call
            return False
    return True


def tap_only(intent: dict) -> dict:
    return {**intent, "meta": {**(intent.get("meta") or {}), "tap_only": True}}


def ladder_decided(store, p: dict) -> bool:
    """A rung of a ladder whose other rung the owner approved: they already decided this buy (the standing
    'ladders' rule may send it, under the full re-check)."""
    it = p.get("intent") or {}
    lad = (it.get("meta") or {}).get("ladder")
    if not lad or it.get("type") != "stock_buy" or store is None:
        return False
    from .standing import approved_by_owner
    return any(q["id"] != p.get("id") and (q["intent"].get("meta") or {}).get("ladder") == lad
               and approved_by_owner(store, q["id"])
               for q in store.list(statuses=("approved", "submitted", "filled"), limit=500))


# violations that quote free text (a thesis do-not, a switch's reason): never read as hard because a word in the
# quoted text matches KEEP
SOFT_PREFIXES = ("thesis: ",)
SWITCHED = " is switched OFF by "


def is_hard(msg: str) -> bool:
    s = str(msg)
    if s.startswith(SOFT_PREFIXES) or SWITCHED in s:
        return False
    return any(k in s for k in KEEP)


def switched_off(msg: str) -> bool:
    return SWITCHED in str(msg)


def owner_own(intent: dict | None) -> bool:
    """The owner asked for this buy (in the chat or on the trade-check page): not the system's idea."""
    m = (intent or {}).get("meta") or {}
    if m.get("auto"):
        return False
    return bool(owner_ask(m) or m.get("check"))


def split_for(v: list[str], intent: dict | None) -> tuple[list[str], list[str]]:
    """split(), plus: a strategy that is switched OFF makes no idea of its own, so its ideas are refused instead of
    shown to the owner. The owner's own asks get the switch as a warning."""
    hard, warn = split(v)
    if not owner_own(intent):
        off = [w for w in warn if switched_off(w)]
        hard, warn = hard + off, [w for w in warn if w not in off]
    return hard, warn


def split(v: list[str]) -> tuple[list[str], list[str]]:
    """-> (hard: still stop the order, warnings: shown on the order, the owner's call)."""
    hard = [x for x in v if is_hard(x)]
    return hard, [x for x in v if not is_hard(x)]


TAPS = ("Owner", "Owner (app)", "Owner (app Sell now)", "Owner (kill switch)")


def app_tap(by) -> bool:
    """The owner's own tap: Orders, the push action, Sell now, the kill switch. Nothing else is one, also
    not what the owner said in the chat."""
    return str(by or "").strip() in TAPS


def at_tap(v: list[str], intent: dict, by: str) -> tuple[list[str], list[str]]:
    """Bridge.approve: the owner's own tap on a real buy -> (what still stops it, what they decided past).
    Anything else -> (v, [])."""
    if not v or not app_tap(by) or (intent or {}).get("account") != "live" or not is_buy(intent):
        return v, []
    return split(v)


def mark(intent: dict, warnings: list[str]) -> dict:
    """A buy only the owner can send, with the rules' warnings written on it (the order waits for their tap)."""
    m = dict(intent.get("meta") or {})
    ws = list(dict.fromkeys(list(m.get("over_limit") or []) + list(warnings)))
    m.update(over_limit=ws, warnings=ws, yourCall=True, tier="approve")
    note = " YOUR CALL — the system's rules would not buy this on their own: " + "; ".join(ws) + "."
    rat = intent.get("rationale") or ""
    if " YOUR CALL — " in rat:
        rat = rat.split(" YOUR CALL — ")[0]
    return {**intent, "meta": m, "rationale": rat + note}


def size_note(label: str, before: dict, after: dict) -> str | None:
    """A size rule that would have cut the owner's order -> the warning instead."""
    try:
        q0, q1 = int(before.get("qty") or 0), int(after.get("qty") or 0)
    except (TypeError, ValueError):
        return None
    if q1 < q0:
        return f"{label} would cut it to {q1} of {q0}"
    return None
