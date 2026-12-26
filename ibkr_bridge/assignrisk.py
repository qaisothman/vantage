"""Early assignment on SOLD options.

Before every trade the earnings date and the ex-dividend date are checked, and what happens on assignment is
decided in advance. Earnings are checked elsewhere (gapguard.py); this module is the rest.
It matters only for sold options — the short leg of a spread, a covered call, a cash-secured put — on REAL
money, the owner's own sold options included.

When a sold option is exercised early (US stock options can be exercised on any day):
  CALL    the session before the stock goes ex-dividend, when it is in the money and the dividend is bigger than
          its time value — the holder exercises to collect the dividend. The seller is then short 100 shares a
          contract and owes the dividend.
  PUT     deep in the money with less time value than the interest the holder earns by taking the cash now
          (strike x RATE x days left / 365, at least MIN_TIME): the seller is handed 100 shares a contract.
  EXPIRY  anything in the money by a cent is exercised at expiry.

1. The afternoon check — run(), protect.guard_pass right after the crash protocol, trading days SLOT
   New York (half days: close -90 to close -20 min) — every sold option leg in the real accounts (live snapshot;
   the underlying from ai.quotes; the option from the IBKR stream, or IBKR's own mark from a read under
   SNAP_MARK_MIN minutes old — enough to TELL the owner, never to place an order):
     expires today, in the money or within NEAR of its strike (needs only the stock price)   -> at risk
     a call, ex-dividend next session (announced; or the usual quarterly date within EST_SESSIONS
       sessions), dividend bigger than its time value                                             -> at risk
     a put, deep in the money as above                          -> at risk, unless the account's cash covers the
       shares: then the owner is told and nothing is sold (the shares plus the bought put carry the spread's
       risk)
   Whose it is (system_shorts): the bridge's own filled real openings minus its closes and rolls, minus the
   owner's own buy-backs and assignments in the fills since — never more contracts than that. A sold
   put or covered call on its own (SINGLE_TYPES) is left alone: being assigned / called away is its plan.
   The SYSTEM's spread is closed today as ONE combo order per bought leg it was opened with (put_spread_close /
   debit_spread_close; live stream prices only; meta.rule 'assignment_risk' + system_plan -> the standing
   'exits' rule, Claude at the one door, "hands off my positions" doesn't stop it). A close already waiting or
   working is not doubled (the owner is told it is there). No live price: retried through the slot, told to the
   owner in its last LATE_MIN minutes. The OWNER's contracts: one push with the facts and the possible actions;
   never an order.
2. After the fact — check_assigned(), protect.fast_pass every 5 minutes, any session: a sold leg assigned
   (journal fills: the option bought back at 0 by no order + 100 shares a contract at its strike by no order,
   the same session) -> one push, said from an account read made after it (waits up to WAIT_READ_MIN). The
   bought leg of one of the SYSTEM's spreads whose sold leg was assigned stays WITH the shares (kept()): the
   exit manager and the crash protocol leave it alone while the shares are held — together they carry the
   spread's risk, and at expiry IBKR exercises it if it is in the money.

Dividends: Yahoo (dividend history + calendar), cached per symbol per New York day in .state/assign/div.json. A
date decides something only when announced, or when the last four gaps are regular (within REGULAR_DAYS of each
other) — an estimate is always called one. No data = no dividend decision.
State: .state/assign/state.json {acted: {key: day}, rung: {key: day}} and .state/assign/assigned.json {seen:
[...]}.
"""
from __future__ import annotations

import fcntl
import json
import os
import time as _time
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

RATE = 0.04                  # the yearly interest a put holder earns on the cash
MIN_TIME = 0.05              # a put with less time value than this is treated as "exercise any time"
NEAR = 0.01                  # expiry day: within 1% of the strike counts as at risk
SLOT = (time(14, 30), time(15, 40))
HALF_SLOT = (90, 20)         # early-close days: from close -90 to close -20 minutes
EST_SESSIONS = 3             # an estimated ex-dividend date counts when it is this close
REGULAR_DAYS = 10            # the last four dividend gaps must agree within this to estimate the next date
PAD_PCT, PAD_MIN = 0.03, 0.02
QUOTE_MAX_MIN = 10           # an IBKR stream line older than this is not a price
SNAP_MAX_MIN = 20            # an older account read: nothing is judged
SNAP_MARK_MIN = 6            # IBKR's own mark from a read this fresh may only TELL the owner; orders need the stream
LATE_MIN = 15                # the slot's last minutes: a close with no live price is left to the owner to do by hand
WAIT_READ_MIN = 30           # an assignment push waits this long for an account read made after it
DIV_RETRY_MIN = 30
FETCH_TIMEOUT_S = 15
ASSIGNED_DAYS = 5            # an older assignment is not told
OPEN_TYPES = ("put_spread_open", "debit_spread_open", "cc_open", "csp_open")
CLOSE_TYPES = ("put_spread_close", "debit_spread_close", "option_close")


# ------------------------------------------------------------------ small helpers
def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def _save(p: Path, obj):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj))
    tmp.replace(p)


@contextmanager
def _run_lock(state, name: str):
    """One run of a job at a time (protect and the watcher fallback both call it). Busy -> yields False."""
    p = Path(state) / "assign" / f"{name}.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _date(x) -> date | None:
    if isinstance(x, datetime):
        return x.astimezone(ET).date() if x.tzinfo else x.date()
    if isinstance(x, date):
        return x
    s = str(x or "")
    try:
        return datetime.strptime(s[:8], "%Y%m%d").date() if len(s) >= 8 and s[:8].isdigit() else date.fromisoformat(s[:10])
    except ValueError:
        return None


