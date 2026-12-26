"""Real accounts by purpose.

  active    live.account          every trade that has no account of its own
  income    accounts.income       cash-secured puts, covered calls, put spreads, rolls
  longterm  accounts.longterm     the long-term funds: the system buys nothing there, it only closes

A trade that an account isn't allowed to hold stays on Active with a note (ROLE_CAPS; refresh with `accounts.probe`).

Closing trades always go to the account that holds the position. A role account that
holds less than live.min_funded (e.g. not funded yet) is skipped: its trades stay on the
active account, and the proposal says so. Paper is one DU account, unchanged.
"""
from __future__ import annotations

from typing import Callable

from .files import write

ROLES = ("active", "income", "longterm")
LABEL = {"active": "Active", "income": "Income", "longterm": "Long-term", "paper": "Paper"}
INCOME_TYPES = {"csp_open", "cc_open", "put_spread_open", "put_spread_close", "option_roll"}
INCOME_STRATEGIES = {"csp", "covered_call", "put_spread"}
CLOSE_TYPES = {"stock_sell", "stock_cover", "option_close", "put_spread_close", "option_roll", "debit_spread_close"}
OPTION_TYPES = {"csp_open", "cc_open", "put_spread_open", "put_spread_close", "option_roll", "option_buy",
                "debit_spread_open", "debit_spread_close",
                "option_close"}
LEVERAGED = {"TQQQ", "SQQQ", "QLD", "QID", "UPRO", "SPXU", "SPUU", "SSO", "SDS", "SPXL", "SPXS", "TNA", "TZA", "UWM",
             "SOXL", "SOXS", "TECL", "TECS", "FNGU", "FNGD", "LABU", "LABD", "NVDL", "TSLL", "UDOW", "SDOW",
             "BITX", "ETHU", "UVXY", "SVXY", "VXX", "TMF", "TMV", "YINN", "YANG", "NUGT", "DUST"}
ROLE_CAPS = {"active": {"options": True, "leveraged": True},
             "income": {"options": True, "leveraged": False},
             "longterm": {"options": False, "leveraged": False}}


_CAPS: dict = {}
_CAPS_STAMP = 0.0


def load_caps(state) -> dict:
    """Permissions learned by `probe` (state/account_caps.json), cached by file time; ROLE_CAPS if never probed."""
    global _CAPS, _CAPS_STAMP
    from pathlib import Path
    import json
    p = Path(state) / "account_caps.json"
    try:
        m = p.stat().st_mtime
        if m != _CAPS_STAMP:
            _CAPS, _CAPS_STAMP = {r: v for r, v in json.loads(p.read_text()).get("roles", {}).items()}, m
    except (OSError, ValueError):
        pass
    return _CAPS


def probe(cfg, log=print) -> dict:
    """What-if order checks per real account (order.whatIf=True — IBKR only evaluates, nothing is placed):
    a leveraged ETP (SSO) stock buy and a plain-stock option buy. Permission errors (201 'No Trading Permission' /
    460) = no; anything else (e.g. not enough funds) = allowed. -> state/account_caps.json"""
    import json
    from datetime import date, datetime, timedelta, timezone
    from ib_async import IB, LimitOrder, Option, Stock
    ib = IB()
    ib.connect(cfg.live.host, int(cfg.live.port), clientId=47, readonly=False, timeout=15)
    errs: list = []
    ib.errorEvent += lambda reqId, code, msg, *a: errs.append((code, str(msg)))
    try:
        lev = ib.qualifyContracts(Stock("SSO", "SMART", "USD"))[0]
        base = ib.qualifyContracts(Stock("F", "SMART", "USD"))[0]
        ch = next(c for c in ib.reqSecDefOptParams("F", "", "STK", base.conId) if c.exchange == "SMART")
        exp = sorted(e for e in ch.expirations if e >= (date.today() + timedelta(days=21)).strftime("%Y%m%d"))[0]
        opt = None
        for k in sorted((x for x in ch.strikes if float(x).is_integer()), key=lambda x: abs(x - 12)):
            q = ib.qualifyContracts(Option("F", exp, k, "P", "SMART"))
            if q and q[0] and getattr(q[0], "conId", 0):
                opt = q[0]
                break
        if opt is None:
            raise RuntimeError("no listed F option to test with")

        def allowed(acct, c, o) -> bool:
            o.account, o.whatIf = acct, True
            errs.clear()
            ib.whatIfOrder(c, o)
            ib.sleep(1)
            bad = [e for e in errs if e[0] == 460 or (e[0] == 201 and "permission" in e[1].lower())]
            return not bad
        roles = {}
        for acct, role in known(cfg.live).items():
            roles[role] = dict(account=mask(acct), options=allowed(acct, opt, LimitOrder("BUY", 1, 0.05)),
                               leveraged=allowed(acct, lev, LimitOrder("BUY", 1, 1.0)))
            log(f"permissions {LABEL[role]}: options {roles[role]['options']}, leveraged ETPs "
                f"{roles[role]['leveraged']}")
    finally:
        ib.disconnect()
    p = cfg.state_path / "account_caps.json"
    try:
        before = json.loads(p.read_text()).get("roles", {})
    except Exception:  # noqa: BLE001
        before = {}
    out = dict(checked=datetime.now(timezone.utc).isoformat(timespec="minutes"), roles=roles)
    out["newlyAllowed"] = [f"{LABEL[r]} {k}" for r, v in roles.items() for k in ("options", "leveraged")
                           if v.get(k) is True and (before.get(r) or {}).get(k) is False]
    write(p, json.dumps(out, indent=1))
    return out


