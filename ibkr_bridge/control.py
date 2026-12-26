"""Kill switch: the owner's manual override from the app (Strategies tab → Controls).

  pause      stop every NEW trade on paper, live or both. Closes, stop moves and exits still run.
  resume     lift the owner's pause (separate from the loss brake, brake.py, which has its own resume).
  close_all  pause + cancel every working entry order + close every open position at IBKR with
             limit orders near the market:
               paper  everything
               live   everything EXCEPT the long-term funds (live.long_term_funds)
             The tap in the app (behind a "real money" confirmation) is the approval for these
             live closes: they don't wait for a second tap.

State: <state>/control.json  {"paper": {...}, "live": {...}, "kills": [request ids]}
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .files import Unreadable, read, write

OPENING = ("stock_buy", "csp_open", "put_spread_open", "cc_open", "option_buy", "debit_spread_open")
SIDES = {"paper": (False,), "live": (True,), "all": (False, True)}


def _path(state_path: Path) -> Path:
    return Path(state_path) / "control.json"


def load(state_path: Path) -> dict:
    """A file that can't be read counts as paused on both sides. Pause, resume and the kill switch still work and write a
    new one."""
    try:
        return read(_path(state_path), {"paper": {}, "live": {}, "kills": []})
    except Unreadable as e:
        side = {"paused": True, "since": "", "why": str(e)}
        return {"paper": dict(side), "live": dict(side), "kills": []}


def save(state_path: Path, st: dict):
    write(_path(state_path), json.dumps(st, indent=1, default=str))


def paused(state_path: Path, live: bool) -> dict | None:
    s = load(state_path).get("live" if live else "paper") or {}
    return s if s.get("paused") else None


def violation(state_path: Path, intent: dict) -> str | None:
    """Opening trades are refused while that side is paused."""
    if intent.get("type") not in OPENING:
        return None
    s = paused(state_path, intent.get("account") == "live")
    if s:
        when = f"since {str(s['since'])[:16]}" if s.get("since") else f"({s.get('why')})"
        return f"new trades are paused from the app {when} — resume them in Controls"
    return None


def set_pause(state_path: Path, scope: str, on: bool, now: datetime, why: str = "") -> dict:
    st = load(state_path)
    for live in SIDES[scope]:
        st["live" if live else "paper"] = ({"paused": True, "since": now.isoformat(), "why": why} if on else {})
    save(state_path, st)
    return st


def is_kill(state_path: Path, intent: dict) -> bool:
    rid = (intent.get("meta") or {}).get("kill_request")
    return bool(rid) and rid in load(state_path).get("kills", [])


def close_intents(positions: list, live: bool, rid: str, funds: set[str]) -> tuple[list[dict], list[str]]:
    """Positions -> close intents (limit a little through the market so they fill). -> (intents, skipped notes)"""
    out, notes = [], []
    for p in positions:
        sym = p.symbol.upper()
        base = {"rationale": "KILL SWITCH: close everything (requested in the app).",
                "meta": {"rule": "kill", "kill_request": rid, "request": rid}, "source": "kill_switch"}
        if live:
            base.update(account="live", purpose="sleeve")
        px = float(p.market_price or p.avg_cost or 0)
        if p.sec_type == "STK":
            if live and sym in funds:
                notes.append(f"{sym}: long-term fund — kept")
                continue
            if p.qty < 0:
                notes.append(f"{sym}: short stock — buy it back in IBKR (the bridge doesn't short stock)")
                continue
            if px <= 0:
                notes.append(f"{sym}: no price — close it in IBKR")
                continue
            if int(p.qty) < 1:            # a fraction can't be sold through the order API
                notes.append(f"{sym}: {p.qty:g} share — sell the fraction in the IBKR app")
                continue
            out.append({**base, "type": "stock_sell", "symbol": sym, "qty": int(p.qty),
                        "limit": round(px * 0.99, 2), "cancel_stops": True})
        elif p.sec_type == "OPT":
            long_ = p.qty > 0
            lim = max(0.01, round(px * (0.9 if long_ else 1.1), 2)) if px > 0 else (0.01 if long_ else None)
            if lim is None:
                notes.append(f"{sym} {p.expiry} {p.strike:g}{p.right}: no price — close it in IBKR")
                continue
            out.append({**base, "type": "option_close", "symbol": sym, "qty": int(abs(p.qty)), "limit": lim,
                        "expiry": str(p.expiry), "strike": float(p.strike), "right": p.right})
    # buy back short options before selling long ones (a spread is never left naked)
    out.sort(key=lambda i: 0 if i["type"] == "option_close" and _is_short(i, positions) else 1)
    return out, notes


def _is_short(intent: dict, positions: list) -> bool:
    return any(p.sec_type == "OPT" and p.symbol.upper() == intent["symbol"] and str(p.expiry) == intent["expiry"]
               and float(p.strike) == intent["strike"] and p.qty < 0 for p in positions)


def close_all(bridge, scope: str, rid: str, now: datetime, log=print) -> dict:
    """Pause, cancel working entries, close positions. Returns a summary for the app.
    A request that is run again, because the server stopped halfway, only does what is left: a position that already has
    its closing order doesn't get a second one."""
    from . import sending
    made = {_contract(p["intent"]): p for p in reversed(bridge.store.for_request(rid))}      # the newest wins
    set_pause(bridge.cfg.state_path, scope, True, now, why="close everything")
    st = load(bridge.cfg.state_path)
    st["kills"] = ([k for k in st.get("kills", []) if k != rid] + [rid])[-20:]
    save(bridge.cfg.state_path, st)
    funds = {s.upper() for s in bridge.cfg.live.long_term_funds}
    summary = {"cancelled": 0, "closes": [], "notes": []}
    for live in SIDES[scope]:
        if live and bridge.live_factory is None:
            summary["notes"].append("live trading is off — nothing to close there")
            continue
        side = "live" if live else "paper"
        # 1) proposals still waiting -> rejected; sent opening orders -> cancelled at IBKR
        for p in bridge.store.list(statuses=("proposed",)):
            if bridge.is_live(p["intent"]) == live and p["intent"].get("type") in OPENING:
                bridge.store.set_status(p["id"], "rejected", "kill switch", now=now)
        working = [p["id"] for p in bridge.store.list(statuses=("approved", "submitted"))
                   if bridge.is_live(p["intent"]) == live and p["intent"].get("type") in OPENING]

        def cancel(b, refs=working, side=side):
            for ref in refs:                              # one that fails doesn't keep the others working
                try:
                    summary["cancelled"] += b.cancel_ref(ref)
                except Exception as e:  # noqa: BLE001
                    summary["notes"].append(f"{side}: cancelling {ref} failed: {e}")
        try:
            if working:
                bridge._with_broker(False, cancel, live=live)
        except Exception as e:  # noqa: BLE001
            summary["notes"].append(f"{side}: cancelling entries failed: {e}")
        # 2) close every position — in every real account when live
        accounts = list(bridge.live_accounts()) if live else [None]
        intents, notes = [], []
        for a in accounts:
            try:
                acct = bridge._with_broker(True, lambda b: b.account_state(), live=live, account=a)
            except Exception as e:  # noqa: BLE001
                summary["notes"].append(f"{side}{' ' + a[-3:] if a else ''}: IBKR not reachable: {e}")
                continue
            its, ns = close_intents(acct.positions, live, rid, funds)
            intents += [{**i, "ibkr_account": a} if a else i for i in its]
            notes += ns
        summary["notes"] += [f"{side}: {n}" for n in notes]
        for it in intents:
            p = made.pop(_contract(it), None)
            if p is None or p["status"] in ("error", "rejected", "expired", "cancelled"):
                p = bridge.propose(it, now=now)
            if p["status"] == "proposed" and not sending.tried(bridge.store, p["id"]):
                try:
                    p = bridge.approve(p["id"], lambda *_: True, now=now, by="Owner (kill switch)", tap=rid)
                except Exception as e:  # noqa: BLE001
                    p = {**bridge.store.get(p["id"]), "message": str(e)}
            summary["closes"].append(dict(id=p["id"], side=side, symbol=it["symbol"], status=p["status"],
                                          message=p.get("message")))
            log(f"kill {side} {it['symbol']} -> {p['status']}")
    for p in made.values():                               # closed before the server stopped
        summary["closes"].append(dict(id=p["id"], side="live" if bridge.is_live(p["intent"]) else "paper",
                                      symbol=p["intent"]["symbol"], status=p["status"], message=p["message"]))
    return summary


