"""
Hard risk rules. Every intent is checked twice: when proposed, and again
against fresh account data right before it is sent at approval time.

check() returns a list of human-readable violations. Empty list = allowed.
These are code limits, not suggestions: approve refuses anything that fails.
"""
from __future__ import annotations

from datetime import date, datetime

from .config import RiskLimits
from .models import INTENT_TYPES, AccountState, put_obligations, short_calls
from .owner import owner_ask as _owner_ask

REQUIRED = {
    "stock_buy": ["symbol", "qty", "limit", "stop"],
    "stock_sell": ["symbol", "qty", "limit"],
    "stock_stop": ["symbol", "qty", "limit", "stop"],
    "stock_cover": ["symbol", "qty", "limit"],
    "csp_open": ["symbol", "qty", "limit", "expiry", "strike"],
    "option_close": ["symbol", "qty", "limit", "expiry", "strike", "right"],
    "option_roll": ["symbol", "qty", "limit", "expiry", "strike", "right", "new_expiry", "new_strike"],
    "put_spread_open": ["symbol", "qty", "limit", "expiry", "short_strike", "long_strike"],
    "put_spread_close": ["symbol", "qty", "limit", "expiry", "short_strike", "long_strike"],
    "cc_open": ["symbol", "qty", "limit", "expiry", "strike"],
    "option_buy": ["symbol", "qty", "limit", "expiry", "strike", "right"],
    "debit_spread_open": ["symbol", "qty", "limit", "expiry", "right", "long_strike", "short_strike"],
    "debit_spread_close": ["symbol", "qty", "limit", "expiry", "right", "long_strike", "short_strike"],
}


MIN_BUY_DTE = 7


def _dte(expiry: str, today: date) -> int:
    return (datetime.strptime(str(expiry), "%Y%m%d").date() - today).days


def effective_capital(state: AccountState, limits: RiskLimits) -> float:
    """Net liq used for every % limit: the real one, or the sizing cap if it's smaller."""
    cap = limits.sizing_capital
    return min(state.net_liq, float(cap)) if cap else state.net_liq


def reservation(intent: dict) -> tuple[float, float]:
    """(cash this order ties up, put-spread risk it adds) — used for sent-but-unfilled orders."""
    t, q = intent.get("type"), int(intent.get("qty", 0) or 0)
    if t == "stock_buy":
        return float(intent["limit"]) * q, 0.0
    if t == "csp_open":
        return float(intent["strike"]) * 100 * q, 0.0
    if t == "put_spread_open":
        ml = (float(intent["short_strike"]) - float(intent["long_strike"]) - float(intent["limit"])) * 100 * q
        return ml, ml
    if t in ("option_buy", "debit_spread_open"):
        return float(intent["limit"]) * 100 * q, 0.0
    return 0.0, 0.0


