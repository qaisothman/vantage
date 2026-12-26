"""Claude checks every order the system wants to send without the owner's tap: a rule can miss the context.

judge() shows Claude the order with its context (position, cost, price, the stops already working, market status, recent
news, the position's thesis). Claude answers ok or no with one sentence. Only "ok" goes out; "no" waits for the owner's tap
with Claude's reason. One answer per order: it is cached by proposal id + order content, so a re-priced order is asked again.

  normal       the review model, no web search. Claude unreachable -> the order waits for the owner's tap.
  emergency    EMERGENCY_RULES and put hedges: the fast model with a short timeout. Claude unreachable -> the order goes out:
               a sale in a crash must not wait for an API.

gate() is where every order passes (Bridge.approve): the owner's tap, Claude's review from today, or judge().
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

from .files import write
from .store import ET
from . import trace
from .principles import RUIN_RULE

EMERGENCY_RULES = {
    "crash", "night_stop", "earnings_exit", "overnight_trim", "stop_gap",
    "ext_emergency",            # a real trade under the wider emergency line outside regular hours
    "executor_restore",         # shares without a stop get the planned one back
    "own_disaster",             # a holding of the owner without a stop gets one
    "stop_topup",               # shares that a working stop doesn't cover get the same stop
    "stop_refit",               # the same stop at the same level, for the shares really held
    "plan_wrong", "plan_trail"}      # a swing desk plan: its exit, and its raised stop
EMERGENCY_TIMEOUT_S = 25
SYSTEM = """You are the last check before the owner's trading system acts on the owner's REAL money WITHOUT their tap.
You see one order the system wants to send by itself, its reason and the context.
Answer ONLY JSON: {"verdict": "ok" | "no", "why": "one short sentence in plain words"}.

Say "no" when any of these is true:
- the numbers are wrong: a price far from the market, more shares than are held, a stop at or above the price, the wrong
  account;
- it loosens protection: a stop moved down, or replaced by a lower one;
- the stated reason doesn't match what the order does, or the context contradicts it;
- a hedge that hardly protects: a put so far out of the money, or so few contracts, that it offsets little of what is held.
When you are unsure, "no": the order then waits for the owner.

These orders carry out a decision that was made before. Say "ok" unless the numbers are wrong:
- plan_wrong, plan_desk, plan_trail: the exit, the desk's close or the raised stop of a plan the owner approved with its
  exits;
- stop_refit: the stop at IBKR covers more shares than are held; this one has the same trigger for the right number;
- executor_restore, own_disaster: the shares have NO stop at IBKR; this one puts a stop there;
- stop_topup: only some of the shares have a stop; this one covers the rest at the same trigger, and the working stop stays.

These orders limit a loss that is happening now. Say "no" only when the order is clearly broken:
- stop_gap: a stop fired and the price jumped past its limit. "ok" unless the quote is a stray print, far from the bid/ask
  and the day's range;
- ext_emergency, night_stop: a real trade under the holding's emergency line or stop outside regular hours. The same test;
- crash: the reason states its trigger (the fall of an index or of the futures). Compare it with marketCheck. If the real
  numbers don't show that fall, the data is wrong: "no";
