"""Stop chaser: handles a stop that fires but can't sell.

Every protective stop is a STP LMT (IBKR sends no market orders outside regular hours): once the trigger
prints it may only sell down to its limit floor (broker.STOP_BUFFER_PCT). In a fast drop or a gap the
price can jump through that floor and the order just RESTS: the stop "fired", nothing is sold, and the stock
keeps falling.

This module never changes a resting stop. IBKR answers a lowered limit on a fired stop with Error 202
("limit too far through the stop") and CANCELS the whole stop, which leaves the shares unprotected. The
steps:

  fired   IBKR's own line for the stock (its last update <= 30 s old), both sides of the book there, spread
          <= 5%, the last trade inside the book, and the WHOLE book under the stop (ask <= stop). Anything
          else decides nothing.
  stuck   the bid is under the stop's floor for GAP_SEC (it can't fill), or the book is under the trigger
          for STUCK_SEC and the stop still rests. Extended hours always STUCK_SEC. Without a break: one
          good reading starts over.
  confirm a fresh IBKR read: this very order (permId) still rests, judged again at the trigger / limit /
          size it has now.
  act     the stop becomes a plain limit SALE (stock_sell, rule 'stop_gap') that cancels exactly that order
          (cancel_stop_perm) through propose -> standing exits -> the shared order check -> placement. The
          broker sells only what the stop still had to sell, and puts the stop back when IBKR refuses the
          sale. A refusal is tried again.
  follow  the sale follows the bid down, is read back at IBKR, and every way it can end unsold alerts the
          owner.
"Selling now" is only said when the sale is at IBKR. Overnight (20:00-04:00) stops don't run;
gapguard.night covers that. State .state/stopchase.json (one row per stop order).
"""
from __future__ import annotations

import json
import os
import time as _time
from datetime import datetime, timezone
from pathlib import Path

from .store import ET

GAP_SEC = 15             # regular hours: the bid under the floor this long
STUCK_SEC = 45
BREAK_SEC = 120          # two readings further apart than this start over (a pass that sells takes up to ~45 s)
MIN_READINGS = 3
TRY_GAP_SEC = 60
MAX_TRIES = 5
MAX_STEPS = 6
MAX_BLIND = 3
MISSES = 2               # fresh reads without the order before it counts as gone
APPROVED_MAX_S = 180
BOOK_RING_S = 180
STEP_RTH = 0.005
STEP_EXT = 0.01
FRESH_SEC = 30
MAX_SPREAD = 0.05        # a wider book decides nothing
STRAY = 0.05             # a last trade further than this outside the book (or a bid this far under it) is a stray
DEAD = ("rejected", "cancelled", "expired", "error")


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def session(now: datetime) -> str | None:
    """'regular' (09:30 to the real close, 13:00 on half days), 'extended' (04:00 to the after-hours end), else
    None (overnight, weekends, holidays). Uses the market calendar, so 13:00-16:00 on a half day is after
    hours."""
    from datetime import time as _t
    from .mcal import ext_end, is_trading_day, regular
    et = now.astimezone(ET)
    if not is_trading_day(et.date()):
        return None
    if regular(now):
        return "regular"
    if _t(4, 0) <= et.time() < ext_end(et.date()):
        return "extended"
    return None


def stream_quotes(state: Path, now_ts: float | None = None) -> dict:
    d = _load(Path(state) / "stream" / "quotes.json", {})
    try:
        if (now_ts or _time.time()) - float(d.get("ts") or 0) > FRESH_SEC:
            return {}
    except (TypeError, ValueError):
        return {}
    return {k: v for k, v in (d.get("quotes") or {}).items() if v.get("src") == "ibkr"}


