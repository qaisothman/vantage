"""Stops judged on regular-hours prices, with a wider emergency line outside them. After-hours trading is thin: a
single print can trigger a stop while the price is still above it.

A protective stock stop the system places rests at IBKR for REGULAR HOURS only. Outside regular hours:
  pre-market + after hours (04:00-09:30, 16:00-20:00; 13:00-17:00 on half days): cycle() watches every real
  holding whose resting stops are all regular-hours-only. Its EMERGENCY line = the stop - max(EMERGENCY_MIN, one
  daily range). Only a real IBKR trade (stream last) under that line, seen on two readings at least
  EMERGENCY_CONFIRM_S apart, sells it (stock_sell, limit just under the bid, extended hours, cancels its stops;
  rule 'ext_emergency' = an emergency: the standing exits rule + Claude's single decision step, acting on rules
  if Claude is unreachable). Once per holding per session.
  overnight (20:00-04:00): gapguard.night uses the same emergency line for these stops (emergency_level).
If the protect process is down, the regular-hours stop still fires at IBKR at the next open.
"""
from __future__ import annotations

import json
import time as _time
from datetime import datetime, timezone
from pathlib import Path

from .store import ET

EMERGENCY_MIN = 0.05     # the emergency line is at least this far under the stop
EMERGENCY_CONFIRM_S = 60
STOP_TYPES = ("STP", "STP LMT", "TRAIL", "TRAIL LIMIT")


