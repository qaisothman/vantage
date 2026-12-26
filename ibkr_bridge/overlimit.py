"""Good ideas over a limit: they are proposed to the owner instead of dropped, so the owner can approve them by
hand.

Two kinds of limits:
  SOFT   portfolio shaping that throttles the SYSTEM: the weekly cap on new positions, sleeve targets, the share of
         one name, the risk of one trade, the open-risk caps, "too much of one bet" (corrisk). A good idea blocked ONLY
         by these becomes a proposal marked meta.over_limit (the reasons) that waits for the owner's tap. The
         autopilot / standing rules / Claude never send it (Bridge.approve refuses anyone but the owner). One push
         goes out once Claude's review says ok/fix.
  HARD   ceilings that even the owner's tap doesn't lift: real cash (no margin), the loss brake, naked / uncapped
         options, shorting, stops only move up, market-status holds, cut strategies, the pause switch, HARD_RISK of
         the account on one trade and HARD_POSITION of the account in one name.

"Good" = engine score >= MIN_SCORE (scoring.py), and Claude's review didn't say skip (a skip withdraws it, as
for every order). At most MAX_PER_DAY symbols a day get an over-limit proposal so it never floods Orders.
The owner's tap waives soft limits on ANY real order, hard ones never.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from .files import write
from .store import ET
from .owner import owner_ask as _owner_ask

MIN_SCORE = 60
MAX_PER_DAY = 5
HARD_RISK = 0.02                             # the most one trade can lose, as a share of the account
HARD_POSITION = 0.25                         # the most one name can be of the account
PUSH_DAYS = 3

# substrings of SOFT violations (the wording of the module that makes them)
SOFT = (
    "room: ",                                # room.py: an automatic stop raise inside the position's room
    "no stop raises before 10:00",           # room.py: opening spikes
    "stops are only raised in regular hours",  # room.py: thin off-hours prints
    "position under the minimum buy (",      # risk.py: small positions
    " names — add to one you hold",          # risk.py: the most holdings
    "new system positions this week (max",   # risk.py: the weekly cap
    "of net liq (max",                       # risk.py: name cap / assignment share
    "risk to stop $",                        # risk.py: risk of one trade (HARD_RISK is checked separately)
    "of capital ($",                         # risk.py: option premium
    "max loss $",                            # risk.py: a spread's max loss (HARD_RISK is checked separately)
    "all spreads would risk",                # risk.py: open spread risk
    "cash-secured puts would tie up",        # risk.py: income share
    "thesis: ",                              # mind.py: the position's thesis (do not add / hold through / re-open)
    "owner: ",                               # owners.py: a holding another part of the system owns
    "hands off: ",                           # handsoff.py: a holding the owner manages
    "too much of one bet",                   # corrisk.py: group and bad-week caps
    "sleeve full",                           # sleeves.py: sleeve targets
)
# The buy-backs the crash plan promises reach the owner with these reasons written on the order instead of being
# refused. Only the owner's tap sends them; every hard limit stays.
BUYBACK_SOFT = ("strategy cut by the report card", "costs: ")
NOT_SOFT = ("exceeds free cash", "cash is free")


UNKNOWN = "couldn't check "                      # hard: neither the owner's tap nor a good score sends it


def unknown(what: str, e) -> str:
    """The violation of a buy when a check itself failed."""
    return f"{UNKNOWN}{what} ({str(e)[:80]}) — no new buy until this check works again"


def is_soft(msg: str) -> bool:
    s = str(msg)
    return not s.startswith(UNKNOWN) and any(k in s for k in SOFT) and not any(k in s for k in NOT_SOFT)


def crash_buyback(intent: dict | None) -> bool:
    m = (intent or {}).get("meta") or {}
    return bool((intent or {}).get("type") == "stock_buy" and m.get("crash_buyback") and m.get("claude_decided"))


def split(v: list[str], intent: dict | None = None) -> tuple[list[str], list[str]]:
    more = BUYBACK_SOFT if crash_buyback(intent) else ()
    ok = [is_soft(x) or (bool(more) and str(x).startswith(more)) for x in v]
    return [x for x, s in zip(v, ok) if s], [x for x, s in zip(v, ok) if not s]


def hard_caps(intent: dict, st) -> list[str]:
    """Ceilings the owner's tap doesn't lift."""
    nl = float(getattr(st, "net_liq", 0) or 0)
    if nl <= 0:
        return []
    hr = HARD_RISK
    t = intent.get("type")
    v = []
    try:
        qty, lim = int(intent.get("qty") or 0), float(intent.get("limit") or 0)
        if t == "stock_buy":
            stop = float(intent.get("stop") or 0)
            if stop and (lim - stop) * qty > hr * nl:
                v.append(f"risk ${(lim - stop) * qty:,.0f} is over the hard {hr:.0%} ceiling (${hr * nl:,.0f})")
            sym = str(intent.get("symbol", "")).upper()
            held = st.stock_value(sym) if hasattr(st, "stock_value") else 0.0
            if lim * qty + held > HARD_POSITION * nl:
                v.append(f"{sym} would be {(lim * qty + held) / nl:.0%} of the account — over the hard "
                         f"{HARD_POSITION:.0%} ceiling for one name")
        elif t in ("option_buy", "debit_spread_open") and not (intent.get("meta") or {}).get("hedge"):
            if lim * 100 * qty > hr * nl:
                v.append(f"premium ${lim * 100 * qty:,.0f} is over the hard {hr:.0%} ceiling")
        elif t == "put_spread_open":
            ml = (float(intent["short_strike"]) - float(intent["long_strike"]) - lim) * 100 * qty
            if ml > hr * nl:
                v.append(f"max loss ${ml:,.0f} is over the hard {hr:.0%} ceiling")
    except (KeyError, TypeError, ValueError) as e:
        v.append(unknown("the hard size ceilings", e))
    return v


def _score(intent: dict) -> float | None:
    sc = (intent.get("meta") or {}).get("score") or {}
    try:
        return float(sc.get("value")) if sc.get("value") is not None else None
    except (TypeError, ValueError):
        return None


def today_symbols(store, now: datetime) -> set[str]:
    day = now.astimezone(ET).date().isoformat()
    out = set()
    for p in store.list(limit=800):
        it = p["intent"]
        if (it.get("meta") or {}).get("over_limit") and it.get("account") == "live" and not crash_buyback(it) \
                and not (it.get("meta") or {}).get("yourCall"):         # the owner's own call isn't one of the system's
            try:
                if datetime.fromisoformat(p["created_at"]).astimezone(ET).date().isoformat() == day:
                    out.add(str(it.get("symbol", "")).upper())
            except (TypeError, ValueError):
                pass
    return out


def apply(intent: dict, v: list[str], st, store, now: datetime) -> tuple[dict, list[str]]:
    """Called by Bridge.propose for real-money openings. -> (intent, violations). Soft-only violations on a good
    idea -> the intent comes back marked meta.over_limit with no violations (= waits for the owner's tap)."""
    m = dict(intent.get("meta") or {})
    preset = list(m.get("over_limit") or [])
    if intent.get("account") != "live" or intent.get("purpose") != "sleeve":
        return intent, v
    if intent.get("type") not in ("stock_buy", "option_buy", "put_spread_open", "csp_open", "debit_spread_open"):
        return intent, v
    soft, hard = split(v, intent)
    if not soft and not preset:
        return intent, v
    if hard:
        return intent, hard + soft + [x for x in preset if x not in soft]
    caps = hard_caps(intent, st)
    if caps:
        return intent, soft + preset + caps
    sc = _score(intent)
    from .owner import desk_plan
    desk = desk_plan(m)                                                  # graded plans for the owner's tap
    if sc is not None and sc < MIN_SCORE and not _owner_ask(m) and not crash_buyback(intent) and not desk:
        return intent, soft + preset + [f"over a limit and the score is {sc:.0f} (< {MIN_SCORE}) — not worth an override"]
    sym = str(intent.get("symbol", "")).upper()
    syms = today_symbols(store, now)
    if sym not in syms and len(syms) >= MAX_PER_DAY and not _owner_ask(m) \
            and not crash_buyback(intent) and not desk:           # an owner's ask / a promised buy-back: never too many
        return intent, soft + preset + [f"over a limit and {MAX_PER_DAY} over-limit ideas already today"]
    reasons = list(dict.fromkeys(preset + soft))
    m.update(over_limit=reasons, tier="approve")
    note = " OVER A LIMIT — waits for your tap: " + "; ".join(reasons) + "."
    return {**intent, "meta": m, "rationale": (intent.get("rationale") or "") + note}, []


def blocked_for(intent: dict, by: str) -> str | None:
    """Bridge.approve: over-limit orders go out only on the owner's own tap / words."""
    m = intent.get("meta") or {}
    from .owner import is_owner
    if m.get("over_limit") and not is_owner(by):
        return "over a limit (" + "; ".join(m["over_limit"]) + ") — only the owner's tap can send it"
    return None


def waive(v: list[str], intent: dict, st) -> tuple[list[str], list[str]]:
    """The owner's tap: soft limits waived, hard ones kept. -> (remaining violations, waived)."""
    soft, hard = split(v, intent)
    if not soft:
        return v, []
    hard = hard + hard_caps(intent, st)
    return hard, ([] if hard else soft)


def notify(remote, state: Path, ps: list[dict], verdict: str, note: str, now: datetime | None = None) -> bool:
    """Once Claude has reviewed a symbol: one push when its waiting orders include an over-limit idea Claude
    didn't skip (once per symbol per PUSH_DAYS)."""
    if remote is None or verdict == "skip":
        return False
    over = [p for p in ps if p.get("status", "proposed") == "proposed"
            and (p["intent"].get("meta") or {}).get("over_limit")]
    if not over:
        return False
    now = now or datetime.now(ET)
    sym = str(over[0]["intent"].get("symbol", "")).upper()
    f = Path(state) / "over_limit_pushed.json"
    try:
        seen = json.loads(f.read_text()) if f.exists() else {}
    except Exception:  # noqa: BLE001
        seen = {}
    last = seen.get(sym)
    if last:
        try:
            if now - datetime.fromisoformat(last) < timedelta(days=PUSH_DAYS):
                return False
        except (TypeError, ValueError):
            pass
    reasons = list(dict.fromkeys(r for p in over for r in (p["intent"].get("meta") or {}).get("over_limit") or []))
    usd = sum(float(p["intent"].get("limit") or 0) * int(p["intent"].get("qty") or 0)
              * (100 if p["intent"].get("type") in ("option_buy", "debit_spread_open") else 1) for p in over)
    sc = _score(over[0]["intent"])
    body = (f"Claude: {verdict}{' — ' + note[:300] if note else ''}\n"
            f"Over: {'; '.join(reasons)[:300]}\n"
            f"{len(over)} order{'s' if len(over) > 1 else ''} ≈ ${usd:,.0f}"
            + (f" · score {sc:.0f}" if sc is not None else "")
            + ". Nothing goes out unless you tap it in Orders.")
    remote.alert(f"Good idea over a limit: {sym}", body[:900], sym, "high", "orders", book="real", push=True,
                 route=False)
    seen[sym] = now.isoformat()
    write(f, json.dumps(seen))
    return True
