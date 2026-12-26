"""Requests from the app: the buttons that aren't a decision about an order.

The app writes a row to bridge_requests, process_requests() answers it. There are three kinds of answer:
  * at once: analyze, check_order, control, ibkr_login, pause, resume, close_all, resume_live, sell_now
  * by a process of its own, which answers the request itself: ask, chain, check_trade, scan
  * an error, for a kind this version doesn't know

The protect process takes URGENT_KINDS within seconds, the watcher takes the rest.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

from .store import now_utc

URGENT_KINDS = ("sell_now", "pause", "resume", "close_all", "control", "ibkr_login")
SCAN_MAX_S = 25 * 60          # a scan that hasn't answered by then was stopped by a restart
SELL_UNDER_BID = 0.002        # Sell now: the limit is this far under the bid, so that it fills


# ---------------------------------------------------------------- Sell now
def sell_now(bridge, symbol: str, qty_note=None, quotes=None, rid: str | None = None) -> str:
    """The owner tapped "Sell now" on a held stock. Sells the whole position (or `qty_note` shares) just under the bid,
    in extended hours too, and cancels its stops first so that nothing can sell short afterwards. The tap is the
    approval: there is no second confirmation.
    rid: the app's request. One request makes one order, also when the server stops before it could answer."""
    made = bridge.store.for_request(rid) if rid else []
    if made:
        return _send(bridge, made[0], rid)
    sym = symbol.upper()
    snap = json.loads((bridge.cfg.state_path / "ibkr_live_snapshot.json").read_text())
    pos = [p for p in snap.get("all_positions") or [] if str(p.get("symbol", "")).upper() == sym
           and p.get("sec_type", "STK") == "STK" and float(p.get("qty") or 0) > 0]
    if not pos:
        raise ValueError(f"no {sym} shares held in a real account")
    acct, held = pos[0].get("account"), float(pos[0]["qty"])
    part = str(qty_note or "").strip()
    qty = int(min(float(part), held)) if part.replace(".", "", 1).isdigit() else int(held)
    if qty <= 0:
        raise ValueError("nothing to sell")
    if quotes is None:
        from . import ai
        quotes = ai.quotes
    q = quotes([sym]).get(sym) or {}
    ref = float(q.get("bid") or q.get("last") or 0)
    if ref <= 0:
        raise ValueError(f"no live price for {sym} right now")
    everything = qty >= held
    it = dict(type="stock_sell", symbol=sym, qty=qty, limit=round(ref * (1 - SELL_UNDER_BID), 2), cancel_stops=everything,
              account="live", purpose="sleeve", ibkr_account=acct,
              rationale=f"Sell now from the app: {qty} {sym} just under the bid ({ref:.2f}).",
              meta={"rule": "sell_now", "strategy": "protect", **({"request": str(rid)} if rid else {})})
    if not everything:
        it["keep_qty"] = int(held - qty)
    return _send(bridge, bridge.propose(it), rid)


def _send(bridge, p: dict, rid: str | None) -> str:
    from . import sending
    if p["status"] == "proposed" and not sending.tried(bridge.store, p["id"]):
        p = bridge.approve(p["id"], lambda *_: True, by="Owner (app Sell now)", tap=rid)
    elif p["status"] == "approved":
        raise sending.Unconfirmed("being looked up at IBKR")
    if p["status"] not in ("submitted", "filled"):
        raise ValueError(p.get("message") or "the sell was refused")
    it = p["intent"]
    return f"{p['status']}: SELL {it['qty']} {it['symbol']} LMT {it['limit']:.2f}"


# ---------------------------------------------------------------- answered by a process of its own
def _start(bridge, r: dict, folder: str, log: str, args: list[str]) -> str | None:
    """Starts `python -m ibkr_bridge <args> --rid <id>` once per request. The process answers the request."""
    home = bridge.cfg.state_path / folder
    mark = home / "asking" / str(r["id"])
    if mark.exists():
        return None
    mark.parent.mkdir(parents=True, exist_ok=True)
    mark.write_text("started")
    with open(home / log, "a") as out:
        subprocess.Popen([sys.executable, "-m", "ibkr_bridge", *args, "--rid", str(r["id"])],
                         cwd=str(Path(__file__).resolve().parent.parent), stdout=out, stderr=subprocess.STDOUT)
    return r["kind"]


def _ask(bridge, remote, r, now):
    note = [str(r["note"])] if r.get("note") else []
    image = ["--image"] if r.get("has_image") else []
    return _start(bridge, r, "ai", "run.log", ["ai", "ask", str(r.get("symbol") or "GENERAL"), *note, *image])