def _load(p, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def emergency_level(trigger: float, atr_pct: float | None) -> float:
    """The wider line outside regular hours. (pure)"""
    return round(float(trigger) * (1 - max(EMERGENCY_MIN, float(atr_pct or 0))), 2)


def atr_of(state, sym: str) -> float | None:
    """Daily range of a holding as a fraction: the stop check's own figure, else from completed closes."""
    rows = (_load(Path(state) / "stopaudit" / "last.json", {}).get("rows") or [])
    for r in rows:
        if str(r.get("symbol") or "").upper() == sym and r.get("atrPct"):
            return float(r["atrPct"])
    try:
        from .dailybars import closes, ny_day, range_pct
        cl = closes(state, [sym], ny_day())
        return range_pct([v for _, v in sorted((cl.get(sym) or {}).items())])
    except Exception:  # noqa: BLE001
        return None


def rth_only_stops(snap: dict) -> dict[tuple, dict]:
    """{(account, SYM): {trigger, qty}} for holdings whose resting SELL stops are ALL regular-hours-only. A stop with no
    outside_rth field counts as extended-hours (IBKR covers it). (pure)"""
    held = {}
    for p in snap.get("all_positions") or []:
        if str(p.get("sec_type") or "STK") == "STK" and float(p.get("qty") or 0) > 0:
            k = (str(p.get("account") or ""), str(p["symbol"]).upper())
            held[k] = held.get(k, 0.0) + float(p["qty"])
    buys = {o.get("order_id") for o in snap.get("open_orders") or [] if o.get("action") == "BUY"}
    per: dict[tuple, list[dict]] = {}
    for o in snap.get("open_orders") or []:
        if o.get("action") != "SELL" or o.get("type") not in STOP_TYPES or o.get("sec_type", "STK") != "STK":
            continue
        if o.get("parent") and o["parent"] in buys:
            continue                                    # child of a buy still working: protects nothing yet
        per.setdefault((str(o.get("account") or ""), str(o.get("symbol") or "").upper()), []).append(o)
    out = {}
    for k, os_ in per.items():
        if k not in held or not os_:
            continue
        ext_cover = sum(float(o.get("qty") or 0) for o in os_ if o.get("outside_rth") is not False)
        if ext_cover >= held[k] - 1e-6:
            continue                                    # extended-hours stops cover every share: IBKR acts itself
        rth = [o for o in os_ if o.get("outside_rth") is False]
        trig = max(float(o.get("stop") or 0) for o in (rth or os_))
        if trig > 0:
            out[k] = dict(trigger=trig, qty=held[k])
    return out


MAX_SPREAD = 0.10        # a wider book is too thin to trust
MAX_BOOK_GAP = 0.10      # the bid and the last trade may be this far apart
LIMIT_UNDER_BID = 0.01
LIMIT_UNDER_LAST = 0.05  # the limit is never further under the last trade
MAX_TRIES = 4            # sales sent for one holding per session
MAX_GAP_S = 120          # two readings further apart than this start over


def sane(q: dict, line: float, stop: float | None = None) -> bool:
    """A real, tradeable print under the line: last under it AND a book that agrees — both sides there, the WHOLE book
    under the stop, a spread of at most MAX_SPREAD, bid and last trade within MAX_BOOK_GAP. (pure)"""
    last, bid, ask = float(q.get("last") or 0), float(q.get("bid") or 0), float(q.get("ask") or 0)
    if not last or last >= line:
        return False
    if bid <= 0 or ask <= 0 or ask < bid or (ask - bid) / ((ask + bid) / 2) > MAX_SPREAD:
        return False
    if stop is not None and ask > stop:
        return False                                    # someone still asks above the stop
    return min(bid, last) >= (1 - MAX_BOOK_GAP) * max(bid, last)


def working_sells(store, sym: str, account: str | None, last: float | None = None) -> float:
    """Shares of live stock sales already approved / working NEAR the market (an emergency sale only sells the rest;
    a sell resting well above the price won't fill in a fall and doesn't count)."""
    n = 0.0
    try:
        for p in store.list(statuses=("approved", "submitted"), limit=400):
            it = p["intent"]
            if it.get("account") == "live" and it.get("type") == "stock_sell" and \
                    str(it.get("symbol") or "").upper() == sym and \
                    (not account or not it.get("ibkr_account") or it["ibkr_account"] == account):
                if last and float(it.get("limit") or 0) > last * 1.02:
                    continue
                n += float(it.get("qty") or 0)
    except Exception:  # noqa: BLE001
        pass
    return n


def session(now: datetime) -> str | None:
    """'pre' / 'after' on a trading day, else None (regular hours and overnight are handled elsewhere)."""
    from datetime import time
    from .mcal import close_time, ext_end, is_trading_day
    et = now.astimezone(ET)
    if not is_trading_day(et.date()):
        return None
    c = close_time(et.date())
    if time(4, 0) <= et.time() < time(9, 30):
        return "pre"
    if c and c <= et.time() < ext_end(et.date()):
        return "after"
    return None


def _watch(bridge, remote, state, st, save, acct, sym, r, quotes, sess, ts, now, log, out) -> tuple[bool, bool]:
    """One holding. -> (state changed, a sale was sent or tried)"""
    changed = False
    q = quotes.get(sym) or {}
    last = float(q.get("last") or 0)
    k = f"{acct}|{sym}"
    if not last or k in st["sold"]:
        return changed, False
    line = emergency_level(r["trigger"], atr_of(state, sym))
    if last >= line:
        if st["seen"].pop(k, None) is not None:
            changed = True
        return changed, False
    from .stopchase import FRESH_SEC, line_age
    age = line_age(q, ts)
    if age is None or abs(age) > FRESH_SEC or q.get("lastIsPrevClose"):
        return st["seen"].pop(k, None) is not None, False     # IBKR's line is stale: an old print is no reading
    if not sane(q, line, r["trigger"]):         # an unbroken run only: a book that doesn't agree starts over
        if st["seen"].pop(k, None) is not None:
            changed = True
        return changed, False
    if float((st.get("cool") or {}).get(k) or 0) > ts:
        return changed, False                                # refused a moment ago: wait before asking again
    first = st["seen"].get(k)
    if first is None or ts - float(first.get("ts") or 0) > MAX_GAP_S:
        st["seen"][k] = {"ts": ts, "last": last}
        changed = True
        return changed, False
    if ts - float(first["ts"]) < EMERGENCY_CONFIRM_S or abs(last - float(first["last"])) < 1e-9:
        return changed, False                                # the same print again is not a second reading
    qty = int(r["qty"] - working_sells(bridge.store, sym, acct or None, last))
    if qty <= 0:
        return changed, False
    bid = float(q.get("bid") or 0) or last
    it = dict(type="stock_sell", symbol=sym, qty=qty,
              limit=round(max(min(bid, last) * (1 - LIMIT_UNDER_BID), last * (1 - LIMIT_UNDER_LAST)), 2),
              # The account must be set here: without it the sale goes to PAPER.
              # Sells everything not already being sold; no stop may outlive the position.
              account="live", purpose="sleeve", ibkr_account=acct or None, cancel_stops=True,
              rationale=(f"EMERGENCY (outside regular hours): {sym} traded {last:.2f}, under its emergency line "
                         f"{line:.2f} (the stop {r['trigger']:.2f} minus one daily range, at least {EMERGENCY_MIN:.0%}) "
                         f"on two readings {EMERGENCY_CONFIRM_S}s+ apart. The stop can't act before the open."),
              meta={"rule": "ext_emergency", "strategy": "protect", "stop": r["trigger"], "line": line})
    changed = True
    from . import stopchase

    def started(pid):                           # before it is sent: a killed process never sends it twice, and
        st["sold"].append(k)                    # the sale is followed (lowered, read back, every end rings)
        st["seen"].pop(k, None)
        save()
        stopchase.register(state, sym, acct or None, pid, ts, log)
    pid, status, w = stopchase.send(bridge, it, now, started)
    tries = st.setdefault("tries", {})
    tries[k] = int(tries.get(k) or 0) + 1
    how = {"submitted": "sent to IBKR", "filled": "sold", "approved": "being sent to IBKR",
           "proposed": f"waits for your tap in Orders ({w[:120] or 'not covered by a standing approval'})"}.get(status)
    if how is None:                             # it did not go out: watched again after a short wait
        how = f"NOT sent ({status}: {w[:160]}) — sell it in IBKR"
        if k in st["sold"]:
            st["sold"].remove(k)
        st["seen"].pop(k, None)
        st.setdefault("cool", {})[k] = ts + 300
        if "then I can sell" in w:              # another sell order holds the shares: only the owner can free them
            st["cool"][k] = ts + 60
            tries[k] -= 1                       # asked again every minute, told once
            busy = st.setdefault("busy", [])
            if k in busy:
                stopchase.drop(state, pid, log)
                return True, True
            busy.append(k)
        if tries[k] >= MAX_TRIES:
            st["sold"].append(k)                # enough for this session
        stopchase.drop(state, pid, log)
    if status == "proposed" and w and not w.startswith(("Claude unavailable", "busy:")):
        stopchase.held_back(state, pid, w, log)
    out.append(f"{sym}: emergency sale {qty} @ {it['limit']:.2f} ({sess}) — {how}")
    log(f"extstop {out[-1]}")
    if remote is not None and (how[:3] != "NOT" or tries[k] in (0, 1, MAX_TRIES)):
        try:
            remote.alert(f"Emergency sale: {sym}", f"{how}. {it['rationale']}", sym, "high", "exits", book="real",
                         route=False)
        except Exception:  # noqa: BLE001
            pass
    return True, True                                   # one sale per pass: the heartbeat never waits for the whole book


def _save(sp: Path, st: dict, log):
    import os
    try:
        tmp = sp.with_name(f"{sp.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(st))
        os.replace(tmp, sp)
    except OSError as e:
        log(f"extstop state not saved: {e!r}")           # a full disk never stops an exit


def cycle(bridge, remote, now: datetime | None = None, log=print, quotes: dict | None = None,
          now_ts: float | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    out: list[str] = []
    try:
        sess = session(now)
        if not sess:
            return out
        state = Path(bridge.cfg.state_path)
        snap = _load(state / "ibkr_live_snapshot.json", {})
        rows = rth_only_stops(snap)
        if not rows:
            return out
        if quotes is None:
            from .stopchase import stream_quotes
            quotes = stream_quotes(state, now_ts)
        if not quotes:
            return out
        ts = now_ts or _time.time()
        sp = state / "extstop.json"
        st = _load(sp, {})
        key = f"{now.astimezone(ET).date().isoformat()}:{sess}"
        if not isinstance(st, dict) or st.get("session") != key:
            st = {"session": key, "seen": {}, "sold": []}
        changed = False
        for (acct, sym), r in sorted(rows.items(), key=lambda x: float((st.get("failed") or {}).get("|".join(x[0])) or 0)):
            k = f"{acct}|{sym}"
            try:
                ch, sent = _watch(bridge, remote, state, st, lambda: _save(sp, st, log), acct, sym, r, quotes, sess, ts,
                                  now, log, out)
                changed = changed or ch
            except Exception as e:  # noqa: BLE001 — one holding's trouble never hides the next one
                log(f"extstop {sym}: {e!r}")
                sent = changed = True
                st.setdefault("failed", {})[k] = ts      # looked at last on the next pass
                n = st.setdefault("errors", {})
                n[k] = int(n.get(k) or 0) + 1
                st.setdefault("cool", {})[k] = ts + 60
                if (n[k] == 3 or k in st["sold"]) and remote is not None:     # in `sold` = it may have been sent
                    try:
                        remote.alert(f"{sym}: the emergency sale can't be sent", f"{sym} is under its emergency line and "
                                     f"I can't act on it ({str(e)[:160]}). Look at it in IBKR now.", sym, "high", "exits",
                                     book="real", route=False)
                    except Exception:  # noqa: BLE001
                        pass
            if sent:
                break
        if changed:
            _save(sp, st, log)
    except Exception as e:  # noqa: BLE001
        log(f"extstop skipped: {e!r}")
    return out
