"""Too much of one bet. Sectors do not show that names of one theme fall together. This measures how the real book actually MOVES:

  exposure   every real position + every live opening order waiting or working (7 days), in dollars of stock:
             stocks/ETFs at value x leverage (TQQQ 3x), bought calls +0.5 delta, bought puts -0.5 (hedges count
             against), sold puts +0.3, covered calls -0.3, put spreads at their width. Bonds, cash, gold and
             unleveraged broad index funds are left out of the groups (they're the diversifiers).
  linked     names whose daily returns over the last LOOKBACK days correlate >= LINK with each other.
  caps       one linked group <= GROUP_CAP of the real account; the whole book's 95% bad-week loss
             (1.65 x sqrt(5) x daily portfolio sigma from the covariance) <= WEEK_CAP.

`adjust(intent, ...)` runs in Bridge.propose for live openings: a buy that would push its group or the bad-week
loss over a cap is SHRUNK to fit (meta.corr.shrunkFrom + a line in the rationale), or refused when less than a
quarter fits. `violation(...)` re-checks at approval (TOLERANCE on top). Exits, protective stops, hedges and the
long-term funds are never touched. No price history (new listings) = no verdict; the other caps still apply.
`groups(...)` -> the sleeves doc `together` block (app: Sleeves -> Moves together).
"""
from __future__ import annotations

import json
import math
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from .config import LONG_TERM_FUNDS
from .files import read, write
from .greeks import LEVERAGE

LINK = 0.50
GROUP_CAP = 0.50
WEEK_CAP = 0.10
LOOKBACK = 100
MIN_OVERLAP = 50
TOLERANCE = 1.10
OPEN = ("proposed", "approved", "submitted")
ADDS = ("stock_buy", "option_buy", "csp_open", "put_spread_open")
SKIP_SECTORS = ("Bonds & cash", "Gold")


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def _lev(sym: str) -> float:
    return float(LEVERAGE.get(str(sym).upper(), 1))


def grouped(sym: str, state) -> bool:
    """Does this symbol take part in the groups? (diversifiers don't)"""
    from .sectors import sector_of
    sec = sector_of(sym, state)
    if sec in SKIP_SECTORS:
        return False
    if sec == "Index" and _lev(sym) == 1.0:
        return False
    return True


# ------------------------------------------------------------------ exposure
def _units(it: dict) -> tuple[float, float]:
    """(shares-equivalent per unit of qty, dollars per unit when no price is needed) for an opening intent."""
    t, right = it.get("type"), str(it.get("right") or "").upper()[:1]
    if t == "stock_buy":
        return 0.0, float(it.get("limit") or 0) * _lev(it.get("symbol"))
    if t == "option_buy":
        return (50.0 if right == "C" else -50.0), 0.0
    if t == "csp_open":
        return 30.0, 0.0
    if t == "cc_open":
        return -30.0, 0.0
    if t == "put_spread_open":
        return 0.0, (float(it.get("short_strike") or 0) - float(it.get("long_strike") or 0)) * 100
    return 0.0, 0.0


def intent_usd(it: dict, last: float | None) -> float:
    sh, usd = _units(it)
    q = abs(float(it.get("qty") or 0))
    return q * (usd + sh * float(last or 0) * _lev(it.get("symbol")))


def opt_delta(p: dict, spot: float | None) -> float:
    """Black-Scholes delta of one long contract from its own price (IV solved), else 0.5 / -0.5."""
    right = str(p.get("right") or "").upper()[:1] or "C"
    fallback = 0.5 if right == "C" else -0.5
    try:
        from .optmath import delta, solve_iv
        S, K, px = float(spot or 0), float(p.get("strike") or 0), float(p.get("market_price") or 0)
        exp = datetime.strptime(str(p.get("expiry")), "%Y%m%d").date()
        T = max(1, (exp - date.today()).days) / 365
        if not (S and K and px):
            return fallback
        iv = solve_iv(px, S, K, T, right)
        return delta(S, K, T, iv, right) if iv else fallback
    except Exception:  # noqa: BLE001
        return fallback