def can_hold(role: str, intent: dict, caps: dict | None = None) -> str | None:
    """None if the role's account may trade this, else the reason it can't."""
    c = (caps or _CAPS or ROLE_CAPS).get(role) or ROLE_CAPS.get(role) or {}
    sym = str(intent.get("symbol", "")).upper()
    if sym in LEVERAGED and not c.get("leveraged", True):
        return "has no leveraged-ETF permission"
    if intent.get("type") in OPTION_TYPES and not c.get("options", True):
        return "has no options permission"
    return None


def known(live_cfg) -> dict[str, str]:
    """{account id: role} for every configured real account."""
    out = {}
    if getattr(live_cfg, "account", None):
        out[str(live_cfg.account)] = "active"
    for role, acct in (getattr(live_cfg, "roles", None) or {}).items():
        if acct and role in ROLES and str(acct) not in out:
            out[str(acct)] = role
    return out


def mask(acct: str | None) -> str:
    a = str(acct or "")
    return a[:3] + "…" + a[-3:] if len(a) > 6 else a


def role_for(intent: dict) -> str:
    income = intent.get("type") in INCOME_TYPES or (intent.get("meta") or {}).get("strategy") in INCOME_STRATEGIES
    return "income" if income else "active"


def holds(state, intent: dict) -> bool:
    """Does this account hold what the closing intent closes (or the shares a covered call needs)?"""
    sym, t = str(intent.get("symbol", "")).upper(), intent.get("type")
    if t == "cc_open":
        return state.stock_qty(sym) >= 100 * int(intent.get("qty") or 1)
    if t == "stock_sell":
        return state.stock_qty(sym) > 0
    if t == "stock_cover":
        return state.stock_qty(sym) < 0
    if t in ("option_close", "option_roll"):
        return state.option_qty(sym, str(intent["expiry"]), float(intent["strike"]),
                                str(intent["right"]).upper()[:1]) != 0
    if t == "put_spread_close":
        return state.option_qty(sym, str(intent["expiry"]), float(intent["short_strike"]), "P") < 0
    return False


def route(live_cfg, intent: dict, net_liq: Callable[[str], float | None],
          holder: Callable[[dict], str | None] | None = None) -> tuple[str, str]:
    """-> (account id, note). note is non-empty when the trade fell back to the active account."""
    ks = known(live_cfg)
    active = str(live_cfg.account)
    pinned = intent.get("ibkr_account")
    if pinned:
        if pinned not in ks:
            raise ValueError(f"{pinned} is not one of your configured real accounts")
        return pinned, ""
    if (intent.get("type") in CLOSE_TYPES or intent.get("type") == "cc_open") and holder is not None:
        # closes, and covered calls (sold against shares), go where the position / shares are
        h = holder(intent)
        if h:
            return h, ""
    role = role_for(intent)
    acct = (getattr(live_cfg, "roles", None) or {}).get(role)
    if role == "active" or not acct or str(acct) == active:
        return active, ""                      # role served by the main account (e.g. income)
    no = can_hold(role, intent)
    if no:
        return active, f"{LABEL[role]} account {mask(acct)} {no} — placed on the Active account"
    nl = net_liq(acct)
    if nl is None or nl < float(getattr(live_cfg, "min_funded", 500.0)):
        why = "not reachable" if nl is None else f"holds ${nl:,.0f}"
        return active, f"{LABEL[role]} account {mask(acct)} {why} — placed on the Active account for now"
    return acct, ""