def _contract(it: dict) -> tuple:
    return tuple(it.get(k) for k in ("account", "ibkr_account", "type", "symbol", "expiry", "strike", "right"))


def process(bridge, remote, req: dict, now: datetime, log=print) -> tuple[str, str]:
    """Handle one app request of kind pause / resume / close_all. -> (status, message)"""
    kind, scope = req["kind"], str(req.get("symbol") or "all").lower()
    if scope not in SIDES:
        return "error", f"scope must be paper, live or all (got {scope})"
    if kind == "pause":
        set_pause(bridge.cfg.state_path, scope, True, now, why=req.get("note") or "paused in the app")
        return "done", f"New trades paused ({scope}). Exits and stops keep running."
    if kind == "resume":
        set_pause(bridge.cfg.state_path, scope, False, now)
        return "done", f"New trades resumed ({scope})."
    s = close_all(bridge, scope, req["id"], now, log)
    bad = [c for c in s["closes"] if c["status"] not in ("submitted", "filled")]
    sent = len(s["closes"]) - len(bad)
    msg = (f"Paused {scope}; cancelled {s['cancelled']} working order(s); sent {sent} close(s)"
           + (f"; {len(bad)} not sent: " + "; ".join(f"{c['symbol']} {c['message']}"[:80] for c in bad) if bad else "")
           + ("; " + "; ".join(s["notes"]) if s["notes"] else ""))
    try:
        remote.alert("Kill switch done" if not bad else "Kill switch: some closes failed", msg, "KILL", "high", "kill")
    except Exception:  # noqa: BLE001
        pass
    return ("done" if not bad else "error"), msg[:900]