def position_usd(p: dict, last: float | None) -> float:
    q = float(p.get("qty") or 0)
    sym = p.get("symbol")
    if str(p.get("sec_type")) == "OPT":
        d = opt_delta(p, last)                      # per long contract, signed (put < 0)
        return q * 100 * d * float(last or 0) * _lev(sym)
    px = float(p.get("market_price") or 0)
    if last and (not px or abs(px - float(p.get("avg_cost") or 0)) < 1e-6):
        px = float(last)                      # snapshot fell back to cost (no live price) -> last close
    return q * px * _lev(sym)


def book(snap: dict, store=None, now: datetime | None = None, skip_intent: dict | None = None) -> list[dict]:
    """[{symbol, kind held|order, intent|position}] — the real book incl. live openings waiting / working."""
    out = []
    for p in snap.get("all_positions") or []:
        if float(p.get("qty") or 0):
            out.append(dict(symbol=str(p["symbol"]).upper(), kind="held", position=p))
    if store is not None:
        cut = (now or datetime.now().astimezone()) - timedelta(days=7)
        skipped = False
        for pr in store.list(statuses=OPEN, limit=500):
            it = pr["intent"]
            if it.get("account") != "live" or it.get("type") not in ADDS + ("cc_open",):
                continue
            if skip_intent is not None and not skipped and it == skip_intent:
                skipped = True
                continue
            try:
                if datetime.fromisoformat(pr["created_at"]) < cut:
                    continue
            except (TypeError, ValueError):
                pass
            out.append(dict(symbol=str(it.get("symbol", "")).upper(), kind="order", intent=it, status=pr["status"]))
    return out


def net_liq(snap: dict) -> float:
    cards = [c for c in snap.get("accounts") or [] if c.get("netLiq") is not None]
    if cards:
        return sum(float(c["netLiq"]) for c in cards)
    a = snap.get("account") or {}
    return float(a.get("net_liq") or 0)


# ------------------------------------------------------------------ prices
def _fetch(symbols: list[str]) -> dict[str, dict[str, float]]:
    import yfinance as yf
    out: dict[str, dict[str, float]] = {}
    if not symbols:
        return out
    df = yf.download(symbols, period="8mo", interval="1d", auto_adjust=True, progress=False, group_by="ticker",
                     threads=6)
    for s in symbols:
        try:
            sub = df[s] if getattr(df.columns, "nlevels", 1) > 1 else df
            out[s] = {str(i.date()): float(v) for i, v in sub["Close"].dropna().items()}
        except Exception:  # noqa: BLE001
            out[s] = {}
    return out


ASK_AGAIN_S = 60                     # after a failed download: a tap in this time is answered at once
_failed: dict[Path, float] = {}


def closes(state, symbols, today: date | None = None) -> dict[str, dict[str, float]]:
    """Daily closes per symbol, cached per day in .state/corr/closes-<date>.json (weekdays only)."""
    today = today or date.today()
    p = Path(state) / "corr" / f"closes-{today.isoformat()}.json"
    cache = _load(p, {})
    need = sorted({s for s in symbols if s and s not in cache})[:60]
    if need and time.monotonic() - _failed.get(p, -ASK_AGAIN_S) >= ASK_AGAIN_S:
        try:
            got = _fetch(need)
        except Exception:  # noqa: BLE001
            got = {}
        if not any(got.values()):                      # a failed download is not kept for the day
            _failed[p] = time.monotonic()
            need = []
        for s in need:
            cache[s] = {d: v for d, v in (got.get(s) or {}).items() if date.fromisoformat(d).weekday() < 5}
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            write(p, json.dumps(cache))
            for old in p.parent.glob("closes-*.json"):
                if old != p:
                    old.unlink(missing_ok=True)
        except OSError:
            pass
    return {s: cache.get(s) or {} for s in symbols}


def returns(cl: dict[str, dict[str, float]]) -> dict[str, dict[str, float]]:
    out = {}
    for s, series in cl.items():
        ds = sorted(series)[-(LOOKBACK + 1):]
        out[s] = {ds[i]: series[ds[i]] / series[ds[i - 1]] - 1 for i in range(1, len(ds)) if series[ds[i - 1]]}
    return out