def _ts(t) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _num(x) -> float:
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def _pretty(sym, expiry, strike, right) -> str:
    d = _date(expiry)
    return f"{sym} {d.day} {d:%b} {float(strike):g}{right}" if d else f"{sym} {expiry} {float(strike):g}{right}"


def _money(x: float) -> str:
    return f"${x:,.0f}"


# ------------------------------------------------------------------ the rules (pure)
def time_value(right: str, spot: float, strike: float, value: float) -> float:
    intrinsic = max(0.0, spot - strike) if right == "C" else max(0.0, strike - spot)
    return max(0.0, value - intrinsic)


def in_money(right: str, spot: float, strike: float) -> bool:
    return spot > strike if right == "C" else spot < strike


def near_money(right: str, spot: float, strike: float, pct: float = NEAR) -> bool:
    return spot >= strike * (1 - pct) if right == "C" else spot <= strike * (1 + pct)


def put_line(strike: float, dte: int) -> float:
    """Below this much time value a deep-in-the-money put is worth exercising: the interest on the strike."""
    return max(MIN_TIME, float(strike) * RATE * max(int(dte), 0) / 365.0)


def risk(right: str, strike: float, expiry, spot: float, value: float | None, today: date, sessions: list[date],
         div: dict | None) -> dict | None:
    """One short leg -> {kind: expiry|dividend|deep, why} or None. sessions = the next trading days after today
    (the first one is the next session). value None (no option price): only the expiry rule, which needs just the
    stock. (pure)"""
    exp = _date(expiry)
    if exp is None or spot <= 0 or (value is not None and value < 0):
        return None
    k = float(strike)
    where = f"the stock {spot:.2f} vs the {k:g} strike"
    if exp == today and near_money(right, spot, k):
        how = "in the money" if in_money(right, spot, k) else f"within {NEAR:.0%} of its strike"
        return dict(kind="expiry", why=f"expires today {how} ({where}) — it would be exercised tonight")
    if value is None:
        return None                               # the other two need the option's own price
    tv = time_value(right, spot, k, value)
    if right == "C" and div and div.get("date") and _num(div.get("amount")) > 0 and in_money(right, spot, k):
        d = _date(div["date"])
        window = sessions[:EST_SESSIONS] if div.get("estimated") else sessions[:1]
        if d is not None and d in window and d <= exp and _num(div["amount"]) > tv:
            est = " (estimated from its usual schedule)" if div.get("estimated") else ""
            return dict(kind="dividend",
                        why=(f"is in the money ({where}) and the stock goes ex-dividend {d:%a %d %b}{est}: the "
                             f"${_num(div['amount']):.2f} dividend is more than the call's ${tv:.2f} of time value, "
                             f"so whoever bought it can exercise tonight to collect it"))
    if right == "P" and in_money(right, spot, k):
        dte = (exp - today).days
        line = put_line(k, dte)
        if tv < line:
            return dict(kind="deep",
                        why=(f"is deep in the money ({where}) with only ${tv:.2f} of time value left — less than "
                             f"the ${line:.2f} of interest the buyer earns by taking the cash now, so it can be "
                             f"exercised any day"))
    return None


# ------------------------------------------------------------------ dividends
def _fetch_div(sym: str, today: date) -> dict | None:
    """Yahoo: the next ex-dividend date (announced, else estimated from a regular history) and the amount (the last
    one paid). None = couldn't read. Tests stub this."""
    import yfinance as yf
    t = yf.Ticker(sym)
    hist = t.dividends
    days = [(i.date() if hasattr(i, "date") else _date(i)) for i in list(hist.index)[-12:]]
    amts = [float(v) for v in list(hist.values)[-12:]]
    last_amt = amts[-1] if amts else None
    ex = None
    try:
        cal = t.calendar or {}
        ex = cal.get("Ex-Dividend Date") if isinstance(cal, dict) else None
    except Exception:  # noqa: BLE001
        ex = None
    ex = _date(ex) if ex else None
    if ex and ex >= today and last_amt:
        return dict(date=ex.isoformat(), amount=last_amt, estimated=False)
    if len(days) >= 5 and last_amt:
        gaps = [(days[i + 1] - days[i]).days for i in range(len(days) - 5, len(days) - 1)]
        gaps.sort()
        med = (gaps[1] + gaps[2]) // 2
        if gaps[-1] - gaps[0] <= REGULAR_DAYS and 20 <= med <= 200:
            nxt = days[-1] + timedelta(days=med)
            if nxt >= today:
                return dict(date=nxt.isoformat(), amount=last_amt, estimated=True)
    return dict(date=None, amount=last_amt, estimated=False)


def _bounded(fn, *a):
    from concurrent.futures import ThreadPoolExecutor
    ex = ThreadPoolExecutor(max_workers=1)
    try:
        return ex.submit(fn, *a).result(timeout=FETCH_TIMEOUT_S)
    except Exception:  # noqa: BLE001 — slow / failed read: no dividend decision this pass
        return None
    finally:
        ex.shutdown(wait=False, cancel_futures=True)