def candidates(snap: dict) -> list[dict]:
    """Held real stocks with their resting SELL STP LMT stops (pure)."""
    held: dict[tuple, float] = {}
    for p in snap.get("all_positions") or []:
        if str(p.get("sec_type") or "STK") == "STK" and float(p.get("qty") or 0) > 0:
            k = (str(p.get("account") or ""), str(p["symbol"]).upper())
            held[k] = held.get(k, 0.0) + float(p["qty"])
    out = []
    buys = {o.get("order_id") for o in snap.get("open_orders") or [] if o.get("action") == "BUY"}
    for o in snap.get("open_orders") or []:
        if o.get("action") != "SELL" or o.get("type") != "STP LMT" or o.get("sec_type", "STK") != "STK":
            continue
        if o.get("parent") and o["parent"] in buys:
            continue                                    # child of a buy still working: it protects no held share
        sym = str(o.get("symbol") or "").upper()
        acct = str(o.get("account") or "")
        q = held.get((acct, sym)) or next((v for (a, s), v in held.items() if s == sym and not acct), None)
        if not q or not o.get("stop") or not o.get("limit"):
            continue
        out.append(dict(symbol=sym, account=acct, qty=min(float(o.get("qty") or q), q), stop=float(o["stop"]),
                        limit=float(o["limit"]), perm=o.get("perm_id"), ref=o.get("ref"), client=o.get("client_id"),
                        rth_only=o.get("outside_rth") is False))
    return out


def line_age(q: dict, now_ts: float) -> float | None:
    """Seconds since IBKR last updated THIS line (tickAt, New York); None = unknown. (pure)"""
    try:
        t = datetime.strptime(str(q.get("tickAt")), "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
        return now_ts - t.timestamp()
    except (TypeError, ValueError):
        return None


def untrusted(q: dict, now_ts: float) -> str | None:
    """Why this quote decides nothing (one word per kind, so it is logged once); None = it holds together. (pure)"""
    try:
        last, bid, ask = (float(q.get(k) or 0) for k in ("last", "bid", "ask"))
    except (TypeError, ValueError):
        return "unreadable quote"
    age = line_age(q, now_ts)
    if age is None or age > FRESH_SEC or age < -FRESH_SEC:
        return "IBKR's line for it is stale"
    if q.get("lastIsPrevClose"):
        return "no trade yet"
    if last <= 0 or bid <= 0 or ask <= 0:
        return "no two-sided quote"
    if ask < bid:
        return "crossed quote"
    if (ask - bid) / ((ask + bid) / 2) > MAX_SPREAD:
        return "the book is too thin"
    if bid < last * (1 - STRAY) or last < bid * (1 - STRAY):
        return "the last trade and the book don't agree"
    return None


def fired(stop: float, limit: float, q: dict) -> str | None:
    """'gap' = the whole book is under the trigger and the bid under the floor (it can't fill); 'rest' = the book is
    under the trigger and the stop still rests; None = not fired. (pure; only for a quote that holds together)"""
    last, bid, ask = (float(q[k]) for k in ("last", "bid", "ask"))
    if last > stop or ask > stop:
        return None
    return "gap" if bid < limit else "rest"


def selling(state, sym: str) -> bool:
    """Is a stop on this stock being turned into a sale right now? (the fixer leaves it alone meanwhile)"""
    return any(r.get("symbol") == sym and r.get("sale") and not r.get("done") and not r.get("hold")
               for r in _state(Path(state))["rows"].values())


def chase_limit(q: dict, n: int, sess: str) -> float:
    step = STEP_RTH if sess == "regular" else STEP_EXT
    return round(min(float(q["bid"]), float(q["last"])) * (1 - step * n), 2)


def _state(state: Path) -> dict:
    d = _load(Path(state) / "stopchase.json", {})
    d = d if isinstance(d, dict) else {}
    rows = d.get("rows") if isinstance(d.get("rows"), dict) else {}
    return {"day": d.get("day"), "rows": {k: r for k, r in rows.items() if isinstance(r, dict) and r.get("symbol")}}


def _saver(state: Path, st: dict, log):
    def save():
        p = Path(state) / "stopchase.json"
        try:
            tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(st, indent=1, default=str))
            os.replace(tmp, p)
        except OSError as e:
            log(f"stopchase state not saved: {e!r}")     # a full disk never stops an exit
    return save