def corr(a: dict[str, float], b: dict[str, float]) -> float | None:
    ds = [d for d in a if d in b]
    if len(ds) < MIN_OVERLAP:
        return None
    xa, xb = [a[d] for d in ds], [b[d] for d in ds]
    ma, mb = sum(xa) / len(xa), sum(xb) / len(xb)
    va = sum((x - ma) ** 2 for x in xa)
    vb = sum((x - mb) ** 2 for x in xb)
    if not va or not vb:
        return None
    return sum((x - ma) * (y - mb) for x, y in zip(xa, xb)) / math.sqrt(va * vb)


def cov(a: dict[str, float], b: dict[str, float]) -> float | None:
    ds = [d for d in a if d in b]
    if len(ds) < MIN_OVERLAP:
        return None
    xa, xb = [a[d] for d in ds], [b[d] for d in ds]
    ma, mb = sum(xa) / len(xa), sum(xb) / len(xb)
    return sum((x - ma) * (y - mb) for x, y in zip(xa, xb)) / (len(ds) - 1)


# ------------------------------------------------------------------ the maths
def exposures(items: list[dict], last: dict[str, float]) -> dict[str, float]:
    """{SYMBOL: signed dollars of stock exposure}."""
    out: dict[str, float] = {}
    for x in items:
        s = x["symbol"]
        usd = position_usd(x["position"], last.get(s)) if x["kind"] == "held" else intent_usd(x["intent"], last.get(s))
        out[s] = out.get(s, 0.0) + usd
    return out


def week_loss(exp: dict[str, float], rets: dict[str, dict[str, float]]) -> float:
    """95% one-week loss estimate in dollars (normal approx; symbols without history are left out)."""
    syms = [s for s in exp if rets.get(s)]
    var = 0.0
    for i, a in enumerate(syms):
        for b in syms[i:]:
            c = cov(rets[a], rets[b])
            if c is None:
                continue
            var += (1 if a == b else 2) * exp[a] * exp[b] * c
    return 1.65 * math.sqrt(max(0.0, var) * 5)


def linked(sym: str, exp: dict[str, float], rets: dict, state) -> list[tuple[str, float]]:
    """[(symbol, rho)] of grouped holdings/orders moving with `sym` (rho >= LINK), strongest first."""
    out = []
    for s in exp:
        if s == sym or not grouped(s, state) or not rets.get(s) or not rets.get(sym):
            continue
        r = corr(rets[sym], rets[s])
        if r is not None and r >= LINK:
            out.append((s, r))
    return sorted(out, key=lambda x: -x[1])


def clusters(exp: dict[str, float], rets: dict, state) -> list[dict]:
    """Average-linkage groups (rho >= LINK) of the grouped names with positive exposure."""
    names = [s for s in exp if exp[s] > 0 and grouped(s, state) and rets.get(s)]
    rho = {}
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            rho[(a, b)] = rho[(b, a)] = corr(rets[a], rets[b])
    groups = [[s] for s in names]

    def avg(g1, g2):
        v = [rho.get((a, b)) for a in g1 for b in g2]
        v = [x for x in v if x is not None]
        return sum(v) / len(v) if v else -1.0
    while len(groups) > 1:
        best, pair = -1.0, None
        for i in range(len(groups)):
            for j in range(i + 1, len(groups)):
                a = avg(groups[i], groups[j])
                if a > best:
                    best, pair = a, (i, j)
        if best < LINK or pair is None:
            break
        i, j = pair
        groups[i] += groups.pop(j)
    out = []
    for g in groups:
        within = [rho.get((a, b)) for k, a in enumerate(g) for b in g[k + 1:]]
        within = [x for x in within if x is not None]
        out.append(dict(members=sorted(g, key=lambda s: -exp[s]), usd=sum(exp[s] for s in g),
                        avgCorr=round(sum(within) / len(within), 2) if within else None))
    return sorted(out, key=lambda g: -g["usd"])


def name_of(members: list[str], state) -> str:
    from .sectors import sector_of
    votes: dict[str, int] = {}
    for s in members:
        k = sector_of(s, state)
        votes[k] = votes.get(k, 0) + 1
    return max(votes, key=votes.get) if votes else "Group"