def dividend(state, sym: str, today: date, now: datetime | None = None) -> dict | None:
    """The next dividend {date, amount, estimated} — cached per symbol per New York day; a failed read is retried
    after DIV_RETRY_MIN minutes. None = unknown."""
    sym = str(sym or "").upper()
    p = Path(state) / "assign" / "div.json"
    cache = _load(p, {})
    hit = cache.get(sym) or {}
    now = now or datetime.now(timezone.utc)
    if hit.get("day") == today.isoformat():
        if not hit.get("err"):
            return hit.get("info")
        at = _ts(hit.get("at"))
        if at and (now - at).total_seconds() < DIV_RETRY_MIN * 60:
            return None
    info = _bounded(_fetch_div, sym, today)
    cache[sym] = dict(day=today.isoformat(), at=now.isoformat(timespec="seconds"), info=info, err=info is None)
    try:
        _save(p, {k: v for k, v in cache.items() if (v or {}).get("day", "") >= (today - timedelta(days=7)).isoformat()})
    except Exception:  # noqa: BLE001
        pass
    return info


# ------------------------------------------------------------------ the book
SPREAD_TYPES = ("put_spread_open", "debit_spread_open")
SINGLE_TYPES = ("csp_open", "cc_open")     # being assigned / called away is their plan: never closed here


def short_legs(snap: dict) -> list[dict]:
    """Every SOLD option leg in the real accounts, with the bought options of the same symbol / expiry / right in
    that account. (pure)"""
    rows = [r for r in (snap.get("all_positions") or []) if str(r.get("sec_type") or "") == "OPT"
            and _num(r.get("qty")) and r.get("expiry") and r.get("strike")]
    out = []
    for s in rows:
        if _num(s["qty"]) >= 0:
            continue
        acct, sym = str(s.get("account") or ""), str(s["symbol"]).upper()
        exp, right = str(s["expiry"])[:8], str(s.get("right") or "").upper()[:1]
        longs = [dict(strike=float(r["strike"]), qty=int(round(_num(r["qty"]))), mark=_num(r.get("market_price")),
                      avg=_num(r.get("avg_cost")))
                 for r in rows if _num(r["qty"]) > 0 and str(r.get("account") or "") == acct
                 and str(r["symbol"]).upper() == sym and str(r["expiry"])[:8] == exp
                 and str(r.get("right") or "").upper()[:1] == right]
        out.append(dict(acct=acct, symbol=sym, expiry=exp, strike=float(s["strike"]), right=right,
                        qty=int(round(-_num(s["qty"]))), mark=_num(s.get("market_price")), avg=_num(s.get("avg_cost")),
                        longs=sorted(longs, key=lambda x: abs(x["strike"] - float(s["strike"])))))
    return out


def stock_held(snap: dict, acct: str, sym: str) -> float:
    return sum(_num(r.get("qty")) for r in snap.get("all_positions") or [] if str(r.get("sec_type") or "") == "STK"
               and str(r.get("account") or "") == acct and str(r.get("symbol") or "").upper() == str(sym).upper())


def leg_key(acct, sym, expiry, strike, right) -> str:
    return f"{acct}:{str(sym).upper()}:{str(expiry)[:8]}:{float(strike):g}{str(right).upper()[:1]}"


def _open_short(it: dict) -> tuple:
    t = it.get("type")
    sym, exp = str(it.get("symbol") or "").upper(), str(it.get("expiry") or "")[:8]
    if t == "put_spread_open":
        return sym, exp, float(it["short_strike"]), "P"
    if t == "debit_spread_open":
        return sym, exp, float(it["short_strike"]), str(it.get("right") or "").upper()[:1]
    return sym, exp, float(it["strike"]), "C" if t == "cc_open" else "P"


def system_shorts(store, default_acct: str, fills: list[dict] | None = None) -> dict:
    """{leg_key: {type, qty, partners: {long_strike: qty}, at, pid}} — sold legs the bridge opened on real money that
    it still holds by its own records: the store oldest first (opens add, closes and rolls take away), then — when
    the fills are given — the owner's own buy-backs and assignments since the newest opening take away too (a
    contract the owner sells later is the owner's). (reads the store)"""
    pos: dict = {}

    def take(k, q, lk=None):
        e = pos.get(k)
        if not e:
            return
        e["qty"] = max(0, e["qty"] - q)
        if lk is not None and lk in e["partners"]:
            e["partners"][lk] = max(0, e["partners"][lk] - q)

    def add(k, t, q, p, lk=None):
        e = pos.get(k)
        if not e or e["qty"] <= 0:
            e = pos[k] = dict(type=t, qty=0, partners={}, at=None, pid=None)
        e.update(type=t, at=p.get("created_at"), pid=p.get("id"))
        e["qty"] += q
        if lk is not None:
            e["partners"][lk] = e["partners"].get(lk, 0) + q

    for p in reversed(store.list(statuses=("filled",), limit=5000)):
        it = p.get("intent") or {}
        if it.get("account") != "live":
            continue
        acct, t = str(it.get("ibkr_account") or default_acct), it.get("type")
        try:
            q = int(it.get("qty") or 0)
            sym, exp = str(it.get("symbol") or "").upper(), str(it.get("expiry") or "")[:8]
            r = str(it.get("right") or "").upper()[:1]
            if t in OPEN_TYPES:
                add(leg_key(acct, *_open_short(it)), t, q, p,
                    float(it["long_strike"]) if t in SPREAD_TYPES else None)
            elif t == "option_roll":                  # a roll is of a single sold put / call
                take(leg_key(acct, sym, exp, float(it["strike"]), r), q)
                add(leg_key(acct, sym, str(it["new_expiry"])[:8], float(it["new_strike"]), r),
                    "csp_open" if r == "P" else "cc_open", q, p)
            elif t == "put_spread_close":
                take(leg_key(acct, sym, exp, float(it["short_strike"]), "P"), q, float(it["long_strike"]))
            elif t == "debit_spread_close":
                take(leg_key(acct, sym, exp, float(it["short_strike"]), r), q, float(it["long_strike"]))
            elif t == "option_close":
                take(leg_key(acct, sym, exp, float(it["strike"]), r), q)
        except (KeyError, TypeError, ValueError):
            continue
    for k, e in pos.items():
        if not fills or e["qty"] <= 0:
            continue
        since = _ts(e.get("at"))
        for f in fills:
            if not (str(f.get("sec") or "").upper() == "OPT" and f.get("book") == "real" and not f.get("ref")
                    and str(f.get("side") or "").upper() == "BOT" and f.get("exp") and f.get("k")):
                continue
            ft = _ts(f.get("t"))
            if since and ft and ft > since and leg_key(f.get("acct"), f.get("sym"), f.get("exp"), f.get("k"),
                                                         f.get("right")) == k:
                e["qty"] = max(0, e["qty"] - int(round(_num(f.get("qty")))))
    return {k: e for k, e in pos.items() if e["qty"] > 0}