def send(bridge, it: dict, now: datetime, on_id=None) -> tuple[str, str, str]:
    """One emergency sale, this order alone, through propose -> standing exits -> the one door -> placement.
    on_id(pid) before anything is sent. -> (proposal id, status, why). A sale that could not be SENT (gateway or client
    busy) is withdrawn, so it can never go out later at an old price; 'proposed' means it really waits for the owner's
    tap."""
    p = bridge.propose(it, now=now)
    pid, err = p["id"], ""
    if p["status"] == "proposed":
        if on_id:
            on_id(pid)
        try:
            rows = bridge.autopilot(now, only=pid) or []
            err = next((str(r.get("message") or "") for r in rows
                        if r.get("id") == pid and r.get("status") == "proposed"), "")
        except Exception as e:  # noqa: BLE001 — what really happened is read from the store
            err = f"{type(e).__name__}: {e}"
    cur = bridge.store.get(pid) or p
    no = [str(e.get("detail") or "") for e in bridge.store.events_for(pid, "claude_no")]
    if cur["status"] == "proposed" and err and not no:
        from .locks import acquire, approve_lock, release
        tok = acquire(approve_lock(bridge.cfg.state_path, pid), wait=2)
        if tok is not None:
            try:
                cur = bridge.store.get(pid) or cur
                if cur["status"] == "proposed":
                    bridge.store.set_status(pid, "rejected", f"could not be sent: {err[:200]}", now=now)
                    cur = bridge.store.get(pid)
            finally:
                release(tok)
        else:
            err = "busy: another process is sending it right now"
    return pid, cur["status"], (no[-1] if no else str(cur.get("message") or "") or err)


def _sell(bridge, c: dict, limit: float, rationale: str, q: dict, now: datetime, on_id=None) -> tuple[str, str, str]:
    """The stop becomes a limit sale."""
    return send(bridge, {"type": "stock_sell", "symbol": c["symbol"], "qty": int(c["qty"]), "limit": limit,
                         "account": "live", "purpose": "sleeve", "ibkr_account": c["account"] or None,
                         "cancel_stops_of": c["ref"], "cancel_stop_perm": c["perm"], "rationale": rationale,
                         "meta": {"rule": "stop_gap", "strategy": "protect", "stop": c["stop"], "floor": c["limit"],
                                  "bid": q.get("bid"), "last": q.get("last")}}, now, on_id)


def register(state, sym: str, account: str | None, pid: str, ts: float, log=print):
    """An emergency sale another module sent (extstop): followed here like a stop's own sale."""
    st = _state(Path(state))
    st["rows"][f"{sym}:sale:{pid}"] = dict(symbol=sym, account=account, sale=pid, at=ts, sold_at=ts)
    _saver(Path(state), st, log)()


def _ring(remote, title, body, sym, route=False):
    _alert(remote, title, body, sym, push=True, route=route, kind="guard" if route else "exits")


def held_back(state, pid: str, why: str, log=print):
    """Claude said hold to that sale: it waits for the owner's tap, the stop still rests."""
    st = _state(Path(state))
    for r in st["rows"].values():
        if r.get("sale") == pid:
            r["hold"] = why
    _saver(Path(state), st, log)()


def drop(state, pid: str, log=print):
    """That sale never went out: nothing to follow."""
    st = _state(Path(state))
    st["rows"] = {k: r for k, r in st["rows"].items() if r.get("sale") != pid}
    _saver(Path(state), st, log)()