- earnings_exit, overnight_trim: a sale before a report or in a severe night."""
SYSTEM += "\n\n" + RUIN_RULE


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def is_emergency(intent: dict) -> bool:
    m = intent.get("meta") or {}
    return m.get("rule") in EMERGENCY_RULES or bool(m.get("hedge"))


def _key(p: dict) -> str:
    it = {k: v for k, v in (p.get("intent") or {}).items() if k not in ("rationale",)}
    return p["id"] + ":" + hashlib.sha1(json.dumps(it, sort_keys=True, default=str).encode()).hexdigest()[:10]


def context(state: Path, store, p: dict) -> dict:
    it = p["intent"]
    sym = str(it.get("symbol", "")).upper()
    snap = _load(state / "ibkr_live_snapshot.json", {})
    pos = [dict(qty=x.get("qty"), avg=x.get("avg_cost"), price=x.get("market_price"), type=x.get("sec_type"),
                strike=x.get("strike"), right=x.get("right"), expiry=x.get("expiry"))
           for x in snap.get("all_positions") or [] if str(x.get("symbol", "")).upper() == sym]
    working = []
    if store is not None:
        for q in store.list(statuses=("submitted",), limit=300):
            qi = q["intent"]
            if qi.get("account") == "live" and str(qi.get("symbol", "")).upper() == sym and q["id"] != p["id"]:
                working.append(dict(type=qi.get("type"), qty=qi.get("qty"), stop=qi.get("stop"), limit=qi.get("limit")))
    out = dict(position=pos, workingOrdersSameSymbol=working[:8])
    try:                                   # why the position is owned and what ends it (mind.py)
        from .mind import for_symbol as _thesis
        th = _thesis(state, sym)
        if th:
            out["thesis"] = th
    except Exception:  # noqa: BLE001
        pass
    try:
        from .ai import quotes
        out["quote"] = quotes([sym]).get(sym)
        et = datetime.now(ET)
        from .mcal import regular as _reg
        if not _reg(et):
            # After hours the last price is an extended-hours trade while high/low are the regular session's.
            # Say so, or Claude can refuse an order because "the last price is below the day's low".
            out["quoteNote"] = ("outside regular hours: 'last' is an extended-hours / overnight trade; 'high' and 'low' are "
                                "the regular session's, so last can sit outside them")
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import regime
        out["market"] = regime.current(state)
    except Exception:  # noqa: BLE001
        pass
    try:
        from .newsmind import recent
        out["news36h"] = [dict(title=n.get("title"), direction=n.get("direction"), why=n.get("why"))
                          for n in recent(state, sym, 36)][-4:]
    except Exception:  # noqa: BLE001
        pass
    if (it.get("meta") or {}).get("rule") == "crash":
        try:
            from .ai import quotes
            ov = _load(state / "overnight.json", {})
            out["marketCheck"] = dict(indexes=quotes(["SPY", "QQQ", "^VIX"]), usFutures=ov.get("futures"),
                                      overnightLevel=ov.get("level"), overnightWhy=ov.get("why"))
        except Exception:  # noqa: BLE001
            pass
    return out


@trace.traced("check an order")
def judge(cfg, store, p: dict, now: datetime | None = None, post=None, log=print) -> tuple[bool, str, str, bool]:
    """-> (ok, why, by, fresh). Cached per proposal + order content in .state/ai/autojudge.json."""
    state = Path(cfg.state_path)
    path = state / "ai" / "autojudge.json"
    cache = _load(path, {})
    k = _key(p)
    if k in cache:
        c = cache[k]
        return c["ok"], c["why"], c["by"], False
    it = p["intent"]
    emergency = is_emergency(it)
    user = json.dumps(dict(
        order={k2: it.get(k2) for k2 in ("type", "symbol", "qty", "limit", "stop", "tif", "right", "strike", "expiry",
                                         "overnight", "outside_rth", "ibkr_account")},
        why=(it.get("rationale") or "")[:900], rule=(it.get("meta") or {}).get("rule"),
        strategy=(it.get("meta") or {}).get("strategy"), emergency=emergency,
        optionDelta=(it.get("meta") or {}).get("delta"), daysToExpiry=(it.get("meta") or {}).get("dte"),
        nowNewYork=(now or datetime.now(ET)).astimezone(ET).strftime("%a %d %b %H:%M"),
        context=context(state, store, p)), default=str)
    try:
        from . import ai
        model = cfg.ai.fast_model if emergency else cfg.ai.review_model
        if emergency and post is None:                    # a hanging API must not hold an emergency exit
            post = ai.route(cfg, primary=lambda b, k: ai._post(b, k, timeout=EMERGENCY_TIMEOUT_S))
        from . import decide as _dec
        if _dec.mode(cfg, "autojudge") == "on":                  # the one decider's verdict, one schema
            one_ = _dec.one(cfg, "autojudge", it.get("symbol"), user, model=model, max_tokens=1500, post=post)
            ok, why = _dec.to_door(one_)
            why = why.strip()[:240]
            from . import mind as _mind
            _dec.apply_thesis(state, _mind.key_of(it), "autojudge", one_)
        else:
            r = ai.call(cfg, "autojudge", model, SYSTEM, user, searches=0, max_tokens=1500, post=post)
            v = ai.parse_json(r["text"], want=dict) or {}
            import re as _re
            word = (_re.match(r"[a-z]+", str(v.get("verdict", "")).strip().lower()) or [""])[0]
            if emergency and word not in ("ok", "no") or "not sure" in str(v.get("verdict", "")).lower():
                raise RuntimeError("no readable verdict")          # an empty answer is not a "no" to an emergency
            ok = word == "ok"
            why = str(v.get("why") or ("ok" if ok else "Claude said no")).strip()[:240]
            if not emergency:                             # shadow: never adds a second to an emergency exit
                _dec.queue_shadow(cfg, "autojudge", it.get("symbol"), user,
                                  dict(verdict="ok" if ok else "no", why=why, usd=r.get("usd")), refs=[p.get("id")],
                                  model=model)
        by = "Claude"
        if store is not None and store.get(p["id"]):     # (a stop move asks with an id of its own: no order yet)
            trace.judged(state, [p], "checked")
    except Exception as e:  # noqa: BLE001 — AI off, budget used, API error
        if emergency:
            ok, why, by = True, f"Claude unavailable ({str(e)[:80]}) — emergency rule acted", "rules (Claude unavailable)"
        else:
            ok, why, by = False, f"Claude unavailable ({str(e)[:80]}) — waits for your tap", "none"
    cache[k] = dict(ok=ok, why=why, by=by, at=datetime.now(ET).isoformat(timespec="minutes"),
                    symbol=it.get("symbol"), type=it.get("type"), emergency=emergency)
    if len(cache) > 600:
        cache = dict(list(cache.items())[-400:])
    path.parent.mkdir(parents=True, exist_ok=True)
    write(path, json.dumps(cache, indent=1))
    log(f"autojudge {it.get('symbol')} {it.get('type')}: {'OK' if ok else 'NO'} ({by}) {why}")
    try:                                              # one place for every Claude decision (decisions.py)
        from .decisions import order_verdict, record
        if by == "Claude":
            rule = (it.get("meta") or {}).get("rule") or it.get("type")
            record(state, "autojudge", it.get("symbol"), order_verdict(it, ok), f"{rule}: {why}", refs=[p.get("id")])
    except Exception:  # noqa: BLE001
        pass
    return ok, why, by, True


# ---------------------------------------------------------------- the one door
# The check sits where every real-money order passes, Bridge.approve: a check in each automatic path could be missed by one
# of them. A stop the system moves by itself goes through judge_adjust.
def _decided_by_claude(state: Path, p: dict) -> str | None:
    rv = _load(Path(state) / "ai" / "reviews.json", {}).get(p["id"]) or {}
    if rv.get("verdict") == "ok" and str(rv.get("at", ""))[:10] >= datetime.now(ET).date().isoformat():
        return "Claude (review)"
    c = _load(Path(state) / "ai" / "autojudge.json", {}).get(_key(p))
    if c and c.get("ok") and c.get("by") in ("Claude", "rules (Claude unavailable)"):
        return c["by"]
    return None


def gate(cfg, store, p: dict, by: str, now: datetime | None = None, log=print) -> tuple[bool, str]:
    """-> (may place, who decided). The owner's own tap decides itself; everything else needs Claude."""
    from .owner import is_owner
    if is_owner(by):
        return True, "Owner"
    who = _decided_by_claude(Path(cfg.state_path), p)
    if who:
        return True, who
    ok, why, by_, _ = judge(cfg, store, p, now, log=log)
    return ok, (f"{by_}: {why}" if ok else why)


def judge_adjust(cfg, store, pid: str, symbol: str, qty, new_stop: float, old_stop=None, why: str = "",
                 log=print, rule: str = "stop_move") -> tuple[bool, str]:
    """A resting stop the system wants to move on its own -> Claude decides first."""
    it = dict(type="stock_stop", symbol=symbol, qty=qty, stop=round(float(new_stop), 2), account="live",
              rationale=f"Move the resting stop {old_stop} -> {float(new_stop):.2f}: {why}",
              meta={"rule": rule, "from": old_stop})
    p = {"id": f"adj-{pid}", "intent": it}
    ok, w, by_, _ = judge(cfg, store, p, log=log)
    return ok, w