def account_cash(snap: dict, acct: str) -> float | None:
    a = snap.get("account") or {}
    if str(a.get("account_id") or "") == acct and a.get("cash") is not None:
        return _num(a.get("cash"))
    for c in snap.get("accounts") or []:
        cid = str(c.get("id") or "")
        if cid == acct or (len(acct) > 6 and cid.startswith(acct[:3]) and cid.endswith(acct[-3:])):
            return _num(c.get("cash")) if c.get("cash") is not None else None
    return None


def _tick_age_min(q: dict, now: datetime) -> float | None:
    """Minutes since this stream line's own last tick (its tickAt — never the file's write time). None = unknown."""
    try:
        d = datetime.fromisoformat(str(q.get("tickAt")))
    except (TypeError, ValueError):
        return None
    d = d if d.tzinfo else d.replace(tzinfo=ET)
    return (now - d).total_seconds() / 60


def stream_value(stream: dict, sym, expiry, strike, right, now: datetime) -> float | None:
    """The IBKR stream's two-sided midpoint for this contract, from a line that ticked in the last QUOTE_MAX_MIN
    minutes. None = no live price."""
    from .liveview import opt_key
    q = stream.get(opt_key(sym, expiry, strike, right)) or {}
    age = _tick_age_min(q, now) if q else None
    b, a = q.get("bid"), q.get("ask")
    try:
        if age is not None and 0 <= age <= QUOTE_MAX_MIN and b and a and float(a) >= float(b) > 0:
            return (float(b) + float(a)) / 2
    except (TypeError, ValueError):
        pass
    return None


def in_slot(now: datetime) -> bool:
    return _slot_edges(now) is not None


def _slot_edges(now: datetime):
    from . import mcal
    et = now.astimezone(ET)
    c = mcal.close_time(et.date())
    if c is None:
        return None
    if c < time(16, 0):
        end = datetime.combine(et.date(), c)
        lo, hi = (end - timedelta(minutes=HALF_SLOT[0])).time(), (end - timedelta(minutes=HALF_SLOT[1])).time()
    else:
        lo, hi = SLOT
    return (lo, hi) if lo <= et.time() <= hi else None


def _late(now: datetime) -> bool:
    """The slot's last LATE_MIN minutes: a close that couldn't be built for want of a price is told to the owner now."""
    e = _slot_edges(now)
    if not e:
        return False
    et = now.astimezone(ET)
    return datetime.combine(et.date(), e[1]) - datetime.combine(et.date(), et.time()) <= timedelta(minutes=LATE_MIN)


def next_sessions(today: date, n: int = EST_SESSIONS) -> list[date]:
    from . import mcal
    out, d = [], today
    for _ in range(n):
        d = mcal.next_trading_day(d)
        out.append(d)
    return out


def _pending_closes(store, acct: str) -> dict:
    """{close_key: status} of real closing orders waiting or working for that account."""
    from .exits import close_key
    out = {}
    for p in store.list(statuses=("proposed", "approved", "submitted"), limit=400):
        it = p.get("intent") or {}
        if it.get("account") == "live" and it.get("type") in CLOSE_TYPES and str(it.get("ibkr_account") or "") in ("", acct):
            try:
                out[close_key(it)] = p.get("status")
            except (KeyError, TypeError, ValueError):
                continue
    return out