def follow(bridge, remote, r: dict, q: dict, sess: str | None, now: datetime, ts: float, log) -> str | None:
    """One sale this module sent: lower it while it doesn't fill; every end but 'sold' rings the owner once."""
    sym = r["symbol"]

    def ended(why: str) -> str:
        r["done"] = f"the sale ended: {why}"
        msg = (f"The sale of {sym} that replaced its fired stop ended unsold ({why[:160]}). Check whether {sym} is still "
               f"held and has a stop — sell it in IBKR if you want out.")
        _ring(remote, f"{sym}: the stop's sale did not go through", msg, sym, route=True)
        return msg
    p = bridge.store.get(r["sale"])
    status = (p or {}).get("status")
    if r.get("hold"):                                    # Claude said hold: it waits for the owner's tap, the stop rests
        if not p or status in DEAD:
            r["done"] = f"held: {r['hold']}"
        elif status != "proposed":
            r.pop("hold")                                # the owner tapped it: from now on it is followed
            r["at"] = r["sold_at"] = ts
        return None
    if status == "filled":
        r["done"] = "sold"
        return None
    if not p or status in DEAD:
        return ended(f"{status or 'unknown'} {str((p or {}).get('message') or '')}".strip())
    if status not in ("submitted", "approved") or ts - float(r.get("at") or 0) < TRY_GAP_SEC:
        return None                                      # 'proposed' = waits for the owner's tap, the stop still rests
    if status == "approved" and ts - float(r.get("sold_at") or ts) < APPROVED_MAX_S:
        return None                                      # being sent; later = the sending process died: IBKR decides
    r["at"] = ts
    acct = r.get("account") or None
    try:
        rows = bridge._with_broker(True, lambda b: b.open_orders(), live=True, account=acct)
    except Exception as e:  # noqa: BLE001
        log(f"stopchase {sym}: couldn't read the sale at IBKR ({e!r})")
        return None
    mine = next((o for o in rows if o.get("ref") == r["sale"] and o.get("action") == "SELL"), None)
    if mine is None:
        r["miss"] = int(r.get("miss") or 0) + 1
        if r["miss"] < MISSES:
            return None
        try:
            ex = bridge._with_broker(True, lambda b: b.executions(), live=True, account=acct)
        except Exception as e:  # noqa: BLE001 — unknown is not "unsold"
            log(f"stopchase {sym}: couldn't read executions ({e!r})")
            return None
        n = sum(float(e.get("shares") or 0) for e in ex if e.get("ref") == r["sale"]
                and str(e.get("side") or "").upper().startswith("S"))
        want = float(p["intent"].get("qty") or 0)
        if n >= want - 1e-6:
            r["done"] = "sold"                           # the refresh books the fill
            return None
        try:
            held = bridge._with_broker(True, lambda b: b.account_state(), live=True, account=acct).stock_qty(sym)
        except Exception as e:  # noqa: BLE001
            log(f"stopchase {sym}: couldn't read the position ({e!r})")
            return None
        if n <= 0 and held <= 0:                         # gone (executions only cover today), said only on a second look
            r["gone"] = int(r.get("gone") or 0) + 1
            if r["gone"] < MISSES:
                return None
            r["done"] = "sold or gone"
            _ring(remote, f"{sym}: no longer held", f"{sym}: the sale of its fired stop is no longer listed at IBKR and no "
                  "shares are held — treated as sold.", sym)
            return None
        try:                                             # a half-connected gateway: look once more before settling it
            again = bridge._with_broker(True, lambda b: b.open_orders(), live=True, account=acct)
        except Exception as e:  # noqa: BLE001
            log(f"stopchase {sym}: couldn't read the sale again ({e!r})")
            return None
        if any(o.get("ref") == r["sale"] and o.get("action") == "SELL" for o in again):
            r["miss"] = 0
            return None
        cur = bridge.store.get(r["sale"])
        if cur and cur["status"] in ("submitted", "approved"):     # settled, so it never blocks a later exit
            if n > 0:
                bridge.store.log(r["sale"], "partial_fill", {"qty": n, "ts": now.isoformat()}, now)
            bridge.store.set_status(r["sale"], "cancelled", f"no longer at IBKR, {n:g} of {want:g} sold (stop chaser)",
                                    now=now)
        return ended(f"no longer at IBKR, {n:g} of {want:g} sold, {held:g} still held")
    r["miss"] = 0
    if status == "approved":
        bridge.store.set_status(r["sale"], "submitted", "found working at IBKR (stop chaser)", now=now)
    have = float(mine.get("limit") or 0)
    if mine.get("qty") and float(mine["qty"]) < float(p["intent"].get("qty") or 0):     # the broker sent fewer (capped)
        p["intent"] = dict(p["intent"], qty=int(float(mine["qty"])))
        bridge.store.set_intent(p["id"], p["intent"])
    if have and abs(have - float(p["intent"].get("limit") or 0)) > 0.005:     # IBKR kept another price than we asked
        p["intent"] = dict(p["intent"], limit=have)
        bridge.store.set_intent(p["id"], p["intent"])
    why = untrusted(q, ts) if q else "no quote"
    steps = int(r.get("steps") or 0)
    if (steps >= MAX_STEPS or ts - float(r.get("sold_at") or ts) > 600) and not r.get("rang"):
        r["rang"] = True
        msg = (f"{sym}: the sale that replaced its fired stop still hasn't filled (limit {have:.2f}, bid {q.get('bid')}). "
               f"Sell it in IBKR now if you want out.")
        _ring(remote, f"{sym} still not sold — sell in IBKR", msg, sym, route=True)
        return msg
    if why or not sess or steps >= MAX_STEPS or float(q["bid"]) >= have:
        return None
    new = chase_limit(q, steps + 1, sess)
    if new >= have:
        return None
    r["steps"] = steps + 1
    try:
        ok = bridge._with_broker(False, lambda b: b.modify_working(r["sale"], new), live=True, account=acct)
    except Exception as e:  # noqa: BLE001
        log(f"stopchase {sym}: lowering the sale failed ({e!r})")
        return None
    if not ok:
        return None
    bridge.store.log(p["id"], "modified", f"stop chaser: limit {have} -> {new}")
    bridge.store.set_intent(p["id"], dict(p["intent"], limit=new))      # read back at the next look
    return f"{sym}: asked IBKR to lower the stop's sale to {new:.2f}"


