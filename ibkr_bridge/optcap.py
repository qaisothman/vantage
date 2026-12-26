"""Option-bet cap: limits the size of one option bet and the option losses of one week.

It counts every REAL bought option and debit spread (SPY included):
  - the premium of one bet is at most MAX_BET;
  - the week's option result may not go below -WEEK_LOSS: the New York week's realized option P&L (fees included,
    whoever placed the trade) minus the premium of option bets OPENED this week that are still open (they can
    still be lost) minus the new bet. After that, no new option bets until the next Monday.
  - hedges are protection: not counted and not capped.
In the system: adjust() shrinks a bet to the room left (at least 1 contract), violation() refuses it (HARD: a
tap in the app can't waive it). Bets placed in the IBKR app can't be stopped, only reported: watch() rings once
per new app option buy over the cap, and once when the week passes the limit. Numbers come from the same fills
and pairing as the P&L page (pnlbook.settle).
"""
from __future__ import annotations

import fcntl
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .store import ET

MAX_BET = 500.0        # dollars of premium in one bet
WEEK_LOSS = 1000.0      # dollars the week's option bets may lose
BET_TYPES = ("option_buy", "debit_spread_open")
PROTECTION = ("hedge",)
CACHE_S = 60


def is_protection(meta: dict | None, strategy: str | None = None) -> bool:
    m = meta or {}
    return bool(m.get("hedge")) or (m.get("strategy") or strategy) in PROTECTION


def is_bet(intent: dict) -> bool:
    return intent.get("account") == "live" and intent.get("type") in BET_TYPES \
        and not is_protection(intent.get("meta"))


def bet_cost(intent: dict) -> float:
    try:
        return round(int(intent.get("qty") or 0) * float(intent.get("limit") or 0) * 100.0, 2)
    except (TypeError, ValueError):
        return 0.0


def _week_start(now: datetime) -> date:
    d = now.astimezone(ET).date()
    return d - timedelta(days=d.weekday())


def openings(fills: list[dict], start: date) -> tuple[dict, list[dict]]:
    """Real option fills in time order (combo rows dropped when their legs are there, as on the P&L page)
    -> ({contract key: contracts OPENED since `start`}, [the opening rows since start with their signed
    premium]). A buy that covers a short, or a sale that closes a long, opens nothing: buying back a sold
    option is not a bet, and the sold leg of a spread is premium received."""
    from .pnlbook import OPTION_SECS, _dedupe_bags, _fill_key, ny_date
    use, _ = _dedupe_bags([f for f in fills if f.get("book") == "real"
                           and str(f.get("sec") or "").upper() in OPTION_SECS])
    running: dict = {}
    qty: dict = {}
    rows: list[dict] = []
    for f in sorted(use, key=lambda x: str(x.get("t"))):
        try:
            q, px = float(f.get("qty") or 0), float(f.get("px") or 0)
        except (TypeError, ValueError):
            continue
        if q <= 0:
            continue
        key = _fill_key(f)
        buy = str(f.get("side") or "").upper().startswith("B")
        cur = running.get(key, 0.0)
        opening = max(0.0, q - max(0.0, -cur)) if buy else max(0.0, q - max(0.0, cur))
        running[key] = cur + (q if buy else -q)
        try:
            d = ny_date(f["t"])
        except Exception:  # noqa: BLE001
            continue
        if opening > 0 and d >= start:
            qty[key] = qty.get(key, 0.0) + opening
            mult = float(f.get("mult") or 100.0)
            if str(f.get("sec")).upper() == "BAG" and mult <= 1.0:
                mult = 100.0
            rows.append(dict(key=key, perm=str(f.get("perm") or f.get("id")), ref=f.get("ref"), t=f.get("t"),
                             sym=f.get("sym"), premium=(1 if buy else -1) * opening * px * mult,
                             desc=f"{f.get('sym')} {f.get('exp') or ''} {f.get('k') or ''}{f.get('right') or ''}".strip()))
    return qty, rows


def week_from(fills: list[dict], owner_of, snapshot: dict | None, closes: dict | None, now: datetime,
              pending: float = 0.0) -> dict:
    """Pure. -> {start, realized (this week's option P&L, fees in), openRisk (premium still open in option bets
    opened this week, net per underlying and expiry: a debit spread counts its net debit), pending (bets approved or
    working that the fills don't show yet), worst = realized - openRisk - pending}."""
    from .pnlbook import OPTION_SECS, settle
    start = _week_start(now)
    events, open_pos, _, _, _, _ = settle(fills, owner_of, snapshot, closes, now.astimezone(ET).date())
    realized = sum(float(e.get("amount") or 0) for e in events
                   if e.get("kind") == "options" and e.get("d") and e["d"] >= start
                   and not is_protection(None, e.get("strategy")))
    opened, rows = openings(fills, start)
    still: dict = {}
    for P in open_pos:
        if P.sec not in OPTION_SECS:
            continue
        n = 0.0 if is_protection(None, P.strategy) else min(float(P.qty), float(opened.get(P.key, 0.0)))
        still[P.key] = (n, P.side)                         # what of it was opened this week and is still open
    orders: dict = {}
    for r in rows:                                         # net only the legs of ONE order
        n, side = still.get(r["key"], (0.0, None))         # (a debit spread = its net debit); a short sold in
        if n <= 0 or (side == "long") != (r["premium"] > 0):   # another order never hides a bought bet
            continue
        orders[r["perm"]] = orders.get(r["perm"], 0.0) + r["premium"] * n / float(opened[r["key"]])
    risk = sum(max(0.0, v) for v in orders.values())
    return dict(start=start.isoformat(), realized=round(realized, 2), openRisk=round(risk, 2),
                pending=round(float(pending), 2), worst=round(realized - risk - float(pending), 2))