def close_intents(leg: dict, sys_: dict, live: dict, why: str, acct: str, n_sys: int) -> tuple[list[dict], str | None]:
    """The system's at-risk spread -> one combo closing order per bought leg it was opened with (prices: live stream
    only), never more than the system's own contracts, the sold leg or the bought leg held. -> (intents, problem)
    (pure)"""
    sym, exp, right, k = leg["symbol"], leg["expiry"], leg["right"], leg["strike"]
    sv = live.get(k)
    if sv is None:
        return [], "price"
    pad = lambda v: max(PAD_MIN, round(v * PAD_PCT, 2))
    held_long = {x["strike"]: x["qty"] for x in leg["longs"]}
    label = _pretty(sym, exp, k, right)
    out, left, problem = [], n_sys, None
    for lk, pq in sorted(sys_.get("partners", {}).items(), key=lambda x: abs(x[0] - k)):
        if left <= 0:
            break
        n = min(left, pq, held_long.get(lk, 0))
        if n <= 0:
            continue
        lv = live.get(lk)
        if lv is None:
            problem = problem or "price"
            continue
        meta = dict(rule="assignment_risk", why=why[:300], system_plan=True)
        if sys_["type"] == "put_spread_open":
            v = max(0.0, sv - lv)
            out.append(dict(type="put_spread_close", symbol=sym, qty=n, expiry=exp, short_strike=k, long_strike=lk,
                            limit=max(0.01, round(min(abs(lk - k), v + pad(v)), 2)), account="live", purpose="sleeve",
                            ibkr_account=acct, meta=dict(meta, value=round(v, 2)),
                            rationale=(f"Assignment risk: the sold {label} {why}. Closing the {k:g}/{lk:g} put spread "
                                       f"x{n} today as one order ({v:.2f} now) instead of being handed the shares.")))
        else:
            v = max(0.0, lv - sv)
            out.append(dict(type="debit_spread_close", symbol=sym, qty=n, expiry=exp, right=right, long_strike=lk,
                            short_strike=k, limit=round(max(0.01, v - pad(v)), 2), account="live", purpose="sleeve",
                            ibkr_account=acct, meta=dict(meta, value=round(v, 2)),
                            rationale=(f"Assignment risk: the sold {label} {why}. Selling the {lk:g}/{k:g}{right} "
                                       f"spread x{n} today as one order ({v:.2f} now) instead of being left "
                                       f"{'short' if right == 'C' else 'holding'} the shares.")))
        left -= n
    if left > 0 and problem is None:
        problem = "leg"
    return out, problem


def _if_exercised(leg: dict, n: int, held_stock: float) -> str:
    """What exercise of n contracts of this sold leg would leave — said for what is really held. (pure)"""
    sh, sym, k = 100 * n, leg["symbol"], leg["strike"]
    lg = leg["longs"][0] if leg["longs"] else None
    if leg["right"] == "C":
        if held_stock >= sh:
            return f"{sh} of the {held_stock:g} {sym} shares held are sold at {k:g}"
        cover = f"; the bought {lg['strike']:g}C covers them" if lg else ""
        if held_stock > 0:
            return (f"the {held_stock:g} {sym} shares held are sold at {k:g} and the account is short "
                    f"{sh - held_stock:g} more{cover}")
        return f"the account is short {sh} {sym} at {k:g}{cover}"
    cover = f"; the bought {lg['strike']:g}P stays with them and caps the risk" if lg else ""
    return f"the account buys {sh} {sym} at {k:g} ({_money(sh * k)}){cover}"


