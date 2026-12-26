"""Real money by sleeve (Long, Swing, Income, Bought options and Cash) against the owner's target split.

  LONG    the long-term funds, everything in the Long-term account, and stocks the owner bought themselves
  SWING   stocks an order of the system bought
  INCOME  sold options, counted at the cash they tie up (put strike x 100, spread width x 100), and the assigned shares in
          the Income account
  OPTIONS bought options that aren't hedges
  HEDGE   protective puts, shown on their own line: not a sleeve
  CASH    cash minus what sold puts tie up

The targets are set in the app (money_settings.sleeve_targets) and cached in .state/sleeve_targets.json. A sleeve's room is
its target minus what it holds and what waits. A sleeve more than DRIFT over its target has no room and gets a note; nothing
is sold automatically. Published as the document 'sleeves'.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from .config import LONG_TERM_FUNDS

DEFAULT_TARGETS = {"long": 0.50, "swing": 0.20, "income": 0.15, "options": 0.05, "cash": 0.10}
SLEEVES = ("long", "swing", "income", "options")
TITLES = {"long": "Long", "swing": "Swing", "income": "Income", "options": "Bought options", "cash": "Cash",
          "hedge": "Protection"}
DRIFT = 0.10
OPEN = ("proposed", "approved", "submitted")
INCOME_TYPES = ("csp_open", "cc_open", "put_spread_open", "option_roll")


# ------------------------------------------------------------------ targets
def normalize(t: dict | None) -> dict | None:
    """Fractions (or percents) for long/swing/income/options/cash -> fractions summing to 1; None if unusable."""
    if not isinstance(t, dict):
        return None
    out = {}
    for k in DEFAULT_TARGETS:
        try:
            v = float(t.get(k, 0) or 0)
        except (TypeError, ValueError):
            return None
        out[k] = v / 100 if v > 1 else v
    s = sum(out.values())
    if s <= 0 or any(v < 0 for v in out.values()):
        return None
    return {k: round(v / s, 4) for k, v in out.items()}


def targets(state_dir, remote=None) -> dict:
    """The owner's targets from the database, cached; the defaults when never set."""
    cache = Path(state_dir) / "sleeve_targets.json"
    if remote is not None:
        try:
            t = normalize(remote.sleeve_targets())
            if t:
                cache.write_text(json.dumps(t))
                return t
        except Exception:  # noqa: BLE001
            pass
    if cache.exists():
        try:
            t = normalize(json.loads(cache.read_text()))
            if t:
                return t
        except (OSError, ValueError):
            pass
    return dict(DEFAULT_TARGETS)


# ------------------------------------------------------------------ classification
def classify_intent(it: dict) -> str | None:
    """Sleeve of an OPENING intent (closes/sells -> None)."""
    t = it.get("type")
    m = it.get("meta") or {}
    if t in ("stock_sell", "option_close", "put_spread_close", "server_stop") or str(t).endswith("_close"):
        return None
    if m.get("hedge") or m.get("strategy") == "hedge":
        return "hedge"
    if t in INCOME_TYPES:
        return "income"
    if t in ("option_buy", "debit_spread_open"):
        return "options"
    if t == "stock_buy":
        return "long" if str(it.get("symbol") or "").upper() in LONG_TERM_FUNDS else "swing"
    return None


def intent_usd(it: dict) -> float:
    """Dollars an opening intent ties up (stock cost, option premium, put collateral, spread max loss)."""
    t = it.get("type")
    q = abs(int(it.get("qty") or 0))
    try:
        if t == "stock_buy":
            return float(it["limit"]) * q
        if t in ("option_buy", "debit_spread_open"):
            return float(it["limit"]) * 100 * q
        if t == "csp_open":
            return float(it["strike"]) * 100 * q
        if t == "put_spread_open":
            return (float(it["short_strike"]) - float(it["long_strike"])) * 100 * q
    except (KeyError, TypeError, ValueError):
        return 0.0
    return 0.0


def _okey(p: dict) -> tuple:
    if str(p.get("sec_type") or p.get("secType")) == "OPT":
        return (str(p["symbol"]).upper(), str(p.get("expiry") or ""), float(p.get("strike") or 0), str(p.get("right") or ""))
    return (str(p["symbol"]).upper(),)


