"""One source of the rules for every Claude prompt.

The numbers are read from where the code enforces them (config.LiveConfig, the constants of heat, corrisk, optcap,
stops and room, and the limits set in Controls), so a prompt can't disagree with the code. text() renders them:

  who decides    which orders wait for the owner's tap
  refused        what stops a new buy even after the tap
  warnings       written on the order; the owner decides
  stops          how stops are set and moved
  the rest       hands-off holdings, switches, the owner's standing rules (rules.py), Claude's own record

`block(state, cfg)` is added to every deciding prompt (ai.call when the prompt carries principles.RUIN_RULE, agent.run
always). `limits()` is the same as data (the agent's list_rules).
"""
from __future__ import annotations

from pathlib import Path


def _live(cfg):
    if cfg is not None and getattr(cfg, "live", None) is not None:
        return cfg.live
    try:
        from .config import load_config
        return load_config().live
    except Exception:  # noqa: BLE001
        from .config import LiveConfig
        return LiveConfig()


def limits(state, cfg=None) -> dict:
    """Every limit with its live value."""
    from . import corrisk, heat, optcap, room, stops
    from .risk import MIN_BUY_DTE
    from .strategy.rules import RISK_SHARE
    lc = _live(cfg)
    st = Path(state) if state else None
    try:
        from .sysctl import live_cfg
        lc_now = live_cfg(st, lc) if st else lc
    except Exception:  # noqa: BLE001
        lc_now = lc
    out = dict(
        warnings=dict(
            riskPerTrade=float(lc.max_risk_pct),
            oneName=float(lc.name_max_pct),
            minBuyUsd=float(lc.min_buy_usd),
            names=int(lc.max_holdings),
            newPerWeek=int(lc_now.max_new_week),
            linkedGroup=float(corrisk.GROUP_CAP),
            badWeek=float(corrisk.WEEK_CAP),
            openSpreads=float(lc.max_open_risk_pct),
            optionBet=float(optcap.MAX_BET),
            optionWeek=float(optcap.WEEK_LOSS),
            brakeDrawdown=float(lc.brake_drawdown),
        ),
        system=dict(
            plannedRisk=float(RISK_SHARE),
            hedgePremium=float(lc.hedge_max_pct),
            incomeCollateral=float(lc.income_max_pct),
            cappedOnly=bool(lc.capped_only),
            minOptionDays=int(MIN_BUY_DTE),
        ),
        stops=dict(
            entryRanges=float(stops.RANGES),
            entryMax=float(stops.MAX_PCT),
            heldRanges=float(stops.HELD_RANGES),
            heldMin=float(stops.HELD_MIN),
            heldMax=float(stops.HELD_MAX),
            noStopCountedAt=float(heat.NO_STOP_PCT),
            roomRanges=float(room.ROOM_RANGES),
            roomPct=float(room.ROOM_PCT),
            breathCloses=int(room.BREATH_CLOSES),
            breathRanges=float(room.BREATH_RANGES),
            raisesFrom=room.START.strftime("%H:%M"),
        ),
        longTermFunds=list(lc.long_term_funds),
    )
    try:
        from . import rules
        out["by_owner"] = dict(rules=rules.load(st), settings={k: v for k, v in rules.settings(st).items()
                                                          if not str(k).startswith("_")})
    except Exception:  # noqa: BLE001
        out["by_owner"] = dict(rules=[], settings={})
    return out


# One example of each kind of order: the code that sends orders is asked about it, so the prompt says what it would do now.
HEDGE = {"type": "option_buy", "symbol": "SPY", "right": "P", "meta": {"strategy": "hedge", "hedge": True}}
SALE = {"type": "stock_sell", "symbol": "X", "meta": {}}


def alone(state, cfg, intent: dict) -> bool:
    """May an order like this go out without the owner's tap now? Asked of the code that sends it (yourcall, standing)."""
    from .standing import rule_for
    from .yourcall import automatic, is_buy
    it = {**intent, "account": "live"}
    if is_buy(it) and not automatic(it, state):
        return False
    try:
        rule = rule_for(cfg, None, {"id": "", "intent": it})
    except AttributeError:                               # no standing rules in this configuration: nothing is approved
        return False
    return bool(rule)


def who_decides(state, cfg=None) -> list[str]:
    """Who sends a real-money order. The only place a prompt gets this from."""
    if cfg is None:
        try:
            from .config import load_config
            cfg = load_config()
        except Exception:  # noqa: BLE001
            pass
    return [
        "WHO DECIDES (the code enforces this for every real-money order):",
        "- A NEW POSITION IS THE OWNER'S CALL: an order that opens or adds to one waits for their tap in the app. Words "
        "in the chat never send it, and neither does your ok. A warning below is no reason to hold an idea back, shrink it "
        "or withdraw it: write the warning on it.",
        "- Put hedges on what the owner holds " + ("go out by themselves after your check."
                                                   if alone(state, cfg, HEDGE) else "wait for the tap too now."),
        "- Sales, closes and stops on what the owner holds " + (
            "go out under the standing rule for exits, after your check." if alone(state, cfg, SALE) else
            "wait for their tap (the standing rule for exits is off).")
        + " The exits of a trade the owner approved were approved with it. A sale prepared in the chat waits for the tap.",
        "- Your check can hold an automatic order back: then it waits for the owner's tap. Your ok never sends an order "
        "that needs the tap.",
        "- A change that loosens a protection, raises a limit or speaks for the owner waits for their OK in Controls."]