# ------------------------------------------------------------------ 1. the afternoon check
def run(bridge, remote, now: datetime, log=print, stream: dict | None = None, spots: dict | None = None,
        divs: dict | None = None) -> dict:
    """The day's check of every sold option leg (in the slot only). -> {made: [proposals], told: [keys]}"""
    out = dict(made=[], told=[])
    if not in_slot(now):
        return out
    state = Path(bridge.cfg.state_path)
    with _run_lock(state, "run") as ok:
        if not ok:
            return out
        snap = _load(state / "ibkr_live_snapshot.json", {})
        at = _ts(snap.get("at"))
        snap_age = (now - at).total_seconds() if at else None
        if snap_age is None or snap_age > SNAP_MAX_MIN * 60:
            log("assignment check: the live snapshot is old — nothing judged")
            return out
        legs = short_legs(snap)
        if not legs:
            return out
        today = now.astimezone(ET).date()
        sessions = next_sessions(today)
        if stream is None:
            from .stream import read
            stream = read(state, max_age=90)
        if spots is None:
            from .ai import quotes
            spots = {k: _num((v or {}).get("last")) for k, v in quotes(sorted({x["symbol"] for x in legs})).items()}
        if divs is None:
            divs = {s: dividend(state, s, today, now) for s in sorted({x["symbol"] for x in legs if x["right"] == "C"})}
        try:
            fills = _fills(state)
        except Exception:  # noqa: BLE001
            fills = []
        sysmap = system_shorts(bridge.store, str(bridge.cfg.live.account), fills)
        st = _load(state / "assign" / "state.json", {})
        acted, rung = st.setdefault("acted", {}), st.setdefault("rung", {})
        pend: dict = {}

        def save():
            try:
                _save(state / "assign" / "state.json", st)
            except Exception as e:  # noqa: BLE001
                log(f"assignment check: state not saved: {e!r}")

        def ring(tk, title, body, prio, kind):
            if tk in rung:
                return
            rung[tk] = today.isoformat()
            save()                                    # marked BEFORE the push: an error later never repeats it
            try:
                remote.alert(title, body, legs_sym, prio, kind, book="real", route=False, must=True)
            except Exception as e:  # noqa: BLE001
                log(f"assignment check: push failed: {e!r}")
            out["told"].append(tk)

        need_cash: dict[str, float] = {}
        for leg in legs:
            legs_sym = leg["symbol"]
            key = leg_key(leg["acct"], leg["symbol"], leg["expiry"], leg["strike"], leg["right"])
            spot = _num(spots.get(leg["symbol"]))
            if spot <= 0:
                log(f"assignment check: {key} — no stock price, not judged")
                continue
            sys_ = sysmap.get(key)
            single_n = min(int(sys_["qty"]), leg["qty"]) if sys_ and sys_["type"] in SINGLE_TYPES else 0
            if single_n and single_n >= leg["qty"]:
                continue                              # being assigned / called away is its plan
            live = {s: stream_value(stream, leg["symbol"], leg["expiry"], s, leg["right"], now)
                    for s in [leg["strike"]] + [x["strike"] for x in leg["longs"]]}
            val = live[leg["strike"]]
            if val is None and snap_age <= SNAP_MARK_MIN * 60 and leg["mark"] > 0 and abs(leg["mark"] - leg["avg"]) > 1e-9:
                # IBKR's own mark from a fresh read: enough to TELL the owner, never to place an order
                val = leg["mark"]
            r = risk(leg["right"], leg["strike"], leg["expiry"], spot, val, today, sessions,
                     divs.get(leg["symbol"]))
            if not r:
                continue
            label = _pretty(leg["symbol"], leg["expiry"], leg["strike"], leg["right"])
            n_sys = min(int(sys_["qty"]), leg["qty"]) if sys_ and not single_n else 0
            n_owner = leg["qty"] - n_sys - single_n          # singles are neither closed nor the owner's
            held = stock_held(snap, leg["acct"], leg["symbol"])
            if r["kind"] == "deep":
                need_cash[leg["acct"]] = need_cash.get(leg["acct"], 0.0) + 100 * leg["qty"] * leg["strike"]
                cash = account_cash(snap, leg["acct"])
                if cash is not None and cash >= need_cash[leg["acct"]]:
                    n_told = n_sys + n_owner                # a single going its planned way is not news
                    whose = "The system's" if n_sys and not n_owner else "Your" if not n_sys else "The"
                    tail = ("the shares and the bought put carry the same risk the spread did" if leg["longs"] else
                            "being handed the shares is what a sold put can always end in")
                    ring(f"{key}:deep-covered", f"May be assigned: {leg['symbol']}",
                         f"{whose} sold {label} x{n_told} {r['why']}. If it is, "
                         f"{_if_exercised(leg, n_told, held)}. Cash ({_money(cash)}) covers it, so nothing is "
                         f"sold: {tail}.", "normal", "guard")
                    continue
            tk = f"{key}:{r['kind']}"
            if n_sys and acted.get(tk) != today.isoformat():
                intents, problem = close_intents(leg, sys_, live, r["why"], leg["acct"], n_sys)
                if leg["acct"] not in pend:
                    try:
                        pend[leg["acct"]] = _pending_closes(bridge.store, leg["acct"])
                    except Exception:  # noqa: BLE001
                        pend[leg["acct"]] = {}
                from .exits import close_key
                fresh, waiting = [], []
                ours = st.setdefault("made", {})
                # what this check sent today for THIS sold leg that is still waiting or working:
                # a close that filled is already out of n_sys; one refused / expired left its contracts open
                sent_n = 0
                for v in ours.values():
                    if not (isinstance(v, dict) and v.get("day") == today.isoformat() and v.get("leg") == key):
                        continue
                    try:
                        row = bridge.store.get(str(v.get("pid"))) if v.get("pid") else None
                    except Exception:  # noqa: BLE001
                        row = None
                    if row and row.get("status") in ("proposed", "approved", "submitted"):
                        sent_n += int(v.get("qty") or 0)
                for it in intents:
                    v_ = ours.get(json.dumps(close_key(it), default=str))
                    if isinstance(v_, dict) and v_.get("day") == today.isoformat():
                        continue                      # this check already sent it today (waiting, working or refused)
                    s_ = pend[leg["acct"]].get(close_key(it))
                    (waiting if s_ else fresh).append((it, s_))
                for it, s_ in waiting:
                    ring(f"{tk}:pending:{today}", f"Assignment risk: {leg['symbol']}",
                         f"The system's sold {label} {r['why']}. A close for it is already "
                         f"{'working at IBKR' if s_ == 'submitted' else 'waiting'} — if it hasn't filled by the "
                         f"close, buy it back in IBKR.", "high", "exits")
                if (fresh and not (problem == "price" and not _late(now))) or \
                        (problem and (problem != "price" or _late(now))):
                    acted[tk] = today.isoformat()     # done for today (a part still waiting for a price: retried)
                for it, _ in fresh:                   # recorded BEFORE the order: a crash here never doubles it
                    ours[json.dumps(close_key(it), default=str)] = dict(day=today.isoformat(), qty=int(it["qty"]), leg=key)
                if fresh or tk in acted:
                    save()
                lines, ok_n = [], 0
                for it, _ in fresh:
                    try:
                        p = bridge.propose({**it, "source": "assignrisk"}, now=now)
                    except Exception as e:  # noqa: BLE001
                        log(f"assignment check: {key} close not proposed: {e!r}")
                        lines.append(f"x{it['qty']}: couldn't be sent ({e!r:.120}) — buy it back in IBKR")
                        continue
                    out["made"].append(p)
                    try:
                        ours[json.dumps(close_key(it), default=str)]["pid"] = p.get("id")
                        save()
                    except Exception:  # noqa: BLE001
                        pass
                    if p.get("status") == "rejected":
                        lines.append(f"x{it['qty']}: the checks refused ({str(p.get('message') or '')[:160]}) — "
                                     f"buy it back in IBKR before the close")
                    else:
                        lines.append(f"x{it['qty']}: {it['rationale'].split('. ', 1)[-1]}")
                        ok_n += int(it["qty"])
                if lines:
                    sent_keys = "|".join(sorted(json.dumps(close_key(it), default=str) for it, _ in fresh))
                    ring(f"{tk}:closing:{today}:{sent_keys}", f"Assignment risk: {leg['symbol']}",
                         f"The system's sold {label} {r['why']}. Closing it today as one order — "
                         + " ".join(lines) + " A close goes out by itself after Claude's check at the one door; if "
                         "Claude can't look, it waits for your tap in Orders.", "high", "exits")
                # contracts no close covers: minus the ones this check sent earlier and still waiting / working,
                # the ones it sent now that went in, and closes someone else has waiting / working
                left_n = n_sys - sent_n - ok_n - sum(int(it["qty"]) for it, _ in waiting)
                if problem and left_n > 0 and (problem != "price" or _late(now)):
                    why_not = ("there is no live IBKR price to close it with" if problem == "price" else
                               "its bought leg isn't held to close with it")
                    ring(f"{tk}:cant:{today}", f"Assignment risk: {leg['symbol']}",
                         f"The system's sold {label} x{left_n} {r['why']}. It can't be closed automatically: "
                         f"{why_not}. Buy it back in IBKR before the close, or if it is exercised "
                         f"{_if_exercised(leg, left_n, held)}.", "high", "exits")
            if n_owner:
                what = {"expiry": "Buy it back before the close, or let it be exercised",
                        "dividend": "Buy it back before the close to keep the dividend on your side, or let it happen",
                        "deep": "Buy it back to avoid it, or let it happen"}[r["kind"]]
                cash = account_cash(snap, leg["acct"])
                cash_line = f" Cash now {_money(cash)}." if cash is not None and leg["right"] == "P" else ""
                ring(f"{tk}:by_owner", f"Assignment risk: your {label}",
                     f"Your sold {label} x{n_owner} {r['why']}. {what}: if it is exercised, "
                     f"{_if_exercised(leg, n_owner, held)}.{cash_line} The system places nothing for it.",
                     "high", "guard")
        keep = (today - timedelta(days=40)).isoformat()
        st["acted"] = {k: v for k, v in acted.items() if v >= keep}
        st["rung"] = {k: v for k, v in rung.items() if v >= keep}
        st["made"] = {k: v for k, v in (st.get("made") or {}).items() if isinstance(v, dict) and v.get("day", "") >= keep}
        save()
    return out