def check(intent: dict, state: AccountState, limits: RiskLimits,
          orders_today: int, today: date, pending: list[dict] | None = None, _live: bool = False) -> list[str]:
    """pending = intents already sent to IBKR but not yet filled; their cash is treated as spent.
    _live is only set by check_live, after its own rules passed."""
    v: list[str] = []
    if intent.get("account") == "live" and not _live:
        return ["live orders are checked by the live rules, never by the paper rules"]
    want_live = bool(_live)
    pending = [p for p in (pending or []) if (p.get("account") == "live") == want_live]
    t = intent.get("type")
    if t not in INTENT_TYPES:
        return [f"unknown intent type {t!r}; allowed: {sorted(INTENT_TYPES)}"]
    missing = [k for k in REQUIRED[t] if intent.get(k) in (None, "")]
    if missing:
        return [f"missing fields: {missing}"]

    if not state.is_paper and not _live:
        v.append(f"account {state.account_id} is LIVE — the paper rules only trade paper (DU...) accounts")
    if state.is_paper and _live:
        v.append(f"account {state.account_id} is a paper account, not the live one")
    sym = str(intent["symbol"]).upper()
    qty, limit = intent["qty"], float(intent["limit"])
    if not (isinstance(qty, int) or float(qty).is_integer()) or int(qty) <= 0:
        v.append(f"qty must be a positive whole number, got {qty}")
        return v
    qty = int(qty)
    if limit <= 0:
        v.append("limit must be > 0 (credits and debits are given as positive numbers)")
    if t == "stock_buy" and intent.get("overnight"):
        v.append("no buys in the night session: no stop can rest at IBKR there")
    if limits.allowed_symbols and sym not in [s.upper() for s in limits.allowed_symbols]:
        v.append(f"{sym} is not in allowed_symbols")
    if orders_today >= limits.max_orders_per_day:
        v.append(f"daily order limit reached ({orders_today}/{limits.max_orders_per_day})")

    nl = effective_capital(state, limits)
    if nl <= 0:
        return v + ["net liquidation is zero/unknown — sync the account first"]
    csp_oblig, spread_risk = put_obligations(state)
    res = [reservation(p) for p in (pending or [])]
    # cash not already promised to existing puts or to orders still working at IBKR
    cash = min(state.cash, nl) if limits.sizing_capital else state.cash
    free_cash = cash - csp_oblig - spread_risk - sum(r[0] for r in res)
    spread_risk += sum(r[1] for r in res)   # counts toward the all-spreads cap

    if t in ("csp_open", "option_close", "put_spread_open", "put_spread_close", "cc_open"):
        d = _dte(intent["expiry"], today)
        if d < 0:
            v.append(f"expiry {intent['expiry']} is in the past")
        elif t in ("csp_open", "put_spread_open", "cc_open") and not (limits.min_dte <= d <= limits.max_dte):
            v.append(f"{d} DTE is outside the allowed {limits.min_dte}-{limits.max_dte} days")

    if t == "stock_buy":
        stop = float(intent["stop"])
        if stop >= limit:
            v.append(f"stop {stop} must be below the limit {limit}")
        risk = (limit - stop) * qty
        if risk > limits.max_trade_risk_pct * nl:
            v.append(f"risk to stop ${risk:,.0f} > {limits.max_trade_risk_pct:.0%} of net liq (${limits.max_trade_risk_pct*nl:,.0f})")
        notional = limit * qty
        working = [p for p in (pending or []) if p.get("type") == "stock_buy"
                   and str(p.get("symbol", "")).upper() == sym]

        def _ladder(x):                       # one of the bids of an order the owner asked for at several prices
            m_ = x.get("meta") or {}
            return bool(m_.get("asked") or m_.get("rung"))
        if working and _ladder(intent) and all(_ladder(w) for w in working) \
                and all(abs(float(w.get("limit") or 0) - limit) > 0.005 for w in working):
            if not (intent.get("meta") or {}).get("rung") or all(
                    (w.get("meta") or {}).get("ladder") == intent["meta"].get("ladder") for w in working):
                working = []                  # another rung of the same ladder, not a second entry
        if working:
            v.append(f"a buy of {sym} is already working at IBKR — one entry per name")
        after = state.stock_value(sym) + notional + sum(float(p["limit"]) * int(p["qty"]) for p in working)
        if after > limits.max_position_pct * nl:
            v.append(f"{sym} would be ${after:,.0f} = {after/nl:.0%} of net liq (max {limits.max_position_pct:.0%})")
        if notional > free_cash:
            v.append(f"needs ${notional:,.0f} but only ${free_cash:,.0f} cash is free (no margin)")

    elif t == "stock_sell":
        held = state.stock_qty(sym)
        if qty > held:
            v.append(f"selling {qty} {sym} but only {held:g} held — shorting is not allowed")

    elif t == "stock_cover":                      # buy back a short — never more than is short, never opens a long
        held = state.stock_qty(sym)
        if held >= 0:
            v.append(f"there is no short {sym} position to cover (holding {held:g})")
        elif qty > -held:
            v.append(f"covering {qty} {sym} but only {-held:g} are short — that would open a long")

    elif t == "stock_stop":                       # protective stop on shares already held (limit = stop-limit price)
        held = state.stock_qty(sym)
        if qty > held:
            v.append(f"stop for {qty} {sym} but only {held:g} held — a stop must never sell short")
        if limit > float(intent["stop"]):
            v.append("stop-limit price must be at or under the stop trigger")

    elif t == "csp_open":
        strike = float(intent["strike"])
        oblig = strike * 100 * qty
        if oblig > free_cash:
            v.append(f"not cash-secured: assignment needs ${oblig:,.0f}, free cash ${free_cash:,.0f}")
        if oblig + state.stock_value(sym) > limits.max_position_pct * nl:
            v.append(f"assignment would make {sym} {(oblig + state.stock_value(sym))/nl:.0%} of net liq "
                     f"(max {limits.max_position_pct:.0%})")
        if limit >= strike:
            v.append("premium >= strike — check the order, this is not a sane put price")

    elif t == "option_roll":
        v += check_roll(intent, state, today, free_cash)

    elif t == "option_close":
        right = str(intent["right"]).upper()
        held = state.option_qty(sym, str(intent["expiry"]), float(intent["strike"]), right)
        if held == 0:
            v.append(f"no {sym} {intent['expiry']} {intent['strike']}{right} position to close")
        elif qty > abs(held):
            v.append(f"closing {qty} but only {abs(held):g} contracts held — would open a new position")

    elif t == "put_spread_open":
        hi, lo = float(intent["short_strike"]), float(intent["long_strike"])
        if lo >= hi:
            v.append(f"long strike {lo} must be BELOW short strike {hi} for a put credit spread")
        else:
            width = hi - lo
            if limit >= width:
                v.append(f"credit {limit} >= width {width} — impossible/mispriced spread")
            max_loss = (width - limit) * 100 * qty
            if max_loss > limits.max_spread_risk_pct * nl:
                v.append(f"max loss ${max_loss:,.0f} > {limits.max_spread_risk_pct:.0%} of net liq "
                         f"(${limits.max_spread_risk_pct*nl:,.0f})")
            if spread_risk + max_loss > limits.max_open_spread_risk_pct * nl:
                v.append(f"all spreads would risk ${spread_risk+max_loss:,.0f} > "
                         f"{limits.max_open_spread_risk_pct:.0%} of net liq")
            if max_loss > free_cash:
                v.append(f"max loss ${max_loss:,.0f} exceeds free cash ${free_cash:,.0f}")

    elif t == "put_spread_close":
        hi, lo = float(intent["short_strike"]), float(intent["long_strike"])
        exp = str(intent["expiry"])
        if state.option_qty(sym, exp, hi, "P") > -qty:
            v.append(f"no short {qty}x {sym} {exp} {hi}P to buy back")
        if state.option_qty(sym, exp, lo, "P") < qty:
            v.append(f"no long {qty}x {sym} {exp} {lo}P to sell")

    elif t == "cc_open":
        # Every call sold must be backed by 100 shares already held — never a naked call.
        shares = int(state.stock_qty(sym))
        already = short_calls(state, sym) + sum(int(p.get("qty", 0)) for p in (pending or [])
                                                if p.get("type") == "cc_open" and str(p.get("symbol", "")).upper() == sym)
        if (already + qty) * 100 > shares:
            v.append(f"not covered: selling {qty} call(s) needs {(already + qty) * 100} shares of {sym}, "
                     f"you hold {shares} ({already} call(s) already sold or pending)")
        if limit >= float(intent["strike"]):
            v.append("premium >= strike — check the order, this is not a sane call price")

    elif t == "option_buy":
        # Bought call/put: the most it can lose is the premium paid.
        if str(intent["right"]).upper()[:1] not in ("C", "P"):
            v.append("right must be C or P")
        cost = limit * 100 * qty
        if cost > limits.max_trade_risk_pct * nl:
            v.append(f"premium ${cost:,.0f} > {limits.max_trade_risk_pct:.1%} of capital (${limits.max_trade_risk_pct * nl:,.0f})")
        if cost > free_cash:
            v.append(f"needs ${cost:,.0f} but only ${free_cash:,.0f} cash is free")
        if _dte(intent["expiry"], today) < MIN_BUY_DTE:
            v.append(f"an option bought with under {MIN_BUY_DTE} days left loses its value too fast")

    elif t == "debit_spread_open":
        v += _check_debit_spread(intent, limit, qty, nl, free_cash, limits, today)

    elif t == "debit_spread_close":
        right = str(intent["right"]).upper()[:1]
        exp = str(intent["expiry"])
        lo, sh = float(intent["long_strike"]), float(intent["short_strike"])
        if state.option_qty(sym, exp, lo, right) < qty:
            v.append(f"no long {qty}x {sym} {exp} {lo:g}{right} to sell")
        if state.option_qty(sym, exp, sh, right) > -qty:
            v.append(f"no short {qty}x {sym} {exp} {sh:g}{right} to buy back")

    return v