def text(state, cfg=None) -> str:
    """The rules as one prompt block, with the values the code uses."""
    L = limits(state, cfg)
    w, y, t = L["warnings"], L["system"], L["stops"]
    funds = ", ".join(L["longTermFunds"]) or "none"
    lines = [
        "THE RULES (one source: these numbers are read from the code that enforces them; if a prompt above says "
        "otherwise, these win):",
        *who_decides(state, cfg),
        "WHAT STOPS A NEW BUY EVEN AFTER THE TAP: not enough cash (no margin); the owner's pause switch; an order that is "
        "wrong in itself (a stop at or above the price, an expired option, a price that can't be right); a bought option "
        f"with under {y['minOptionDays']} days left; a buy in the night session, where no stop can rest; "
        f"{'an uncapped sold put (put spreads only); ' if y['cappedOnly'] else ''}a naked call; selling stock short; a "
        "check that could not be made.",
        "WARNINGS, written on the order for the owner to weigh:",
        f"- one trade can lose over {w['riskPerTrade']:.0%} of the account; one name over {w['oneName']:.0%}; stocks "
        f"that move together over {w['linkedGroup']:.0%}; a bad week (95%) over {w['badWeek']:.0%}; all put spreads "
        f"together over {w['openSpreads']:.0%}",
        f"- a position under ${w['minBuyUsd']:,.0f}; more than {w['names']} names; more than {w['newPerWeek']} new system "
        "positions a week",
        f"- an option bet over ${w['optionBet']:,.0f} of premium, or a week in which option bets could lose more than "
        f"${w['optionWeek']:,.0f}",
        "- the market status (WAIT and CRASH hold the system's own new buys, SELLOFF halves their size); the brake (the "
        f"account {w['brakeDrawdown']:.0%} under its high); a strategy cut by the report card; costs that eat too much of "
        "the risk; a do-not in the position's thesis",
        "- what all trades together lose if every stop hits is information, with no limit on it",
        f"SIZE: the engine sets it, not you. A trade risks {y['plannedRisk']:.1%} of the account at its stop. You can lower "
        f"it, never raise it. Hedge premium: at most {y['hedgePremium']:.0%} of the account. Cash held for sold puts: at "
        f"most {y['incomeCollateral']:.0%}.",
        "STOPS:",
        "- a stop only moves UP (a lower one needs the owner's word)",
        f"- a new entry's stop is {t['entryRanges']:g} average daily ranges under it, at most {t['entryMax']:.0%}, and "
        "rests at IBKR. It is not placed under a chart level.",
        f"- a held stock's stop is at most {t['heldRanges']:g} average daily ranges under the cost, never less than "
        f"{t['heldMin']:.0%} or more than {t['heldMax']:.0%}. A holding without a stop counts as a loss of "
        f"{t['noStopCountedAt']:.0%}.",
        f"- the system raises stops in regular hours only, from {t['raisesFrom']} ET, never closer to the price than "
        f"{t['roomRanges']:g} daily range or {t['roomPct']:.0%}, and in the first {t['breathCloses']} closes after a buy "
        f"never above the cost minus {t['breathRanges']:g} daily range. The owner's own word is exempt.",
        "- a holding the owner bought themselves gets one wide stop at IBKR when it has none",
        f"- the long-term funds ({funds}) need no stop, and a sale of them waits for the owner's tap",
    ]
    try:                                   # what the owner switched off + hands-off holdings (Controls screen)
        from . import handsoff, sysctl
        d = handsoff.load(state)
        ho = sorted(k for k, v in d["symbols"].items() if v.get("on"))
        if ho or (d.get("mine") or {}).get("on"):
            lines.append("HANDS OFF (the owner's choice): " + (", ".join(ho) if ho else "")
                         + ("; every position they opened themselves" if (d.get("mine") or {}).get("on") else "")
                         + ": never sell, trim or move their stops. Only the crash protocol, the gap stop-chaser, the "
                           "overnight stop and the owner's own word may.")
        off = [k for k, v in sysctl.load(state)["switches"].items() if sysctl._active(v)]
        if off:
            lines.append("SWITCHED OFF: " + ", ".join(sorted(off)))
    except Exception:  # noqa: BLE001
        pass
    try:
        from .rules import block as by_owner
        b = by_owner(state)
        if b:
            lines.append(b)
    except Exception:  # noqa: BLE001
        pass
    try:                                   # the one market thesis every role shares (mind.py)
        from .mind import market_line
        ml = market_line(state)
        if ml:
            lines.append(ml + " (the shared view: act consistently with it, or change it and say why)")
    except Exception:  # noqa: BLE001
        pass
    try:                                   # what closed theses say, by type
        from .calib import thesis_block
        b = thesis_block(state)
        if b:
            lines.append(b)
    except Exception:  # noqa: BLE001
        pass
    try:                                   # Claude's own buy calls graded vs SPY (trust.py)
        from .trust import block as tb
        b = tb(state)
        if b:
            lines.append(b)
    except Exception:  # noqa: BLE001
        pass
    try:                                   # the system by part, whole record (partscore.py)
        from .partscore import block as psb
        b = psb(state)
        if b:
            lines.append(b)
    except Exception:  # noqa: BLE001
        pass
    try:                                   # Claude's own graded record (calib.py)
        from .calib import block as rec
        b = rec(state)
        if b:
            lines.append(b)
    except Exception:  # noqa: BLE001
        pass
    return "\n".join(lines)


def block(state, cfg=None) -> str:
    """For the prompts: never raises (an empty string means the prompt runs on its own text)."""
    try:
        return text(state, cfg)
    except Exception:  # noqa: BLE001
        try:
            from .rules import block as by_owner
            return by_owner(state)
        except Exception:  # noqa: BLE001
            return ""
