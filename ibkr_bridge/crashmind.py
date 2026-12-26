"""Claude decides the crash / shock protocol, position by position.

The rules only DETECT (crash.level) and gather verified facts, so a bad price feed alone can't sell positions.
Claude DECIDES:

  confirmed      Claude first checks the trigger against the verified numbers (SPY/QQQ vs yesterday's close in
                 regular hours, US futures overnight, VIX). Not confirmed -> nothing is sold.
  per position   hold (its stop protects it) | trim (sell part now) | sell (all now)
  sell more      further conditional trims lower down (`then_sell`) -> price alerts with a sell plan
  buy back       a plan in parts (`buy_back`: bids below, or a buy above a level) -> price alerts with a buy plan;
                 restores at most what was sold, with a stop, valid BUYBACK_DAYS

Execution: sells now = stock_sell / option_close meta.rule 'crash', meta.claude_decided (the standing 'exits'
rule places them; autojudge doesn't re-judge a Claude decision). Alert plans fire through agent.check_alerts
every 2 min (watcher) -> ai.place_orders: later trims shrink the resting stop to what stays; buy-backs keep
Claude's qty (meta.crash_buyback, reentry, review 'ok') and WAIT FOR THE OWNER'S TAP (standing.is_buyback).
Claude unreachable -> the rules in crash.py act and the push says so.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from .config import CrashConfig, OvernightConfig
from .crash import FUT_SHOCK, QQQ_CRASH, QQQ_SHOCK, SPY_CRASH, SPY_SHOCK
from .principles import RUIN_RULE
from .stops import MAX_PCT
from .store import ET

MAX_UNDER_LAST = 0.05      # a sell limit further under the last price than this is replaced by the usual one
BUYBACK_STOP = 0.10        # a buy-back's stop under its limit when Claude names none (at most stops.MAX_PCT)

SYSTEM = f"""The crash protocol fired. You decide, position by position, what happens to the owner's REAL money right now.
You get VERIFIED numbers (SPY/QQQ vs yesterday's close, US futures overnight, VIX), every position (qty, cost, last,
today's move, beta, leveraged?, the stop already resting at IBKR, how it was bought), the session, and what the
protocol's own rule would do.

Step 1 — check the trigger. Crash = SPY {SPY_CRASH:.0%} / QQQ {QQQ_CRASH:.0%} in regular hours, or US futures
-{OvernightConfig.futures_severe:.1%} overnight. Shock = SPY {SPY_SHOCK:.0%} /
QQQ {QQQ_SHOCK:.0%}, or futures {FUT_SHOCK:.1%}.
If the verified numbers do NOT reach the stated level, the data is wrong: confirmed=false and no sells.

Step 2 — per position: hold (its stop protects it), trim (sell part now), or sell (all now). You may add further trims
lower down (then_sell: sell qty if it trades below a level) and a buy-back plan in parts (buy_back): bids that rest at
a level below, or a buy once the price is back above a level.
A 1-share position is hold or sell. Never sell
more than held. Hedges and sold options are not yours to touch here. Give every sale a buy-back plan, unless something is
wrong with the company itself.
""" + """
Answer ONLY JSON:
{"confirmed": true, "summary": "2 short sentences for the owner's phone: what you see, what you did",
 "positions": [{"symbol": "X", "action": "hold|trim|sell", "sell_now": 0, "limit": 0.0, "why": "one sentence",
   "then_sell": [{"below": 0.0, "qty": 0, "limit": 0.0}],
   "buy_back": [{"qty": 0, "when": "below|above", "level": 0.0, "limit": 0.0}], "buy_back_stop": 0.0}]}
""" + f"""Sell limits: about {CrashConfig.slip:.0%} under the last ({CrashConfig.ext_slip:.0%} outside regular hours, \
{CrashConfig.night_slip:.0%} overnight). buy_back: total qty <= what you
sell now + later; 'below' = a bid resting at the level (limit = level); 'above' = buy once the price is back above it
(limit a little above). buy_back_stop = under the lowest bid, at most {MAX_PCT:.0%} under it. Options: symbol is the
contract label given; only hold or sell."""
SYSTEM += "\n\n" + RUIN_RULE

BUYBACK_DAYS = 7


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def facts(sd: Path, sess: str, level: str, why: str, held: list[dict], quotes: dict, store=None,
          calls: list[dict] | None = None, oq: dict | None = None) -> dict:
    """What Claude sees: verified market numbers + every position with its protection."""
    from . import stops
    from .accounts import LEVERAGED
    from .ai import quotes as _q
    snap = _load(sd / "ibkr_live_snapshot.json", {})
    rows = {str(p.get("symbol", "")).upper(): p for p in snap.get("all_positions") or []
            if p.get("sec_type", "STK") == "STK"}
    try:
        from . import protection
        prot = protection.of(sd, store)
    except Exception:  # noqa: BLE001
        prot = {}
    try:
        idx = _q(["SPY", "QQQ", "^VIX"])
    except Exception:  # noqa: BLE001
        idx = {}

    def chg(q):
        try:
            return round(float(q["last"]) / float(q["prevClose"]) - 1, 4)
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            return None

    ov = _load(sd / "overnight.json", {})
    market = dict(session=sess, level=level, trigger=why,
                  indexes={s: dict(last=(idx.get(s) or {}).get("last"), prevClose=(idx.get(s) or {}).get("prevClose"),
                                   chg=chg(idx.get(s) or {}), at=(idx.get(s) or {}).get("at")) for s in idx},
                  usFutures=ov.get("futures"), overnightLevel=ov.get("level"), overnightWhy=ov.get("why"))
    pos = []
    for h in held:
        s = h["symbol"].upper()
        q = quotes.get(s) or {}
        r = rows.get(s) or {}
        pr = (stops.profile(s, sd) or {}) if sd else {}
        pt = prot.get((True, s))
        pos.append(dict(symbol=s, type="stock", qty=int(h["qty"]), cost=r.get("avg_cost"), last=q.get("last"),
                        todayChg=chg(q), beta=pr.get("beta"), leveraged=s in LEVERAGED, account=h.get("account"),
                        restingStop=pt.get("why") if pt else "none"))
        try:                               # why it is owned, what ends it (mind.py)
            from .mind import short as _thesis
            th = _thesis(sd, s)
            if th:
                pos[-1]["thesis"] = th
        except Exception:  # noqa: BLE001
            pass
    for c in calls or []:
        y = c["_occ"]
        pos.append(dict(symbol=y, type="bought call", qty=int(c["qty"]), last=(oq or {}).get(y, {}).get("last"),
                        cost=c.get("avg_cost"), underlying=c["symbol"]))
    return dict(market=market, positions=pos)


def decide(cfg, info: dict, rules_plan: list[dict], post=None) -> dict:
    from . import ai
    user = ("VERIFIED FACTS:\n" + json.dumps(info, default=str) + "\n\nWHAT THE RULE WOULD DO:\n"
            + json.dumps([dict(symbol=i["symbol"], qty=i["qty"], limit=i.get("limit")) for i in rules_plan])
            + f"\n\nNow (New York): {datetime.now(ET):%Y-%m-%d %H:%M}. Decide.")
    r = ai.call(cfg, "crash", cfg.ai.review_model, SYSTEM, user, searches=0, max_tokens=3500, post=post)
    d = ai.parse_json(r["text"], want=dict)
    if not isinstance(d, dict) or "positions" not in d:
        raise RuntimeError("Claude's crash answer didn't parse")
    d["usd"] = r.get("usd")
    try:                                              # one place for every Claude decision (decisions.py)
        from .decisions import record
        st = cfg.state_path
        record(st, "crash", None, "note", ("confirmed: " if d.get("confirmed") else "not confirmed: ")
               + str(d.get("summary") or "")[:400], usd=d.get("usd"))
        for pos in d.get("positions") or []:
            a = str(pos.get("action") or "").lower()
            record(st, "crash", pos.get("symbol"), {"sell": "sell", "trim": "trim", "hold": "hold"}.get(a, "note"),
                   str(pos.get("why") or pos.get("note") or "")[:300])
    except Exception:  # noqa: BLE001
        pass
    return d


def _alert(sd: Path, sym: str, below=None, above=None, then=None, note="", days=BUYBACK_DAYS):
    from . import alertbook
    now = datetime.now(ET)
    row = dict(id=uuid.uuid4().hex[:6], symbol=sym, below=below, above=above, note=note, by="crash",
                   at=now.isoformat(timespec="minutes"), status="active", then=then,
                   expires=(now + timedelta(days=days)).isoformat(timespec="minutes"),
                   question=f"crash protocol plan for {sym}")
    try:
        alertbook.add(sd, row)
        return True
    except Exception as e:  # noqa: BLE001 — the sells of the plan must go on; the owner is told which step isn't armed
        print(f"crash plan: alert for {sym} not saved: {e}")
        return False


def execute(bridge, sd: Path, d: dict, held: list[dict], quotes: dict, sess: str, cfg, level: str, why: str,
            calls: list[dict] | None = None, log=print) -> tuple[list[dict], list[str]]:
    """Claude's plan -> sells now (proposals) + scale-out / buy-back alerts. -> (made proposals, lines)."""
    from .accounts import LEVERAGED
    by = {h["symbol"].upper(): h for h in held}
    cmap = {c["_occ"]: c for c in calls or []}
    made, lines = [], []
    slip = cfg.slip if sess == "regular" else (cfg.night_slip if sess == "overnight" else cfg.ext_slip)
    for x in d.get("positions") or []:
        sym = str(x.get("symbol", "")).upper()
        act = str(x.get("action", "hold")).lower()
        try:
            n = int(float(x.get("sell_now") or 0))
        except (TypeError, ValueError):
            n = 0
        if sym in cmap:                                          # a bought call
            c = cmap[sym]
            if act == "sell" and sess == "regular":
                from .crash import call_closes
                for it in call_closes([c], {sym: {"last": (quotes.get(sym) or {}).get("last") or c.get("market_price")}}):
                    it["meta"].update(claude_decided=True, trigger=why, level=level)
                    it["rationale"] = f"CLAUDE · {level.upper()} PROTOCOL: " + str(x.get("why") or "")[:200]
                    made.append(bridge.propose(it))
                    lines.append(f"SELL {it['qty']} {c['symbol']} {float(c['strike']):g} call — {x.get('why', '')}")
            else:
                lines.append(f"HOLD {sym} — {x.get('why', '')}")
            continue
        h = by.get(sym)
        if not h:
            continue
        qty = int(h["qty"])
        last = (quotes.get(sym) or {}).get("last")
        n = max(0, min(n, qty)) if act in ("trim", "sell") else 0
        if act == "sell":
            n = qty
        buys = [b for b in x.get("buy_back") or [] if isinstance(b, dict)]
        if n and last:
            try:
                lim = round(float(x.get("limit") or 0), 2)
            except (TypeError, ValueError):
                lim = 0
            if not float(last) * (1 - MAX_UNDER_LAST) <= lim <= float(last):
                lim = round(float(last) * (1 - slip), 2)
            keep = qty - n
            it = dict(type="stock_sell", symbol=sym, qty=n, limit=lim, account="live", purpose="sleeve",
                      rationale=(f"CLAUDE · {level.upper()} PROTOCOL (trigger: {why}): sell "
                                 f"{'all' if keep == 0 else f'{n} of {qty}'} {sym} at {lim:.2f} — "
                                 + str(x.get("why") or "")[:220]),
                      meta={"rule": "crash", "level": level, "strategy": "protect", "trigger": why,
                            "claude_decided": True, "buyback_plan": bool(buys)})
            if keep == 0:
                it["cancel_stops"] = True
            else:
                it["keep_qty"] = keep
            if sess != "regular":
                it["outside_rth"] = True
            if sess == "overnight":
                it["overnight"] = True
            if h.get("account"):
                it["ibkr_account"] = h["account"]
            p = bridge.propose(it)
            made.append(p)
            lines.append(f"SELL {n} of {qty} {sym} @ {lim:.2f} — {x.get('why', '')}")
        elif act == "hold":
            lines.append(f"HOLD {sym} — {x.get('why', '')}")
        sold_later = 0
        for t in x.get("then_sell") or []:
            try:
                below, tq = float(t["below"]), int(float(t["qty"]))
                tl = round(float(t.get("limit") or below * (1 - cfg.slip)), 2)
            except (KeyError, TypeError, ValueError):
                continue
            tq = min(tq, qty - n - sold_later)
            if tq <= 0:
                continue
            sold_later += tq
            ok = _alert(sd, sym, below=below, note=f"crash plan: trim {tq} more under {below:g}",
                        then=dict(action="sell", qty=tq, limit=tl, scale=True, level=level, trigger=why,
                                  why=f"Claude's crash plan: next trim of {sym} under {below:g}"))
            lines.append(f"  then SELL {tq} more if under {below:g}" + ("" if ok else " — NOT ARMED, watch it yourself"))
        room = n + sold_later
        stop = x.get("buy_back_stop")
        for b in buys:
            try:
                bq, lvl_ = int(float(b["qty"])), float(b["level"])
                bl = round(float(b.get("limit") or lvl_), 2)
            except (KeyError, TypeError, ValueError):
                continue
            bq = min(bq, room)
            if bq <= 0:
                continue
            room -= bq
            st_ = float(stop) if stop else round(bl * (1 - BUYBACK_STOP), 2)
            st_ = max(st_, round(bl * (1 - MAX_PCT), 2))
            above = str(b.get("when")) == "above"
            ok = _alert(sd, sym, above=lvl_ if above else None, below=None if above else lvl_,
                        note=f"crash plan: buy back {bq} {'above' if above else 'at'} {lvl_:g}",
                        then=dict(action="buy", limits=[bl], keep_qty=bq, stop=st_, tif="GTC" if not above else "DAY",
                                  crash_buyback=True, leveraged=sym in LEVERAGED,
                                  why=f"Claude's crash plan: buy back {bq} {sym}"))
            lines.append(f"  buy back {bq} {'above' if above else 'at'} {lvl_:g} (stop {st_:g}) — "
                         + ("order for your tap" if ok else "NOT ARMED, watch it yourself"))
        try:                               # Claude's crash plan becomes the position's plan
            from . import mind
            if mind.get(sd, sym) is not None:
                trims, adds = [], []
                for t in x.get("then_sell") or []:
                    trims.append({"at": t.get("below"), "qty": t.get("qty"), "when": "below", "note": "crash plan"})
                for b in buys:
                    adds.append({"at": b.get("level"), "qty": b.get("qty"), "when": str(b.get("when") or "below"),
                                 "note": "crash plan buy-back (the owner's tap)"})
                plan = {}
                if trims:
                    plan["trims"] = trims
                if adds:
                    plan["adds"] = adds
                mind.upsert(sd, sym, "claude (crash plan)", action=f"{level} plan: {act}",
                            note=str(x.get("why") or "")[:200], **({"plan": plan} if plan else {}))
        except Exception:  # noqa: BLE001
            pass
    return made, lines


def mark_reviewed(sd: Path, made: list[dict], note: str, remote=None):
    """Sells Claude decided here count as reviewed (the app shows Claude's note on the order)."""
    rv = _load(sd / "ai" / "reviews.json", {})
    at = datetime.now(ET).isoformat(timespec="minutes")
    for p in made:
        rv[p["id"]] = dict(at=at, verdict="ok", symbol=str(p["intent"].get("symbol", "")).upper(), usd=0, reused=True,
                           fixed=True, strategy="protect", note=note[:300])
        if remote is not None:
            try:
                remote.review_save(p["id"], "ok", note[:1500])
            except Exception:  # noqa: BLE001
                pass
    (sd / "ai").mkdir(parents=True, exist_ok=True)
    (sd / "ai" / "reviews.json").write_text(json.dumps(rv))