def origins(store) -> dict[tuple, dict]:
    """Latest filled real-money opening intent per instrument (so a held position knows why it was bought)."""
    out: dict[tuple, dict] = {}
    if store is None:
        return out
    for p in sorted(store.list(limit=5000), key=lambda p: p["created_at"]):
        it = p["intent"]
        if it.get("account") != "live" or p["status"] != "filled" or classify_intent(it) is None:
            continue
        sym = str(it.get("symbol", "")).upper()
        if it.get("type") in ("option_buy", "csp_open", "cc_open"):
            out[(sym, str(it.get("expiry") or ""), float(it.get("strike") or 0), str(it.get("right") or
                 ("P" if it["type"] == "csp_open" else "C" if it["type"] == "cc_open" else "")))] = it
        elif it.get("type") == "put_spread_open":
            out[(sym, str(it.get("expiry") or ""), float(it.get("short_strike") or 0), "P")] = it
            out[(sym, str(it.get("expiry") or ""), float(it.get("long_strike") or 0), "P")] = it
        elif it.get("type") == "debit_spread_open":
            r_ = str(it.get("right") or "").upper()[:1]
            out[(sym, str(it.get("expiry") or ""), float(it.get("short_strike") or 0), r_)] = it
            out[(sym, str(it.get("expiry") or ""), float(it.get("long_strike") or 0), r_)] = it
        else:
            out[(sym,)] = it
    return out


def classify_position(p: dict, origin: dict | None) -> str:
    if origin is not None:
        s = classify_intent(origin)
        if s:
            return s
    role = p.get("role")
    opt = str(p.get("sec_type") or p.get("secType")) == "OPT"
    if role == "longterm":
        return "long"
    if opt:
        return "income" if float(p.get("qty") or 0) < 0 else "options"
    if role == "income":
        return "income"                 # assigned shares that carry covered calls
    return "long"                       # the owner's own stocks / ETFs


def position_usd(p: dict, positions: list[dict]) -> float:
    """Market value; sold puts count at the cash they tie up (spread width when a long put covers them)."""
    qty = float(p.get("qty") or 0)
    px = float(p.get("market_price") or p.get("price") or 0)
    if str(p.get("sec_type") or p.get("secType")) != "OPT":
        return abs(qty) * px
    if qty > 0:
        return qty * px * 100
    if str(p.get("right")) == "C":
        return 0.0                      # covered call: the shares are already counted
    k = float(p.get("strike") or 0)
    cover = [x for x in positions if str(x.get("sec_type")) == "OPT" and float(x.get("qty") or 0) > 0
             and x.get("symbol") == p.get("symbol") and x.get("expiry") == p.get("expiry")
             and str(x.get("right")) == "P" and float(x.get("strike") or 0) < k and x.get("account") == p.get("account")]
    if cover:
        return (k - max(float(x["strike"]) for x in cover)) * 100 * abs(qty)
    return k * 100 * abs(qty)


# ------------------------------------------------------------------ snapshot
def _load_live(state: Path) -> dict | None:
    f = state / "ibkr_live_snapshot.json"
    try:
        return json.loads(f.read_text()) if f.exists() else None
    except (OSError, ValueError):
        return None