# ------------------------------------------------------------------ 2. after the fact
def _session(t) -> date | None:
    """The New York session day of a fill: 20:00 or later belongs to the next day."""
    from .mcal import session_day
    d = _ts(t)
    return session_day(d) if d else None


def assignments(rows: list[dict]) -> list[dict]:
    """Assigned SOLD legs in the real fills: the option bought back at 0 by no order (IBKR's assignment) and, in the
    same session, 100 shares a contract at its strike by no order — bought for a put, sold for a call. An exercise
    of a BOUGHT option goes the other way (the option leg is sold), an expiry has no stock leg. (pure)"""
    stk = [f for f in rows if str(f.get("sec") or "").upper() == "STK" and f.get("book") == "real"
           and not f.get("otype") and not f.get("ref")]
    out, used = [], set()
    for g in rows:
        if not (str(g.get("sec") or "").upper() == "OPT" and g.get("book") == "real" and _num(g.get("px")) <= 0
                and str(g.get("side") or "").upper() == "BOT" and not g.get("ref")
                and _num(g.get("qty")) > 0 and g.get("k") and g.get("exp")):
            continue
        right = str(g.get("right") or "").upper()[:1]
        side = "BOT" if right == "P" else "SLD"
        day = _session(g.get("t"))
        for f in stk:
            if (id(f) not in used and f.get("acct") == g.get("acct")
                    and str(f.get("sym") or "").upper() == str(g.get("sym") or "").upper()
                    and str(f.get("side") or "").upper() == side and abs(_num(f.get("px")) - _num(g.get("k"))) < 1e-6
                    and abs(_num(f.get("qty")) - 100 * _num(g.get("qty"))) < 1e-6 and _session(f.get("t")) == day):
                used.add(id(f))
                out.append(dict(id=str(g.get("id")), acct=str(g.get("acct")), symbol=str(g.get("sym")).upper(),
                                expiry=str(g.get("exp"))[:8], strike=_num(g.get("k")), right=right,
                                qty=int(round(_num(g.get("qty")))), t=g.get("t"), day=day))
                break
    return out


def _fills(state) -> list[dict]:
    j = _load(Path(state) / "journal" / "fills.json", {})
    return list(j.values()) if isinstance(j, dict) else list(j or [])