_CACHE: dict = {}


def _pending(store, fills: list[dict], start: date, skip: str | None = None) -> float:
    """Premium of real option bets that can still cost money but aren't in the fills yet: the unfilled rest of
    every WORKING bet whatever day it went in (a GTC bet from last week can fill this week), and this week's
    filled bets the journal hasn't recorded yet (it records every ~5 minutes)."""
    if store is None:
        return 0.0
    from .pnlbook import _fill_key
    per: dict = {}
    for f in fills:                                        # contracts filled per order: the most of any one leg
        if f.get("ref") and f.get("book") == "real":
            k = (str(f["ref"]), _fill_key(f))
            try:
                per[k] = per.get(k, 0.0) + float(f.get("qty") or 0)
            except (TypeError, ValueError):
                pass
    filled: dict = {}
    for (ref, _), q in per.items():
        filled[ref] = max(filled.get(ref, 0.0), q)
    tot = 0.0
    for p in store.list(statuses=("approved", "submitted", "filled"), limit=400):
        it = p["intent"]
        if p["id"] == skip or not is_bet(it):
            continue
        qty = float(it.get("qty") or 0)
        if qty <= 0:
            continue
        each = bet_cost(it) / qty
        if p["status"] in ("approved", "submitted"):
            tot += each * max(0.0, qty - filled.get(p["id"], 0.0))
            continue
        if p["id"] in filled:
            continue
        try:
            t = datetime.fromisoformat(str(p.get("submitted_at") or p.get("updated_at") or p["created_at"]))
        except (TypeError, ValueError, KeyError):
            continue
        if t.astimezone(ET).date() >= start:
            tot += bet_cost(it)
    return tot


def _read_fills(state) -> list[dict]:
    """A missing or unreadable fills file is unknown, not 'no losses this week'. The rows read here are the ones
    used (a second read could catch a half-written file and see no fills)."""
    fp = Path(state) / "journal" / "fills.json"
    try:
        j = json.loads(fp.read_text())
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"the trade journal ({fp.name}) can't be read: {e}") from e
    return list(j.values()) if isinstance(j, dict) else list(j or [])


def week(state, store, now: datetime | None = None, skip: str | None = None) -> dict:
    """This week's option numbers. The fills part is cached CACHE_S per journal version; what the store has
    working or approved is read fresh on every call, so two taps within a minute can't both pass on old
    numbers."""
    now = now or datetime.now(timezone.utc)
    from .pnlbook import load_inputs, owner_lookup
    fp = Path(state) / "journal" / "fills.json"
    try:
        ver = fp.stat().st_mtime
    except OSError:
        ver = None
    key = (str(state), ver, _week_start(now).isoformat())
    hit = _CACHE.get(key)
    if hit and (now - hit[0]).total_seconds() < CACHE_S:
        base, fills = hit[1], hit[2]
    else:
        fills = _read_fills(state)
        x = load_inputs(state, now)
        base = week_from(fills, owner_lookup(store), x["snapshot"], x["closes"], now)
        if len(_CACHE) > 32:
            _CACHE.clear()
        _CACHE[key] = (now, base, fills)
    pend = _pending(store, fills, _week_start(now), skip)
    return dict(base, pending=round(pend, 2), worst=round(float(base["realized"]) - float(base["openRisk"]) - pend, 2))


def room(state, store, now: datetime | None = None) -> float:
    """Premium a new bet may have now: at most MAX_BET and what the week has left before -WEEK_LOSS."""
    w = week(state, store, now)
    return max(0.0, min(MAX_BET, WEEK_LOSS + float(w["worst"])))