def snapshot(state_dir, store=None, tgt: dict | None = None, live_snap: dict | None = None,
             now: datetime | None = None) -> dict:
    """{total, targets, sleeves:[...], hedge, cash, notes} for every real account together."""
    state = Path(state_dir)
    tgt = tgt or targets(state)
    snap = live_snap if live_snap is not None else (_load_live(state) or {})
    cards = [c for c in (snap.get("accounts") or []) if c.get("netLiq") is not None]
    positions = list(snap.get("all_positions") or [])
    if not cards and snap.get("account"):
        a = snap["account"]
        cards = [dict(role="active", netLiq=a.get("net_liq") or a.get("netLiq") or 0, cash=a.get("cash") or 0)]
        positions = positions or [{**p, "role": "active"} for p in a.get("positions") or []]
    total = sum(float(c.get("netLiq") or 0) for c in cards)
    cash = sum(float(c.get("cash") or 0) for c in cards)
    orig = origins(store)
    rows = {k: dict(key=k, title=TITLES[k], usd=0.0, positions=[], waiting=[], waitingUsd=0.0)
            for k in SLEEVES + ("hedge",)}
    collateral = 0.0
    from .models import pair_verticals
    vshort = {id(d["short"]) for d in pair_verticals(positions)}     # short legs of bought debit spreads
    vlong = {id(d["long"]) for d in pair_verticals(positions)}
    for p in positions:
        if not p.get("qty"):
            continue
        if id(p) in vshort or id(p) in vlong:
            # a debit spread is one bought option: long leg at its value, short leg subtracts its value (no collateral)
            s = "options"
            usd = float(p.get("qty") or 0) * float(p.get("market_price") or p.get("price") or 0) * 100
        else:
            s = classify_position(p, orig.get(_okey(p)))
            usd = position_usd(p, positions)
        opt = str(p.get("sec_type")) == "OPT"
        if opt and float(p.get("qty") or 0) < 0 and id(p) not in vshort:
            collateral += usd
        r = rows[s]
        r["usd"] += usd
        desc = (f"{p['symbol']} {p.get('expiry', '')} {float(p.get('strike') or 0):g}{p.get('right', '')}" if opt
                else str(p["symbol"]))
        r["positions"].append(dict(symbol=str(p["symbol"]), desc=desc, usd=round(usd, 2), qty=p.get("qty"),
                                   account=p.get("role")))
    waiting_total = 0.0
    if store is not None:
        cut = (now or datetime.now().astimezone()) - timedelta(days=7)
        for p in store.list(statuses=OPEN, limit=500):
            it = p["intent"]
            if it.get("account") != "live":
                continue
            try:
                if datetime.fromisoformat(p["created_at"]) < cut:
                    continue
            except (TypeError, ValueError):
                pass
            s = classify_intent(it)
            if s is None:
                continue
            usd = intent_usd(it)
            rows[s]["waitingUsd"] += usd
            rows[s]["waiting"].append(dict(id=p["id"], symbol=str(it.get("symbol")), usd=round(usd, 2),
                                           type=it.get("type"), status=p["status"]))
            waiting_total += usd
    free = cash - collateral
    notes = []
    out = []
    for k in SLEEVES:
        r = rows[k]
        target = tgt.get(k, 0.0)
        pct = r["usd"] / total if total else 0.0
        with_w = (r["usd"] + r["waitingUsd"]) / total if total else 0.0
        room = target * total - r["usd"] - r["waitingUsd"]
        over = pct > target + DRIFT
        r.update(usd=round(r["usd"], 2), waitingUsd=round(r["waitingUsd"], 2), pct=round(pct, 4),
                 withWaitingPct=round(with_w, 4), target=target, gapUsd=round(room, 2),
                 roomUsd=round(max(0.0, room), 2) if not over else 0.0, over=over)
        r["positions"].sort(key=lambda x: -x["usd"])
        if over:
            big = ", ".join(x["symbol"] for x in r["positions"][:3])
            notes.append(f"{TITLES[k]} is {pct:.0%} of your real money vs a {target:.0%} target. Its largest "
                         f"positions: {big}. Nothing is sold automatically.")
        out.append(r)
    h = rows["hedge"]
    hedge = dict(usd=round(h["usd"], 2), pct=round(h["usd"] / total, 4) if total else 0.0, positions=h["positions"],
                 waitingUsd=round(h["waitingUsd"], 2))
    cash_t = tgt.get("cash", 0.0)
    cash_row = dict(key="cash", title="Cash", usd=round(free, 2), pct=round(free / total, 4) if total else 0.0,
                    target=cash_t, afterWaitingUsd=round(free - waiting_total, 2),
                    reserveUsd=round(cash_t * total, 2))
    if total and free - waiting_total < cash_t * total:
        notes.append(f"Cash after the waiting orders (${free - waiting_total:,.0f}) is below the {cash_t:.0%} cash "
                     f"target (${cash_t * total:,.0f}).")
    return dict(asOf=(now or datetime.now().astimezone()).isoformat(timespec="minutes"), total=round(total, 2),
                targets=tgt, sleeves=out, hedge=hedge, cash=cash_row, notes=notes,
                headline=headline(out, total))


def headline(rows: list[dict], total: float) -> str:
    if not total:
        return "No real-account data yet."
    parts = [f"{r['title']} {r['pct']:.0%}/{r['target']:.0%}" for r in rows]
    return " · ".join(parts)


def publish(state_dir, store, remote=None, log=print) -> dict | None:
    try:
        tgt = targets(state_dir, remote)
        doc = snapshot(state_dir, store, tgt)
        try:                                            # what moves together (corrisk.py)
            from . import corrisk
            doc["together"] = corrisk.groups(state_dir, _load_live(Path(state_dir)) or {}, store)
            doc["notes"] = list(doc.get("notes") or []) + list(doc["together"].get("notes") or [])
        except Exception as e:  # noqa: BLE001
            log(f"moves-together skipped: {e!r}")
        (Path(state_dir) / "sleeves.json").write_text(json.dumps(doc, default=str))
        if remote is not None:
            remote.publish("sleeves", doc)
        return doc
    except Exception as e:  # noqa: BLE001
        log(f"sleeves skipped: {e}")
        return None