# ------------------------------------------------------------------ public
def applies(intent: dict, state) -> bool:
    sym = str(intent.get("symbol", "")).upper()
    return (intent.get("account") == "live" and intent.get("type") in ADDS and intent.get("purpose") != "core"
            and sym not in LONG_TERM_FUNDS and not (intent.get("meta") or {}).get("hedge")
            and not (intent.get("type") == "option_buy" and str(intent.get("right") or "").upper()[:1] == "P")
            and grouped(sym, state))


def assess(intent: dict, state, snap: dict, store=None, now: datetime | None = None, skip_self: bool = False,
           fetch=None) -> dict | None:
    """Group + bad-week check for one live opening. -> {linked, groupPct, groupAfterPct, weekPct, weekAfterPct,
    fitQty, violation} or None when it doesn't apply / no data."""
    if not applies(intent, state):
        return None
    sym = str(intent["symbol"]).upper()
    nl = net_liq(snap)
    if nl <= 0:
        return None
    items = book(snap, store, now, skip_intent=intent if skip_self else None)
    syms = sorted({x["symbol"] for x in items} | {sym})
    cl = (fetch or (lambda s: closes(state, s, (now or datetime.now()).date())))(syms)
    rets = returns(cl)
    if not cl.get(sym):
        raise RuntimeError(f"no prices for {sym}")
    if not rets.get(sym):
        return dict(note=f"no price history for {sym} — group check skipped")
    last = {s: (cl[s][max(cl[s])] if cl.get(s) else None) for s in syms}
    exp = exposures(items, last)
    unit = intent_usd({**intent, "qty": 1}, last.get(sym))
    qty = int(float(intent.get("qty") or 0))
    if unit <= 0 or qty <= 0:
        return None
    lk = linked(sym, exp, rets, state)
    group_before = exp.get(sym, 0.0) + sum(exp[s] for s, _ in lk)
    after_exp = dict(exp)
    after_exp[sym] = after_exp.get(sym, 0.0) + unit * qty
    wl_before = week_loss(exp, rets)
    wl_after = week_loss(after_exp, rets)
    cap_g, cap_w = GROUP_CAP * nl, WEEK_CAP * nl
    fit = qty
    why = []
    if group_before + unit * qty > cap_g:
        fit = min(fit, max(0, int((cap_g - group_before) // unit)))
        why.append(f"{', '.join([sym] + [s for s, _ in lk[:4]])} move together (rho "
                   f"{min(r for _, r in lk):.2f}+) and would be {(group_before + unit * qty) / nl:.0%} of the real "
                   f"account (cap {GROUP_CAP:.0%})" if lk else
                   f"{sym} alone would be {(group_before + unit * qty) / nl:.0%} of the real account (cap {GROUP_CAP:.0%})")
    if wl_after > cap_w and wl_after > wl_before:
        q = fit
        while q > 0:
            e2 = dict(exp)
            e2[sym] = e2.get(sym, 0.0) + unit * q
            if week_loss(e2, rets) <= cap_w:
                break
            q -= 1
        fit = min(fit, q)
        why.append(f"a bad week (95%) could cost {wl_after / nl:.1%} of the account with it (cap {WEEK_CAP:.0%})")
    return dict(linked=[dict(symbol=s, rho=round(r, 2)) for s, r in lk[:6]],
                groupPct=round(group_before / nl, 4), groupAfterPct=round((group_before + unit * qty) / nl, 4),
                weekPct=round(wl_before / nl, 4), weekAfterPct=round(wl_after / nl, 4),
                fitQty=fit, qty=qty, violation="; ".join(why) or None)


def adjust(intent: dict, state, snap: dict, store=None, now: datetime | None = None, fetch=None) -> tuple[dict, str | None]:
    """At propose: shrink to fit the caps (>= a quarter of the size), else refuse. -> (intent, refusal | None)."""
    try:
        a = assess(intent, state, snap, store, now, fetch=fetch)
    except Exception:  # noqa: BLE001 — a failed check never blocks; the other caps still apply
        return intent, None
    if not a:
        return intent, None
    m = dict(intent.get("meta") or {})
    m["corr"] = {k: v for k, v in a.items() if k not in ("violation",)}
    if not a.get("violation"):
        return {**intent, "meta": m}, None
    qty, fit = a["qty"], a["fitQty"]
    if fit >= max(1, math.ceil(qty / 4)):
        m["corr"]["shrunkFrom"] = qty
        line = f"Size cut {qty} -> {fit}: {a['violation']}."
        return {**intent, "qty": fit, "meta": m,
                "rationale": (str(intent.get("rationale") or "") + " " + line).strip()}, None
    return {**intent, "meta": m}, f"too much of one bet: {a['violation']}"


def violation(intent: dict, state, store=None, now: datetime | None = None, fetch=None, account=None) -> str | None:
    """At approval: refuse only when it's clearly over (TOLERANCE) — prices move between propose and tap.
    Raises when it can't be judged."""
    if not applies(intent, state):
        return None
    snap = read(Path(state) / "ibkr_live_snapshot.json", {})
    if not snap:                                          # nothing saved yet: the account as IBKR just gave it
        if account is None:
            raise RuntimeError("what you hold at IBKR isn't known yet")
        snap = dict(account=dict(net_liq=account.net_liq), all_positions=[vars(p) for p in account.positions])
    a = assess(intent, state, snap, store, now, skip_self=True, fetch=fetch)
    if not a or not a.get("violation"):
        return None
    nl = net_liq(snap)
    if a["groupAfterPct"] > GROUP_CAP * TOLERANCE or (a["weekAfterPct"] > WEEK_CAP * TOLERANCE
                                                      and a["weekAfterPct"] > a["weekPct"]):
        return f"too much of one bet: {a['violation']}" if nl else None
    return None


def groups(state, snap: dict, store=None, now: datetime | None = None, fetch=None) -> dict:
    """-> {groups:[{name, members, usd, pct, avgCorr, over}], weekLoss {usd, pct, cap}, caps, notes}."""
    nl = net_liq(snap)
    items = book(snap, store, now)
    syms = sorted({x["symbol"] for x in items})
    if not nl or not syms:
        return dict(groups=[], weekLoss=None, caps=dict(group=GROUP_CAP, week=WEEK_CAP, link=LINK), notes=[])
    cl = (fetch or (lambda s: closes(state, s, (now or datetime.now()).date())))(syms)
    rets = returns(cl)
    last = {s: (cl[s][max(cl[s])] if cl.get(s) else None) for s in syms}
    exp = exposures(items, last)
    held_only = exposures([x for x in items if x["kind"] == "held"], last)
    gs = []
    notes = []
    for g in clusters(exp, rets, state):
        pct = g["usd"] / nl
        gs.append(dict(name=name_of(g["members"], state) if len(g["members"]) > 1 else g["members"][0],
                       members=g["members"], usd=round(g["usd"], 2), pct=round(pct, 4),
                       heldPct=round(sum(held_only.get(s, 0.0) for s in g["members"]) / nl, 4),
                       avgCorr=g["avgCorr"], over=pct > GROUP_CAP))
        if pct > GROUP_CAP:
            notes.append(f"{gs[-1]['name']} ({', '.join(g['members'][:5])}) is {pct:.0%} of your real money with "
                         f"the waiting orders (cap {GROUP_CAP:.0%}): new buys there are cut or wait.")
    wl = week_loss(exp, rets)
    if wl > WEEK_CAP * nl:
        notes.append(f"A bad week (95%) could cost about {wl / nl:.1%} of the account (cap {WEEK_CAP:.0%}): new "
                     f"buys that add to it are cut.")
    missing = [s for s in syms if not rets.get(s)]
    return dict(groups=gs[:8], weekLoss=dict(usd=round(wl, 2), pct=round(wl / nl, 4), cap=WEEK_CAP),
                caps=dict(group=GROUP_CAP, week=WEEK_CAP, link=LINK), notes=notes, noHistory=missing,
                diversifiers="bonds, cash, gold and unleveraged index funds aren't grouped")