def check_assigned(bridge, remote, now: datetime, log=print, rows: list[dict] | None = None) -> list[dict]:
    """New assignments -> one push each, said from an account read made AFTER the assignment (waits up to
    WAIT_READ_MIN for one). The first run only remembers what is there."""
    state = Path(bridge.cfg.state_path)
    with _run_lock(state, "assigned") as ok:
        if not ok:
            return []
        p = state / "assign" / "assigned.json"
        st = _load(p, None)
        evs = assignments(rows if rows is not None else _fills(state))
        if st is None:
            _save(p, dict(seen=[e["id"] for e in evs][-500:]))
            return []
        seen = list(st.get("seen") or [])
        new = [e for e in evs if e["id"] not in set(seen)]
        if not new:
            return []
        snap = _load(state / "ibkr_live_snapshot.json", {})
        snap_at = _ts(snap.get("read_at") or snap.get("at"))      # when IBKR was read, not when the file was written
        acct0 = str(bridge.cfg.live.account)
        try:
            owned = system_shorts(bridge.store, acct0)          # the store's view: who sold it in the first place
        except Exception:  # noqa: BLE001
            owned = {}
        try:
            kept_now = kept(state, bridge.store, acct0, now)
        except Exception:  # noqa: BLE001
            kept_now = set()
        told = []
        for e in new:
            t = _ts(e.get("t"))
            if t is None or (now - t).total_seconds() > ASSIGNED_DAYS * 86400:
                seen.append(e["id"])
                continue
            after = bool(snap_at and snap_at > t)
            if not after and (now - t).total_seconds() < WAIT_READ_MIN * 60:
                continue                              # not yet: wait for an account read made after it
            seen.append(e["id"])
            _save(p, dict(seen=seen[-500:]))         # marked BEFORE the push: an error later never repeats it
            label = _pretty(e["symbol"], e["expiry"], e["strike"], e["right"])
            n, sym = 100 * e["qty"], e["symbol"]
            k = leg_key(e["acct"], sym, e["expiry"], e["strike"], e["right"])
            whose = "The system's" if k in owned else "Your"
            early = _date(e["expiry"]) and e["day"] and e["day"] < _date(e["expiry"])
            did = (f"bought {n} {sym} at {e['strike']:g} ({_money(n * e['strike'])})" if e["right"] == "P"
                   else f"sold {n} {sym} at {e['strike']:g}")
            body = f"{whose} sold {label} x{e['qty']} was assigned{' early' if early else ' at expiry'}: IBKR {did}."
            if after:
                held = stock_held(snap, e["acct"], sym)
                body += f" Held now: {held:+g} {sym}."
                if e["right"] == "C":
                    body += (" The account is short them — the short-stock alarm prepares a buy-to-cover for your "
                             "tap." if held < 0 else " The account isn't short.")
                cash = account_cash(snap, e["acct"])
                if cash is not None:
                    body += (f" Cash {_money(cash)}" + (" — under zero: a margin loan until the shares go; new buys "
                                                        "wait." if cash < 0 else "."))
            else:
                body += " The next account read shows what is held now."
            kl = [x for x in kept_now if x[0] == e["acct"] and x[1] == sym and x[2] == e["expiry"] and x[4] == e["right"]]
            if kl:
                body += (f" The spread's bought {kl[0][3]:g}{e['right']} stays with the shares: together they carry "
                         f"the spread's risk; nothing sells it alone while they're held, and if it's in the money at "
                         f"expiry IBKR exercises it.")
            try:
                remote.alert(f"Assigned: {sym}", body, sym, "high", "guard", book="real", route=False, must=True)
            except Exception as ex:  # noqa: BLE001
                log(f"assignment watch: push failed: {ex!r}")
            told.append(e)
        _save(p, dict(seen=seen[-500:]))
        return told


_KEPT: dict = {}


def kept(state, store, default_acct: str, now: datetime | None = None) -> set:
    """{(acct, SYM, expiry, strike, right)} — the bought leg of one of the SYSTEM's spreads whose sold leg was
    assigned, while the shares the assignment left are still in that account: no rule sells it alone. Only the
    spread's own bought leg (the strike it was opened with), never another option of the same name."""
    state = Path(state)
    fp, sp = state / "journal" / "fills.json", state / "ibkr_live_snapshot.json"
    try:
        sig = (fp.stat().st_mtime if fp.exists() else 0, sp.stat().st_mtime if sp.exists() else 0, id(store))
    except OSError:
        sig = None
    hit = _KEPT.get(str(state))
    if hit and hit[0] == sig and _time.time() - hit[1] < 60:
        return hit[2]
    snap = _load(sp, None)
    if not isinstance(snap, dict):
        return hit[2] if hit else set()
    today = (now or datetime.now(timezone.utc)).astimezone(ET).date()
    rows = snap.get("all_positions") or []
    evs = [e for e in assignments(_fills(state)) if (_date(e["expiry"]) or date.min) >= today]
    owned = system_shorts(store, default_acct) if (evs and store is not None) else {}
    out = set()
    for e in evs:
        s = owned.get(leg_key(e["acct"], e["symbol"], e["expiry"], e["strike"], e["right"]))
        if not s or s["type"] not in SPREAD_TYPES:
            continue
        stock = stock_held(snap, e["acct"], e["symbol"])
        if (e["right"] == "P" and stock < 100) or (e["right"] == "C" and stock > -100):
            continue                                  # the shares are gone: the bought leg is on its own again
        for lk, pq in s["partners"].items():
            if pq > 0 and any(str(r.get("sec_type") or "") == "OPT" and _num(r.get("qty")) > 0
                   and str(r.get("account") or "") == e["acct"] and str(r.get("symbol") or "").upper() == e["symbol"]
                   and str(r.get("expiry"))[:8] == e["expiry"] and str(r.get("right") or "").upper()[:1] == e["right"]
                   and abs(_num(r.get("strike")) - lk) < 1e-6 for r in rows):
                out.add((e["acct"], e["symbol"], e["expiry"], float(lk), e["right"]))
    _KEPT[str(state)] = (sig, _time.time(), out)
    return out