def _check_debit_spread(intent: dict, limit: float, qty: int, nl: float, free_cash: float, limits, today: date) -> list[str]:
    """A bought vertical: long leg + short leg further out of the money, one combo, paid as a net DEBIT.
    Worst case = the debit (both legs expire worthless); best case = the width minus the debit."""
    v = []
    right = str(intent["right"]).upper()[:1]
    lo, sh = float(intent["long_strike"]), float(intent["short_strike"])
    if right not in ("C", "P"):
        return ["right must be C or P"]
    if right == "C" and not sh > lo:
        v.append(f"call debit spread: the short strike {sh:g} must be ABOVE the long strike {lo:g}")
    if right == "P" and not sh < lo:
        v.append(f"put debit spread: the short strike {sh:g} must be BELOW the long strike {lo:g}")
    width = abs(sh - lo)
    if width and limit >= width:
        v.append(f"debit {limit:.2f} >= width {width:g} — it can't make money")
    cost = limit * 100 * qty
    if cost > limits.max_trade_risk_pct * nl:
        v.append(f"premium ${cost:,.0f} > {limits.max_trade_risk_pct:.1%} of capital (${limits.max_trade_risk_pct * nl:,.0f})")
    if cost > free_cash:
        v.append(f"needs ${cost:,.0f} but only ${free_cash:,.0f} cash is free")
    if _dte(intent["expiry"], today) < MIN_BUY_DTE:
        v.append(f"a spread bought with under {MIN_BUY_DTE} days left loses its value too fast")
    return v