def run(bridge, remote=None, now: datetime | None = None, log=print, quotes=None, orders=None,
        now_ts: float | None = None, sell=None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    if bridge.live_factory is None and orders is None:
        return []
    state = Path(bridge.cfg.state_path)
    sess = session(now)
    st = _state(state)
    ts = now_ts or _time.time()
    open_sales = [r for r in st["rows"].values() if r.get("sale") and not r.get("done")]
    if not sess and not open_sales:
        return []
    day = now.astimezone(ET).date().isoformat()
    if st["day"] != day:                                  # a sale still open when the day changes is followed on
        st = {"day": day, "rows": {k: r for k, r in st["rows"].items() if r in open_sales}}
        open_sales = list(st["rows"].values())
    rows, save, out = st["rows"], _saver(state, st, log), []
    q_all = quotes if quotes is not None else stream_quotes(state, ts)
    for r in open_sales:                                  # also after 20:00: a sale that dies with the session rings then
        try:
            before = json.dumps(r, default=str)
            line = follow(bridge, remote, r, q_all.get(r["symbol"]) or {}, sess, now, ts, log)
            if json.dumps(r, default=str) != before:
                save()
            if line:
                out.append(line)
        except Exception as e:  # noqa: BLE001 — one sale's trouble never stops the next stop
            log(f"stopchase {r.get('symbol')} (sale): {e!r}")
    from .sysctl import module_on as _mod_on
    if not sess or not q_all or not _mod_on(state, "stop_chaser"):   # off on the Controls screen: no NEW sale
        return out
    tried = []                                            # a sale takes up to ~45 s: ONE per pass, so the heartbeat and
    at = lambda c: float((rows.get(f"{c['symbol']}:{c.get('perm') or c.get('ref')}") or {}).get("at") or 0)   # the guard
    was = {p: r["perm"] for r in rows.values() if r.get("perm") for p in r.get("was") or []}   # put back as new orders
    cands = [dict(c, perm=was.get(c["perm"], c["perm"])) for c in candidates(_load(state / "ibkr_live_snapshot.json", {}))]
    for c in sorted(cands, key=at):    # never wait for a whole book:
        try:                                              # every stop is READ each pass, the longest-waiting one is sent
            out += _one(bridge, remote, c, rows, q_all.get(c["symbol"]), sess, now, ts, log, orders,
                        lambda *a: tried.append(1) or (sell or _sell)(*a), save, act=not tried)
        except Exception as e:  # noqa: BLE001 — one stop's trouble never hides the next one
            log(f"stopchase {c['symbol']}: {e!r}")
            r = rows.setdefault(f"{c['symbol']}:{c.get('perm') or c.get('ref')}", dict(symbol=c["symbol"],
                                                                                      account=c["account"]))
            _blind(remote, r, c["symbol"], repr(e)[:160], save)
    return out


def _just_open(now: datetime) -> bool:
    et = now.astimezone(ET)
    return (et.hour, et.minute) < (9, 33)


def _put_back(bridge, c: dict, r: dict, rows: dict, key: str, orders, log):
    """IBKR refused the sale and the broker put the stop back: that is a NEW order (new permId). Its row goes with it —
    tries, what was said and the minute between tries — or every refusal would start from zero."""
    try:
        fresh = orders(c) if orders is not None else bridge._with_broker(
            True, lambda b: b.open_orders(), live=True, account=c["account"] or None)
    except Exception as e:  # noqa: BLE001 — the old key stays; the snapshot brings the new order
        log(f"stopchase {c['symbol']}: couldn't read the stop put back ({e!r})")
        return
    same = [o for o in fresh if str(o.get("symbol", "")).upper() == c["symbol"] and o.get("action") == "SELL"
            and o.get("type") == "STP LMT" and o.get("ref") == c["ref"]
            and abs(float(o.get("stop") or 0) - c["stop"]) < 0.005]
    if any(o.get("perm_id") == c["perm"] for o in same):
        return                                            # it was never touched
    new = [o for o in same if f"{c['symbol']}:{o.get('perm_id')}" not in rows]
    if len(new) != 1:
        return
    r["was"], r["perm"] = [*(r.get("was") or []), c["perm"]], new[0]["perm_id"]
    rows.pop(key, None)
    rows[f"{c['symbol']}:{r['perm']}"] = r


def _blind(remote, r: dict, sym: str, why: str, save):
    """A fired stop that nothing could be done about: the owner hears it once, on the third time in a row."""
    r["blind"] = int(r.get("blind") or 0) + 1
    if r["blind"] >= MAX_BLIND and not r.get("blind_rang"):
        r["blind_rang"] = True
        _ring(remote, f"{sym}: its stop fired and can't be sold", f"{sym} is through its stop and I can't act on it "
              f"({why}). Look at it in IBKR now.", sym)
    save()


def _one(bridge, remote, c, rows, q, sess, now, ts, log, orders, sell, save, act=True) -> list[str]:
    sym = c["symbol"]
    if not q or c.get("rth_only") and sess != "regular" or int(c["qty"]) < 1:
        return []                                         # rests by design outside regular hours (extstop.py watches)
    key = f"{sym}:{c.get('perm') or c.get('ref')}"        # per STOP ORDER: two rungs of one stock are two stops
    r = rows.get(key) or {"symbol": sym, "account": c["account"]}
    if r.get("done") or r.get("sale"):
        return []
    bad = untrusted(q, ts)
    if bad:
        if r.pop("clean", None):                          # an unbroken run only (the state is re-read every pass)
            save()
        last = float(q.get("last") or 0)
        if bad != "no trade yet" and 0 < last < c["limit"]:
            r.setdefault("bad_at", ts)                    # the price is under the floor, but nothing can be trusted
            if ts - r["bad_at"] >= BOOK_RING_S and not r.get("bad_rang"):
                r["bad_rang"] = True
                rows[key] = r
                save()
                msg = (f"{sym} trades near {last:.2f}, under its stop's floor {c['limit']:.2f}, but its quote can't be "
                       f"trusted ({bad}), so nothing is sold automatically. Look at it in IBKR.")
                _ring(remote, f"{sym} may be through its stop", msg, sym, route=True)
                return [msg]
            if key not in rows:
                rows[key] = r
                save()
        return []
    if float(q["last"]) >= c["limit"] and r.pop("bad_at", None) is not None:     # back over the floor: not before
        save()
    how = fired(c["stop"], c["limit"], q)
    if not how:
        if key in rows and not r.get("tries"):
            rows.pop(key)
            save()
        elif r.pop("clean", None):
            save()
        return []
    run_ = r.get("clean")
    if not run_ or run_.get("how") != how and how == "gap" or ts - run_["seen"] > BREAK_SEC:
        run_ = {"how": how, "from": ts, "n": 0}
    run_["seen"], run_["n"] = ts, int(run_.get("n") or 0) + 1
    if how != "gap":
        run_["how"] = how
    r["clean"] = run_
    rows[key] = r
    save()
    need = GAP_SEC if how == "gap" and sess == "regular" else STUCK_SEC
    if not act or run_["n"] < MIN_READINGS or ts - run_["from"] < need or ts - float(r.get("at") or 0) < TRY_GAP_SEC:
        return []
    r["at"] = ts
    save()
    try:                                                  # a fresh read: this very order, as it is now
        fresh = orders(c) if orders is not None else bridge._with_broker(
            True, lambda b: b.open_orders(), live=True, account=c["account"] or None)
    except Exception as e:  # noqa: BLE001
        log(f"stopchase {sym}: couldn't read IBKR orders ({e!r})")
        _blind(remote, r, sym, "IBKR's orders can't be read", save)
        return []
    o = next((o for o in fresh if o.get("perm_id") == c["perm"] and str(o.get("symbol", "")).upper() == sym
              and o.get("action") == "SELL" and o.get("type") == "STP LMT"), None)
    if o is None:
        r["miss"] = int(r.get("miss") or 0) + 1           # one empty answer is not "gone"; the snapshot catches up
        if r["miss"] >= MISSES:
            rows.pop(key, None)
        save()
        return []
    if c.get("rth_only") and o.get("status") == "PreSubmitted" and _just_open(now):
        r["at"] = ts - TRY_GAP_SEC + 15                   # looked at again in 15 s
        save()
        return []                                         # 09:30-09:33: the pre-market book isn't the opening print
    c = dict(c, stop=float(o.get("stop") or c["stop"]), limit=float(o.get("limit") or c["limit"]),
             qty=min(c["qty"], float(o.get("qty") or c["qty"])), ref=o.get("ref") or c["ref"])
    how = fired(c["stop"], c["limit"], q)
    if not how:
        return []                                         # its trigger was changed meanwhile: not fired
    why = (f"the book ({float(q['bid']):.2f} / {float(q['ask']):.2f}, last {float(q['last']):.2f}) is under its stop "
           f"{c['stop']:.2f}" + (f" and its limit floor {c['limit']:.2f} — it fired but can't fill" if how == "gap" else
                                 f" for {ts - run_['from']:.0f}s and it hasn't sold"))
    mine = int(o.get("client_id") or c.get("client") or 0) == int(getattr(bridge.cfg.live, "client_id", 27))
    if not mine or not c.get("ref") or not c.get("perm"):
        r["done"] = "placed by another client — can't change it"
        save()
        _ring(remote, f"Stop stuck on {sym} — sell in IBKR", f"{sym}: {why}. This stop was placed outside the system, so "
              f"it can't be changed. Sell {sym} in IBKR now if you want out.", sym, route=True)
        return [f"{sym}: stuck stop placed by another client — told the owner"]
    lim = chase_limit(q, 1, sess)
    rationale = (f"STOP GAPPED: {sym}: {why}. The stop becomes a sale of {int(c['qty'])} sh, limit {lim:.2f} ({sess} "
                 f"session). The stop is put back if IBKR refuses the sale.")

    def started(pid):
        r.update(sale=pid, at=ts, sold_at=ts)
        save()                                            # known BEFORE anything is sent: a killed process is followed
    pid, status, w = sell(bridge, c, lim, rationale, q, now, started)
    r["blind"] = 0
    r["tries"] = int(r.get("tries") or 0) + 1
    if status in ("submitted", "filled"):
        started(pid)
        title, line = f"Stop gapped: {sym} — selling now", f"{sym}: stop {c['stop']:.2f} gapped — selling at {lim:.2f}"
    elif status in ("proposed", "approved"):
        started(pid)
        if status == "proposed" and w and not w.startswith(("Claude unavailable", "busy:")):
            r["hold"] = w
            title = f"Stop fired on {sym} — Claude says hold"
        else:
            title = f"Stop fired on {sym} — " + ("tap to sell" if status == "proposed" else "check it")
        line = f"{sym}: the sale is {status} — {w or 'not covered by a standing approval'}"
    elif "then I can sell" in w:                          # another sell order holds the shares: only the owner can free them
        r.pop("sale", None)
        r["at"], r["tries"] = ts, r["tries"] - 1          # tried again every minute, however long it takes
        line = f"{sym}: its stop fired but {w[:200]}"
        if not r.get("busy_rang"):
            r["busy_rang"] = True
            _ring(remote, f"{sym}: cancel your other sell order", f"{line}. " + (
                "Check its stop too." if "NO STOP" in w else "The stop still rests."), sym)
        save()
        log(f"stopchase {line}")
        return [line]
    elif "nothing left to sell" in w:                     # the stop itself sold while it was being cancelled
        rows.pop(key, None)
        save()
        return []
    else:
        r.pop("sale", None)                               # it is over: nothing to follow, the stop rests (or was put back)
        r["at"] = ts
        _put_back(bridge, c, r, rows, key, orders, log)
        last_try = r["tries"] >= MAX_TRIES
        if last_try:
            r["done"] = f"sale {status}"
        save()
        line = f"{sym}: the sale was {'refused' if status == 'rejected' else status} ({w[:200]})" + \
               (" — giving up for today" if last_try else " — tried again in a minute")
        log(f"stopchase {line}")
        if r["tries"] == 1 or last_try:
            _ring(remote, f"Stop fired on {sym} — the sale was refused", f"{rationale}\n{line}", sym)
        return [line]
    save()
    log(f"stopchase {line}")
    _ring(remote, title, f"{rationale}\n{line}", sym)
    return [line]


def _alert(remote, title, body, sym, push=True, route=False, kind="exits"):
    if remote is None:
        return
    try:
        remote.alert(title, body, sym, "high", kind, book="real", push=push, route=route)
    except TypeError:
        try:
            remote.alert(title, body, sym, "high", kind, book="real")
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass
