"""Crash protocol: in a market crash, sell part of the book before the stops are reached, at any hour.

Stops protect ONE position from its own bad news. A market crash hits everything at once, so it gets its own
rule, with two levels:

  SHOCK     SPY <= SPY_SHOCK or QQQ <= QQQ_SHOCK on the day, or US futures <= FUT_SHOCK overnight: sell only the
            leveraged ETFs (any session) and the bought calls (regular hours: options don't trade outside them).
            Ordinary stocks are left alone.
  CRASH     regular hours: SPY <= SPY_CRASH (the line of the CRASH market status) or QQQ <= QQQ_CRASH
            outside regular hours: the overnight watch says SEVERE (OvernightConfig.futures_severe)
            20:00-03:50: sells go to IBKR's OVERNIGHT venue as limit orders. Stops can't work in that session, so
            this is the night-time emergency exit (CrashConfig.overnight_route)
  decide    Claude decides position by position (crashmind.py). The rule below acts when Claude can't be reached:
              leveraged ETFs, beta >= high_beta, or a name already down NAME_CRASH today -> sell ALL
              everything else -> sell `fraction`, the stop shrinks to the shares that stay
              the long-term funds are kept
            Limit orders CrashConfig.slip under the last price (ext_slip / night_slip outside regular hours).
            meta.rule 'crash' = a risk-reducing exit: the standing 'exits' rule places it without a tap.
  after     Claude may plan a buy-back with the sale. It becomes a price alert, and its order waits for the owner's
            tap. The rule on its own plans none.
  once      a sold name is left alone for SOLD_HOURS; each night and each regular session decides once per level.
            State: .state/crash.json.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import trace
from .config import OvernightConfig
from .regime import CRASH_DROP, SELLOFF_DROP
from .store import ET

SPY_CRASH, QQQ_CRASH = CRASH_DROP, -0.05                 # change today
SPY_SHOCK, QQQ_SHOCK = SELLOFF_DROP, -0.03
FUT_SHOCK = -OvernightConfig.futures_shock
NAME_CRASH = -0.10                                       # a name down this much today is sold whole
CALL_SLIP = 0.10                                         # a call's sell limit sits this far under its last price


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def _chg(quotes: dict, sym: str) -> float | None:
    q = quotes.get(sym) or {}
    try:
        return float(q["last"]) / float(q["prevClose"]) - 1
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None


def level(sess: str, quotes: dict, overnight: dict, night: str | None, now_et=None) -> tuple[str | None, str]:
    """-> ('crash' | 'shock' | None, why)"""
    hit, why = signal(sess, quotes, overnight, night)
    if hit:
        return "crash", why
    spy, qqq = _chg(quotes, "SPY"), _chg(quotes, "QQQ")
    if spy is not None and spy <= SPY_SHOCK:
        return "shock", f"SPY {spy:+.1%}" + (f", QQQ {qqq:+.1%}" if qqq is not None else "")
    if qqq is not None and qqq <= QQQ_SHOCK:
        return "shock", f"QQQ {qqq:+.1%}" + (f", SPY {spy:+.1%}" if spy is not None else "")
    same_night = night is None or overnight.get("night") == night
    fut = overnight.get("futures")
    early = now_et is None or now_et.hour < 10                 # a shock night still counts at the open (options)
    if same_night and fut is not None and float(fut) <= FUT_SHOCK and (sess != "regular" or early):
        return "shock", f"US futures {float(fut):+.1%}"
    return None, ""


def signal(sess: str, quotes: dict, overnight: dict, night: str | None) -> tuple[bool, str]:
    """-> (crash?, why)"""
    spy, qqq = _chg(quotes, "SPY"), _chg(quotes, "QQQ")
    if sess != "regular":                 # thin pre/after-market ETF prints never trigger the full protocol on their
        spy = qqq = None                  # own; outside regular hours only the futures (SEVERE) can
    if spy is not None and spy <= SPY_CRASH:
        return True, f"SPY {spy:+.1%}" + (f", QQQ {qqq:+.1%}" if qqq is not None else "")
    if qqq is not None and qqq <= QQQ_CRASH:
        return True, f"QQQ {qqq:+.1%}" + (f", SPY {spy:+.1%}" if spy is not None else "")
    if sess != "regular" and overnight.get("level") == "severe" and (night is None or overnight.get("night") == night):
        return True, "overnight SEVERE: " + "; ".join((overnight.get("why") or [])[:2])
    return False, ""


INVERSE = {"SQQQ", "QID", "PSQ", "SPXU", "SDS", "SH", "SPXS", "TZA", "RWM", "SOXS", "TECS", "FNGD", "LABD", "SDOW",
           "DOG", "DXD", "UVXY", "VXX", "VIXY", "UVIX", "TMV", "YANG", "DUST"}


def plan(held: list[dict], quotes: dict, sess: str, cfg, state_dir, core: set[str], lvl: str = "crash",
         trigger: str = "") -> list[dict]:
    """Sell intents for the real positions (shock: leveraged ETFs only)."""
    from . import stops
    from .accounts import LEVERAGED
    out = []
    for h in held:
        sym = h["symbol"]
        if sym in core or h["qty"] <= 0 or (lvl == "shock" and sym not in LEVERAGED):
            continue
        if sym in INVERSE:                   # short / volatility funds GAIN in a fall — selling them is backwards
            continue
        q = quotes.get(sym) or {}
        last = q.get("last")
        if not last:
            continue
        day = _chg(quotes, sym) or 0.0
        beta = (stops.profile(sym, state_dir) or {}).get("beta")
        all_out = sym in LEVERAGED or (beta is not None and float(beta) >= cfg.high_beta) or day <= NAME_CRASH
        qty = int(h["qty"]) if all_out else int(h["qty"] * cfg.fraction)
        if qty <= 0:                         # 1 share: "half" rounds to 0, so its own stop protects it
            continue
        keep = int(h["qty"]) - qty
        ext = sess != "regular"
        slip = cfg.slip if not ext else (cfg.night_slip if sess == "overnight" else cfg.ext_slip)
        lim = round(float(last) * (1 - slip), 2)
        why = ("leveraged ETF" if sym in LEVERAGED else f"beta {float(beta):.1f}"
               if beta is not None and float(beta) >= cfg.high_beta
               else f"{day:+.1%} today" if day <= NAME_CRASH else None)
        held_qty = int(h["qty"])
        what = "all" if keep == 0 else f"{qty} of {held_qty}"
        it = dict(type="stock_sell", symbol=sym, qty=qty, limit=lim, account="live", purpose="sleeve",
                  rationale=(f"{'SHOCK' if lvl == 'shock' else 'CRASH'} PROTOCOL"
                             + (f" (trigger: {trigger})" if trigger else "") + f": sell {what} {sym} "
                             f"at {lim:.2f}{' (' + why + ')' if why else ''}. "
                             + ("" if keep == 0 else f"Keeps {keep}; its stop shrinks to them.")).strip(),
                  meta={"rule": "crash", "level": lvl, "strategy": "protect", "day_chg": round(day, 4),
                        "trigger": trigger})
        if keep == 0:
            it["cancel_stops"] = True
        else:
            it["keep_qty"] = keep
        if ext:
            it["outside_rth"] = True
        if sess == "overnight":
            it["overnight"] = True                   # IBKR OVERNIGHT venue (20:00-03:50 ET)
        if h.get("account"):
            it["ibkr_account"] = h["account"]
        out.append(it)
    return out


def call_closes(live_pos: list[dict], quotes: dict, all_pos: list[dict] | None = None) -> list[dict]:
    """Bought calls -> option_close (regular hours only). Bought puts are kept: they gain in a fall.
    all_pos = every option position of the account. Pass it when live_pos holds only the long calls (as crash.run
    does): the pairing needs the short leg to recognise a spread."""
    from .guard import occ
    from .models import vertical_leg_keys
    legs = vertical_leg_keys(all_pos if all_pos is not None else live_pos)   # never sell a spread's long leg alone
    out = []
    for p in live_pos:
        if p.get("sec_type") != "OPT" or float(p.get("qty") or 0) <= 0 or str(p.get("right", "")).upper()[:1] != "C":
            continue
        if (str(p.get("symbol", "")).upper(), str(p.get("expiry")), float(p.get("strike") or 0), "C") in legs:
            continue
        y = occ(p["symbol"], p["expiry"], p["right"], float(p["strike"]))
        last = (quotes.get(y) or {}).get("last") or p.get("market_price")
        if not last:
            continue
        lim = round(max(0.01, float(last) * (1 - CALL_SLIP)), 2)
        it = dict(type="option_close", symbol=p["symbol"], qty=int(p["qty"]), expiry=p["expiry"],
                  strike=float(p["strike"]), right=p["right"], limit=lim, account="live", purpose="sleeve",
                  rationale=f"SHOCK PROTOCOL: sell the {p['symbol']} {p['expiry']} {float(p['strike']):g} call at "
                            f"{lim:.2f} — calls lose fast in a falling market.",
                  meta={"rule": "crash", "level": "shock", "strategy": "protect"})
        if p.get("account"):
            it["ibkr_account"] = p["account"]
        out.append(it)
    return out


_REFUSED = ("rejected", "error")
LONG_KEEP_DTE = 200      # a call with this many days left is kept at the SHOCK level and sold only at CRASH


def days_left(c: dict, today) -> int | None:
    """Days to expiry of an option position row (None when its expiry can't be read)."""
    try:
        return (datetime.strptime(str(c.get("expiry"))[:8], "%Y%m%d").date() - today).days
    except (TypeError, ValueError):
        return None


def shock_calls(calls: list[dict], lvl: str, today) -> list[dict]:
    """The bought calls a level may sell (pure): at SHOCK only those under LONG_KEEP_DTE days; CRASH: all."""
    if lvl != "shock":
        return list(calls)
    return [c for c in calls if (days_left(c, today) if days_left(c, today) is not None else 0) < LONG_KEEP_DTE]


SOLD_HOURS = 20      # a name the protocol sold is left alone this long, whatever the clock or session does


def _iso(now: datetime) -> str:
    return now.astimezone(timezone.utc).isoformat(timespec="seconds")


def _roll(st: dict, day: str, now: datetime) -> dict:
    """The state for this pass. Each sold name carries its own time and stays sold for SOLD_HOURS, so a change of key
    (a new night or a new session) never lets the protocol sell the same name again. Only `decided` / `armed` /
    `retries` follow the key: each night and each regular session decides once per level."""
    cut = _iso(now - timedelta(hours=SOLD_HOURS))
    sold_at = {k: v for k, v in (st.get("soldAt") or {}).items() if str(v) >= cut}
    if st.get("day") == day:
        out = st
    else:
        out = dict(day=day, armed=False)
    out["soldAt"] = sold_at
    out["sold"] = sorted(sold_at)
    return out


def _sold_add(st: dict, key: str, now: datetime):
    st.setdefault("soldAt", {})[key] = _iso(now)
    st["sold"] = sorted(st["soldAt"])


def _unsold(store, st: dict, now: datetime) -> set:
    """Names whose protocol sell died unfilled (expired at 20:00 / 03:50, refused, errored) and has no live or
    filled sell: not sold. A sell that PARTLY filled before it died counts as sold (30 of 50 went: the day pass must
    not sell half of the rest again). Called at the start of a regular-hours pass. -> names whose sell died at the
    broker (expired / cancelled / error), so the caller may decide the level once more."""
    back = set()
    try:
        cut = _iso(now - timedelta(hours=SOLD_HOURS))
        dead, alive, broker_dead = set(), set(), set()
        for p in store.list(statuses=("expired", "cancelled", "rejected", "error", "filled", "submitted",
                                      "approved", "proposed"), limit=800):
            it = p["intent"]
            if it.get("account") != "live" or it.get("type") != "stock_sell" \
                    or (it.get("meta") or {}).get("rule") != "crash" or str(p.get("created_at") or "") < cut:
                continue
            sym = str(it.get("symbol", "")).upper()
            live_ = p["status"] in ("filled", "submitted", "approved", "proposed")
            if not live_:
                try:
                    live_ = bool(store.events_for(p["id"], "partial_fill"))
                except Exception:  # noqa: BLE001
                    live_ = False
            if not live_ and "cancelled by Owner" in str(p.get("message") or ""):
                live_ = True            # the owner cancelled this sell (chat): handled — never re-sold or retried
            (alive if live_ else dead).add(sym)
            if not live_ and p["status"] == "error":
                broker_dead.add(sym)    # IBKR refused the order. NOT 'cancelled': a cancel the owner makes
                                        # in the IBKR app looks the same, and reopening the level would re-sell it
        for sym in dead - alive:
            if (st.get("soldAt") or {}).pop(sym, None) is not None and sym in broker_dead:
                back.add(sym)
        st["sold"] = sorted(st.get("soldAt") or {})
    except Exception:  # noqa: BLE001
        pass
    return back


@trace.traced("crash protocol")
def run(bridge, remote, now: datetime, log=print, quotes_fn=None, held=None) -> dict:
    from .overnight import session, positions, night_key, load as ov_load
    cfg = bridge.cfg.crash
    if not cfg.enabled:
        return dict(crash=False)
    sd = Path(bridge.cfg.state_path)
    from .sysctl import module_on as _mod_on
    if not _mod_on(sd, "crash"):                       # switched off on the Controls screen (the owner's word only)
        return dict(crash=False, off=True)
    sess = session(now)
    if sess == "closed":
        return dict(crash=False)
    if quotes_fn is None:
        from .ai import quotes as quotes_fn
    held = held if held is not None else [p for p in positions(sd) if p["book"] == "live"]
    core = {s.upper() for s in bridge.cfg.live.long_term_funds}
    syms = ["SPY", "QQQ"]
    q = quotes_fn(syms) if sess != "overnight" else {}
    lvl, why = level(sess, q, ov_load(sd), night_key(now), now.astimezone(ET))
    if sess == "overnight" and ov_load(sd).get("level") == "severe":
        lvl, why = "crash", "overnight SEVERE"
    hit = lvl is not None
    # Keyed by the SESSION, not the calendar day: the evening after 16:00 belongs to the next day's key, so
    # midnight doesn't clear "already decided" in the middle of a night.
    day = (now.astimezone(ET) + timedelta(hours=8)).date().isoformat()
    path = sd / "crash.json"
    st = _roll(_load(path, {}), day, now)
    back = _unsold(bridge.store, st, now) if sess == "regular" else set()   # a night sell that never filled is not
                                                                            # "sold": the day pass may redo it
    if not hit:
        return dict(crash=False)
    if sess == "overnight" and not cfg.overnight_route:  # no overnight venue: arm + tell the owner once
        if not st.get("armed"):
            st["armed"] = True
            path.write_text(json.dumps(st, indent=1))
            if remote is not None and held:
                remote.alert("Crash protocol armed", f"{why}. Stocks can't trade until 04:00 ET; at the pre-market "
                             "open the protocol looks again and sells if it still holds. "
                             "Long-term funds are kept.", "MARKET", "high", "orders",
                             book="real", route=False)
        return dict(crash=True, armed=True, why=why)
    busy = {str(p["intent"].get("symbol", "")).upper() for p in bridge.store.list(
        statuses=("proposed", "approved", "submitted"), limit=500)
        if p["intent"].get("account") == "live" and p["intent"].get("type") == "stock_sell"
        and not (p["intent"].get("meta") or {}).get("over_limit")
        and not bridge.store.events_for(p["id"], "claude_no")}   # a sell already on it (not one parked / refused)
    busy |= {k.split(":", 1)[1] for k in (ov_load(sd).get("trimmed") or []) if k.startswith("live:")}
    # Buys made on purpose into today's fall (the owner's, Claude's, a buy-back): SHOCK and CRASH leave them alone,
    # their own stops protect them.
    on_purpose: set[str] = set()
    try:
        _flags = ("asked", "claude_decided", "reentry", "crash_buyback")
        for p_ in bridge.store.list(statuses=("filled", "submitted"), limit=400):
            i_ = p_["intent"]
            if i_.get("account") == "live" and i_.get("type") == "stock_buy" \
                    and str(p_.get("created_at", ""))[:10] >= (now - timedelta(hours=SOLD_HOURS)).date().isoformat() \
                    and any((i_.get("meta") or {}).get(f) for f in _flags):
                on_purpose.add(str(i_.get("symbol", "")).upper())
    except Exception:  # noqa: BLE001
        on_purpose = set()
    if lvl == "shock":                 # SHOCK also skips the owner's own fresh buys (IBKR app, last 20 h):
        try:                           # bought into the drop on purpose, their stop guards them
            from .room import fresh_manual
            on_purpose |= fresh_manual(sd, now)
        except Exception:  # noqa: BLE001
            pass
    todo = [h for h in held if h["symbol"] not in set(st.get("sold") or []) | busy | on_purpose
            and h["symbol"] not in INVERSE]            # short / volatility funds gain in a fall: not Claude's to "cut"
    qs = quotes_fn([h["symbol"] for h in todo]) if todo else {}
    made, lines = [], []
    calls, oq = [], {}
    if sess == "regular":                               # options trade in regular hours only
        try:
            snap = _load(sd / "ibkr_live_snapshot.json", {})
            lp = snap.get("all_positions") or (snap.get("account") or {}).get("positions") or []
            from .guard import fetch_quotes, occ
            calls = [dict(p, _occ=occ(p["symbol"], p["expiry"], p["right"], float(p["strike"]))) for p in lp
                     if p.get("sec_type") == "OPT" and str(p.get("right", "")).upper()[:1] == "C"
                     and float(p.get("qty") or 0) > 0
                     and str(p["symbol"]).upper() not in INVERSE          # a call on a short / vol fund gains in a fall
                     and f"{p['symbol']}:{p['expiry']}:{p['strike']}C" not in set(st.get("sold") or [])]
            raw = fetch_quotes([c["_occ"] for c in calls]) if calls else {}
            # guard.fetch_quotes returns (last, prev) tuples; everything here reads dicts,
            # so convert them first
            oq = {k: (v if isinstance(v, dict) else {"last": v[0], "prevClose": v[1] if len(v) > 1 else None})
                  for k, v in raw.items() if v}
        except Exception as e:  # noqa: BLE001
            log(f"crash protocol calls skipped: {e!r}")
    all_opts = []
    try:
        _s = _load(sd / "ibkr_live_snapshot.json", {})
        all_opts = [p for p in (_s.get("all_positions") or (_s.get("account") or {}).get("positions") or [])
                    if p.get("sec_type") == "OPT"]
        from .models import vertical_leg_keys as _legs
        _lk = _legs(all_opts)
        calls = [c for c in calls                     # Claude's plan must not see a spread's long leg as a lone call
                 if (str(c.get("symbol", "")).upper(), str(c.get("expiry")), float(c.get("strike") or 0), "C") not in _lk]
        try:                                          # a bought call kept with the shares its spread's
            from .assignrisk import kept as _kept     # assigned sold call left short (assignrisk.py) — never sold alone
            _kp = _kept(sd, bridge.store, str(bridge.cfg.live.account))
            calls = [c for c in calls if (str(c.get("account") or ""), str(c.get("symbol", "")).upper(),
                                          str(c.get("expiry"))[:8], float(c.get("strike") or 0), "C") not in _kp]
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass
    calls = shock_calls(calls, lvl, now.astimezone(ET).date())     # long-dated calls wait for the CRASH level
    intents = plan(todo, qs, sess, cfg, sd, core, lvl, why) + call_closes(calls, oq, all_opts or None)

    # Claude DECIDES (crashmind), once per level per session; the rules above are only the fallback.
    decided = st.setdefault("decided", {})
    # the night and the regular session each decide once per level: what was SOLD at night stays sold (same state),
    # but at 09:30 the protocol looks again — calls trade only then, and Claude sees regular-hours numbers
    dkey = f"{lvl}:{'day' if sess == 'regular' else 'night'}"
    if back and dkey in decided and int(st.get("retries", 0)) < 3:
        st["retries"] = int(st.get("retries", 0)) + 1          # a sell of THIS session died at the broker: decide
        decided.pop(dkey, None)                                # the level once more (it was "done" for the day)
        log(f"crash protocol: the sell of {', '.join(sorted(back))} died unfilled — deciding again "
            f"(attempt {st['retries']} of 3)")
    if dkey in decided:
        return dict(crash=True, level=lvl, why=why, made=[], decided=decided[dkey])
    ask = [h for h in todo if h["symbol"] not in core]
    if not ask and not calls:
        return dict(crash=True, level=lvl, why=why, made=[])
    from . import crashmind
    summary, claude_ok = "", False
    try:
        info = crashmind.facts(sd, sess, lvl, why, ask, {**qs, **oq}, bridge.store, calls, oq)
        d = crashmind.decide(bridge.cfg, info, intents)
        claude_ok = True
        summary = str(d.get("summary") or "")
        decided[dkey] = dict(at=now.astimezone(ET).isoformat(timespec="minutes"), confirmed=bool(d.get("confirmed")),
                            summary=summary, usd=d.get("usd"),
                            plan=[{k: x.get(k) for k in ("symbol", "action", "sell_now", "why", "then_sell", "buy_back")}
                                  for x in d.get("positions") or []])
        if not d.get("confirmed"):
            st["why"] = why
            path.write_text(json.dumps(st, indent=1))
            log(f"crash protocol: Claude did not confirm the trigger ({why}) — nothing sold")
            if remote is not None:
                remote.alert(f"{lvl.title()} trigger not confirmed — nothing sold",
                             f"Rules saw: {why}. Claude checked the real numbers: {summary}", "MARKET", "high",
                             "market", book="real", route=False)
            return dict(crash=False, level=lvl, why=why, unconfirmed=True)
        try:
            made, lines = crashmind.execute(bridge, sd, d, ask, {**qs, **oq}, sess, cfg, lvl, why, calls, log=log)
        # Not the same as "Claude unavailable": part of Claude's plan may already be proposed, so the full rule
        # plan must not run on top of it. The rules only finish names Claude did not say "hold" on and that have
        # no sell waiting or working.
        except Exception as e2:  # noqa: BLE001
            log(f"crash protocol: Claude's plan failed part-way ({e2!r}) — rules finish what is left")
            hold = {str(x.get("symbol", "")).upper() for x in d.get("positions") or []
                    if isinstance(x, dict) and str(x.get("action") or "").lower() == "hold"}
            have = {str(p_["intent"].get("symbol", "")).upper() for p_ in bridge.store.list(
                statuses=("proposed", "approved", "submitted"), limit=500)
                if p_["intent"].get("account") == "live" and p_["intent"].get("type") in ("stock_sell", "option_close")}
            for sym_ in have & {str(h["symbol"]).upper() for h in ask}:
                _sold_add(st, sym_, now)          # what the plan DID propose before it failed counts as handled
            intents = [it for it in intents if str(it["symbol"]).upper() not in hold | have]
            for it in intents:
                it["rationale"] = "Claude's plan failed part-way — rules finished it. " + it["rationale"]
            made, lines = [], []
        else:
            crashmind.mark_reviewed(sd, made, f"Claude decided this in the {lvl} protocol: {summary}", remote)
            for p in made:
                it = p["intent"]
                if p.get("status") in _REFUSED:
                    continue                                   # the checks refused it: nothing is on its way out
                _sold_add(st, it["symbol"] if it["type"] == "stock_sell"
                          else f"{it['symbol']}:{it['expiry']}:{it['strike']}C", now)
            intents = []
    except Exception as e:  # noqa: BLE001 — Claude unreachable / budget / bad answer: the rules act
        log(f"crash protocol: Claude unavailable ({e!r}) — rules act")
        decided[dkey] = dict(at=now.astimezone(ET).isoformat(timespec="minutes"), error=str(e)[:200])
        for it in intents:
            it["rationale"] = "Claude unavailable — rules acted. " + it["rationale"]
    placed = 0
    for it in intents:
        try:
            p = bridge.propose(it, now=now)
            made.append(p)
            key = it["symbol"] if it["type"] == "stock_sell" else f"{it['symbol']}:{it['expiry']}:{it['strike']}C"
            if p.get("status") not in _REFUSED:
                _sold_add(st, key, now)
                placed += 1
            what = it["symbol"] if it["type"] == "stock_sell" else f"{it['symbol']} {float(it['strike']):g} call"
            lines.append(f"SELL {it['qty']} {what} @ {it['limit']:.2f} -> {p['status']}")
            log(f"crash protocol: {lines[-1]}")
        except Exception as e:  # noqa: BLE001
            log(f"crash protocol {it['symbol']} not prepared: {e!r}")
    if intents and not placed and int(st.get("retries", 0)) < 3:
        st["retries"] = int(st.get("retries", 0)) + 1          # every proposal failed or was refused: stays undecided
        decided.pop(dkey, None)
        log(f"crash protocol: nothing could be prepared — will try again (attempt {st['retries']} of 3)")
    st["why"] = why
    path.write_text(json.dumps(st, indent=1))
    if claude_ok and remote is not None and (made or lines):
        try:
            from .remote import push
            if made:
                push(bridge, remote, now)
            sells = sum(1 for ln in lines if ln.startswith("SELL"))
            remote.alert(f"Claude · {lvl} protocol: " + (f"selling {sells}, holding the rest" if sells else "holding"),
                         f"{why}. {summary}\n" + "\n".join(lines)
                         + f"\nFurther trims and buy-backs are set as price alerts ({crashmind.BUYBACK_DAYS} days).",
                         "MARKET", "high", "orders", book="real", route=False)
        except Exception as e:  # noqa: BLE001
            log(f"crash protocol push: {e!r}")
    elif made:
        if remote is not None:
            try:
                from .remote import push
                push(bridge, remote, now)
                head = ("Claude unavailable — rules acted: " +
                        ("leveraged ETFs / calls out" if lvl == "shock" else f"selling {len(made)} position(s)"))
                tail = (f"\nOrdinary stocks kept: their stops protect them. The full protocol starts at SPY {SPY_CRASH:.0%}."
                        if lvl == "shock" else "\nLong-term funds kept.")
                remote.alert(head, f"{why}.\n" + "\n".join(lines) + tail, "MARKET", "high", "orders", book="real",
                             route=False)
            except Exception as e:  # noqa: BLE001
                log(f"crash protocol push: {e!r}")
    return dict(crash=True, level=lvl, why=why, made=[p["id"] for p in made])