def check_roll(intent: dict, state, today: date, free_cash: float | None = None) -> list[str]:
    """A roll buys back a SOLD option and sells a later one for a net credit."""
    v = []
    sym, right = str(intent["symbol"]).upper(), str(intent["right"]).upper()[:1]
    q, old_k, new_k = int(intent["qty"]), float(intent["strike"]), float(intent["new_strike"])
    held = state.option_qty(sym, str(intent["expiry"]), old_k, right)
    if held > -q:
        v.append(f"no short {q}x {sym} {intent['expiry']} {old_k:g}{right} to roll")
    d_old, d_new = _dte(intent["expiry"], today), _dte(intent["new_expiry"], today)
    if d_old < 0:
        v.append("the option being rolled has already expired")
    if not (7 <= d_new <= 60):
        v.append(f"new expiry is {d_new} days out (rolls go 7-60 days)")
    if d_new <= d_old:
        v.append("a roll must move to a LATER expiry")
    if float(intent["limit"]) <= 0:
        v.append("rolls must be for a net credit")
    if right == "P" and new_k > old_k:
        extra = (new_k - old_k) * 100 * q
        if free_cash is None or extra > free_cash:
            v.append(f"rolling the put UP to {new_k:g} needs ${extra:,.0f} more cash")
    if right == "C":
        if state.stock_qty(sym) < 100 * q:
            v.append("calls can only be rolled when covered by shares held")
        if new_k < old_k:
            v.append("covered calls are only rolled to the same or a higher strike")
    return v


def held_names(state, pending: list[dict] | None = None, funds=()) -> set[str]:
    """Names held (whole shares or options, long) plus names with a real opening already waiting / working. The long-term
    funds don't count."""
    out = set()
    for p in getattr(state, "positions", []) or []:
        q = float(getattr(p, "qty", 0) or 0)
        if q <= 0 or (getattr(p, "sec_type", "STK") == "STK" and q < 1):
            continue                              # shorts and a fractional remainder don't take a slot
        out.add(str(p.symbol).upper())
    for it in pending or []:
        if it.get("account") == "live" and it.get("type") in OPENING:
            out.add(str(it.get("symbol", "")).upper())
    return out - set(funds)


OPENING = ("stock_buy", "csp_open", "put_spread_open", "cc_open", "option_buy", "debit_spread_open")


def smallest_buy(live_cfg) -> float:
    return float(live_cfg.min_buy_usd)


def most_holdings(live_cfg) -> int:
    return int(live_cfg.max_holdings)