def _chain(bridge, remote, r, now):
    expiry = ["--expiry", str(r["note"])] if r.get("note") else []
    return _start(bridge, r, "options", "chain.log", ["chain", str(r.get("symbol") or ""), *expiry])


def _check_trade(bridge, remote, r, now):
    """The note is "horizon|the owner's words"."""
    horizon, _, words = str(r.get("note") or "").partition("|")
    image = ["--image"] if r.get("has_image") else []
    return _start(bridge, r, "tradechecks", "run.log",
                  ["tradecheck", str(r.get("symbol") or ""), "--horizon", horizon or "swing", "--note", words, *image])


def _scan(bridge, remote, r, now):
    from . import scan
    mark = bridge.cfg.state_path / "swingdesk" / "scanning" / str(r["id"])
    if mark.exists():
        if time.time() - mark.stat().st_mtime <= SCAN_MAX_S:
            return None
        remote.request_done(r["id"], "error", "The scan stopped without an answer: tap Scan now again.", None)
        mark.unlink()
        return "scan error"
    status, msg = scan.start(bridge.cfg, str(r["id"]))
    if status == "pending":
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text("started")
    else:
        remote.request_done(r["id"], status, msg, None)
    return f"scan {status}"


# ---------------------------------------------------------------- answered at once: -> the message for the app
def _analyze(bridge, remote, r, now):
    from .analysis_run import request
    return request(bridge.cfg, remote, str(r["symbol"]))


def _check_order(bridge, remote, r, now):
    """"Prepare the order" on a trade check: the order then waits for the owner's tap."""
    from .tradecheck import order
    return order(bridge.cfg, bridge, str(r.get("note") or ""))


def _control(bridge, remote, r, now):
    """The Controls page: switches, hands off, limits."""
    from . import sysctl
    state = bridge.cfg.state_path
    try:
        return sysctl.apply_request(state, json.loads(r.get("note") or "{}"), by="Owner (app)", remote=remote)
    finally:                                   # the page shows what is set now, also after a change that failed
        try:
            sysctl.publish_controls(state, remote, bridge.store, bridge.cfg)
        except Exception:  # noqa: BLE001
            pass


def _ibkr_login(bridge, remote, r, now):
    from .health import request_login
    return request_login(bridge.cfg.state_path, by="Owner (app)")


def _resume_live(bridge, remote, r, now):
    """Lifts the loss brake. Only the owner can."""
    from . import brake
    net_liq = None
    if bridge.live_factory is not None:
        net_liq = bridge._with_broker(True, lambda b: b.account_state(), live=True).net_liq
    brake.resume(bridge.cfg.state_path, net_liq, now)
    return "Live trading resumed. The high restarts from today."


def _sell_now(bridge, remote, r, now):
    return sell_now(bridge, str(r["symbol"]), r.get("note"), rid=str(r["id"]))


OWN_PROCESS = {"ask": _ask, "chain": _chain, "check_trade": _check_trade, "scan": _scan}
AT_ONCE = {"analyze": _analyze, "check_order": _check_order, "control": _control, "ibkr_login": _ibkr_login,
           "resume_live": _resume_live, "sell_now": _sell_now}
KILL_SWITCH = ("pause", "resume", "close_all")


def _handle(bridge, remote, r: dict, now) -> str | None:
    """-> what happened, for the log. None: nothing new to say about this request."""
    kind = r.get("kind")
    if kind in OWN_PROCESS:
        return OWN_PROCESS[kind](bridge, remote, r, now)
    if kind in KILL_SWITCH:
        from . import control
        status, msg = control.process(bridge, remote, r, now)
        remote.request_done(r["id"], status, msg, None)
        return f"{kind} {status}"
    if kind not in AT_ONCE:
        raise ValueError(f"this version of the server doesn't know the request '{kind}'")
    remote.request_done(r["id"], "done", AT_ONCE[kind](bridge, remote, r, now), None)
    return kind


def process_requests(bridge, remote, now=None, only=None, skip=None) -> list[tuple[str, str]]:
    """Answers the app's waiting requests. only / skip: request kinds. -> [(request id, what happened)]"""
    from .sending import Unconfirmed
    out = []
    for r in remote.requests_pending():
        if (only is not None and r.get("kind") not in only) or (skip is not None and r.get("kind") in skip):
            continue
        try:
            done = _handle(bridge, remote, r, now or now_utc())
        except Unconfirmed:
            continue                           # answered when the lookup at IBKR is done (sending.py)
        except Exception as e:  # noqa: BLE001 — every request gets an answer
            remote.request_done(r["id"], "error", str(e)[:300], None)
            done = "error"
        if done:
            out.append((r["id"], done))
    return out