def adjust(state, store, intent: dict, now: datetime | None = None) -> tuple[dict, str | None]:
    """Shrink a real option bet to the room left (whole contracts, at least 1). Never grows one. Never raises."""
    try:
        if not is_bet(intent):
            return intent, None
        cost = bet_cost(intent)
        per = cost / max(1, int(intent.get("qty") or 1))
        r = room(state, store, now)
        if cost <= r + 1e-6 or per <= 0:
            return intent, None
        fit = int(r // per)
        if fit < 1:
            return intent, None                          # violation() refuses it with the reason
        q0 = int(intent["qty"])
        note = (f"Option-bet cap: {q0} -> {fit} contracts so the premium stays within "
                f"${r:,.0f} (max ${MAX_BET:,.0f} a bet, ${WEEK_LOSS:,.0f} a week).")
        m = {**(intent.get("meta") or {}), "optcap": dict(shrunkFrom=q0, room=round(r, 2))}
        out = {**intent, "qty": fit, "meta": m,
               "rationale": (str(intent.get("rationale") or "") + " " + note).strip()}
        return out, note
    except Exception:  # noqa: BLE001 — the check at approval still refuses an oversized bet
        return intent, None


def violation(state, store, intent: dict, now: datetime | None = None, pid: str | None = None) -> str | None:
    """HARD. An oversized bet, or one that could take the week's option result past -WEEK_LOSS. Unknown = refused."""
    if not is_bet(intent):
        return None
    cost = bet_cost(intent)
    if cost > MAX_BET + 0.01:
        return (f"option bet: ${cost:,.0f} of premium is over the ${MAX_BET:,.0f} cap for one bet")
    try:
        w = week(state, store, now, skip=pid)
    except Exception as e:  # noqa: BLE001
        return f"option bet: couldn't read this week's option result ({e}) — no new option bet"
    if float(w["worst"]) - cost < -WEEK_LOSS - 0.01:
        return (f"option bet: this week's options are at ${w['realized']:+,.0f} realized with "
                f"${w['openRisk'] + w.get('pending', 0):,.0f} of bets still open — ${cost:,.0f} more could take the week "
                f"past the ${WEEK_LOSS:,.0f} weekly limit; no new option bets until Monday")
    return None


# ------------------------------------------------------------------ the owner's IBKR-app bets: told, not stopped
def _warned_path(state) -> Path:
    return Path(state) / "optcap" / "warned.json"


def watch(state, store, alert, now: datetime | None = None, log=print) -> list[str]:
    """Ring once for each new real option BUY the owner placed in the IBKR app (no orderRef) costing more than MAX_BET
    (by order: permId), and once a week when the week's option result passes -WEEK_LOSS. alert(title, body). Never raises."""
    now = now or datetime.now(timezone.utc)
    sent: list[str] = []
    try:
        from .pnlbook import OPTION_SECS, load_inputs
        p = _warned_path(state)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p.with_suffix(".lock"), "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            seen = json.loads(p.read_text()) if p.exists() else {}
            orders = seen.setdefault("orders", {})
            weeks = seen.setdefault("weeks", {})
            x = load_inputs(state, now)
            start = _week_start(now)

            def save():
                tmp = p.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps(seen, indent=1))
                tmp.replace(p)
            cut = now - timedelta(days=3)
            _, rows = openings(x["fills"], cut.astimezone(ET).date())
            by_order: dict[str, dict] = {}
            for r in rows:                                 # the owner's IBKR-app orders only (no orderRef)
                if r.get("ref"):
                    continue
                try:
                    t = datetime.fromisoformat(str(r["t"]).replace("Z", "+00:00"))
                except (TypeError, ValueError):
                    continue
                if t < cut:
                    continue
                o = by_order.setdefault(r["perm"], dict(cost=0.0, sym=r["sym"], descs=[], t=t))
                o["cost"] += r["premium"]                  # bought legs +, sold legs - (a spread = its net debit)
                if r["premium"] > 0:
                    o["descs"].append(r["desc"])
            for k, o in sorted(by_order.items(), key=lambda kv: kv[1]["t"]):
                if k in orders or o["cost"] <= MAX_BET + 0.01:
                    continue
                alert(f"Option bet over the ${MAX_BET:,.0f} cap: {o['sym']}",
                      f"You bought {', '.join(o['descs']) or o['sym']} for ${o['cost']:,.0f} of premium (net) in the "
                      f"IBKR app. The cap is ${MAX_BET:,.0f} a bet. The system can't stop app trades; it counts them in "
                      f"the week's ${WEEK_LOSS:,.0f} limit.")
                orders[k] = now.isoformat(timespec="seconds")      # remembered only once the ring went out
                save()
                sent.append(k)
            from .pnlbook import owner_lookup
            w = week_from(x["fills"], owner_lookup(store), x["snapshot"], x["closes"], now)
            wk = start.isoformat()
            if float(w["worst"]) < -WEEK_LOSS and wk not in weeks:
                lost = float(w["realized"]) <= -WEEK_LOSS
                alert("Option bets: past the weekly limit",
                      (f"This week's options lost ${-float(w['realized']):,.0f}" if lost else
                       f"This week's option bets put ${-float(w['worst']):,.0f} at risk "
                       f"(${w['realized']:+,.0f} realized, ${w['openRisk']:,.0f} still open)")
                      + f" — past the ${WEEK_LOSS:,.0f} weekly limit. The system makes no new option bets until "
                        "Monday.")
                weeks[wk] = now.isoformat(timespec="seconds")
                save()
                sent.append("week:" + wk)
            for kk in [k for k, v in orders.items() if v < (now - timedelta(days=30)).isoformat()]:
                orders.pop(kk, None)
            save()
    except Exception as e:  # noqa: BLE001
        log(f"optcap watch: {e!r}")
    return sent