def check_live(intent: dict, state, live_cfg, strategy: str | None, new_this_week: int, today: date,
               pending: list[dict] | None = None, brake_on: bool | str = False, week_syms: set | None = None) -> list[str]:
    """The rules for real money, on top of check(). Orders that open a position:
      - only from the strategies in live.strategies, and none while the brake is on
      - the most a trade can lose is known and at most live.max_risk_pct of the account
      - a position is at least live.min_buy_usd, a name at most live.name_max_pct, and no more than live.max_holdings names
      - at most live.max_new_week new positions of the system a week; what the owner asks for isn't counted
    Orders that close a position are never held back by these."""
    if not (getattr(live_cfg, "enabled", False) and getattr(live_cfg, "sleeve_enabled", False)):
        return ["live trading is off (live.enabled and live.sleeve_enabled in ibkr.json)"]
    if intent.get("account") != "live":
        return ["not a live trade"]
    v: list[str] = []
    from .accounts import known
    if state.account_id not in known(live_cfg):
        v.append(f"connected to {state.account_id}, not one of your configured real accounts")
    elif intent.get("ibkr_account") and intent["ibkr_account"] != state.account_id:
        v.append(f"checked against {state.account_id} but the order is for {intent['ibkr_account']}")
    t, m = intent.get("type"), intent.get("meta") or {}
    sym = str(intent.get("symbol", "")).upper()
    if t == "csp_open" and live_cfg.capped_only:
        # Survive first: a sold put's worst case is the whole strike; a spread's is known.
        return v + ["no uncapped sold puts on real money (survive-first rule) — sell a put spread instead"]
    if t in OPENING:
        if brake_on:
            why = brake_on if isinstance(brake_on, str) else f"the account fell {live_cfg.brake_drawdown:.0%} from its high"
            v.append(f"live trading is paused: {why} (resume it in the app)")
        if not m.get("hedge"):
            if t == "stock_buy":                  # judged on the POSITION: held + this + its other waiting bids
                try:
                    others = sum(float(p.get("qty") or 0) * float(p.get("limit") or 0) for p in pending or []
                                 if p.get("account") == "live" and p.get("type") == "stock_buy"
                                 and str(p.get("symbol", "")).upper() == sym)
                    here = float(state.stock_value(sym) or 0)
                    total = float(intent.get("qty") or 0) * float(intent.get("limit") or 0) + here + others
                    if m.get("ladder"):
                        total = max(total, float(m.get("ladderUsd") or 0) + here)
                except (TypeError, ValueError):
                    total = 0.0
                least = smallest_buy(live_cfg)
                if 0 < total < least:
                    v.append(f"position under the minimum buy (${total:,.0f} < ${least:,.0f}: fees eat "
                             f"small positions)")
            names = held_names(state, pending, live_cfg.long_term_funds)
            most = most_holdings(live_cfg)
            if sym not in names and len(names) >= most:
                v.append(f"already {len(names)} holdings (max {most} names — add to one you hold or "
                         f"close one first)")
        if strategy not in (live_cfg.strategies or []):
            v.append(f"{strategy} isn't on the live strategy list")
        # The weekly cap throttles the SYSTEM's new ideas. Not counted: hedges and what the owner asked for (size,
        # risk, sector and brake rules still apply). SOFT: over it, an order waits for the owner's tap marked over a
        # limit. (new_this_week = Bridge._live_new_week)
        sec_ = "STK" if t == "stock_buy" else "OPT"
        held_ = any(str(getattr(p, "symbol", "")).upper() == sym and float(getattr(p, "qty", 0) or 0) >= 1
                    and str(getattr(p, "sec_type", "STK") or "STK").upper() == sec_
                    for p in (getattr(state, "positions", None) or []))   # whole shares / contracts of that kind
        if (new_this_week >= int(live_cfg.max_new_week) and not m.get("hedge") and not _owner_ask(m)
                and sym not in (week_syms or set()) and not held_):     # a 2nd bid / an add is not a NEW position
            v.append(f"already {new_this_week} new system positions this week (max {live_cfg.max_new_week})")
    share = live_cfg.hedge_max_pct if m.get("hedge") and t == "option_buy" else live_cfg.max_risk_pct
    name_cap = live_cfg.hedge_max_pct if m.get("hedge") and t == "option_buy" else live_cfg.name_max_pct
    lim = RiskLimits(max_position_pct=name_cap, max_trade_risk_pct=share, max_spread_risk_pct=live_cfg.max_risk_pct,
                     max_open_spread_risk_pct=live_cfg.max_open_risk_pct, max_orders_per_day=10_000, sizing_capital=None)
    live_pending = [p for p in (pending or []) if p.get("account") == "live"]
    v += check(intent, state, lim, 0, today, pending=live_pending, _live=True)
    if t == "csp_open":
        nl = state.net_liq
        csp, _ = put_obligations(state)
        queued = sum(float(p["strike"]) * 100 * int(p["qty"]) for p in live_pending if p.get("type") == "csp_open")
        total = csp + queued + float(intent["strike"]) * 100 * int(intent["qty"])
        if total > live_cfg.income_max_pct * nl:
            v.append(f"cash-secured puts would tie up ${total:,.0f} = {total / nl:.0%} of the live account "
                     f"(max {live_cfg.income_max_pct:.0%})")
    return v
