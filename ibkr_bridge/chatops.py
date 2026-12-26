"""Carries out at IBKR what the owner tells Claude in the app chat.

Claude's chat runs in its own process; orders at IBKR can only be changed by the client that placed them (the
watcher), so the chat queues actions in .state/chat_actions.json and the watcher carries them out within a
minute:

  modify    a working order at IBKR: a smaller size, a better limit or a higher stop. Anything that commits more than the
            owner approved is a new order: Claude prepares it, and the owner's tap in the app sends it
  cancel    a working order at IBKR (a protective stop only after the owner's OK in Controls, changes.py)
  raise_stop   move a held position's resting stop(s) UP (stopmove.py; decided by Claude in chat or the dispatcher)
  fit_stop     make the size of the stops equal to the shares held (stopmove.py)
  option_stop  a resting stop on a bought option (optprotect.py)

Every result rings once ("Done: …" / "Couldn't: …") and lands in the order's history (get_activity).
There is no "approve" here: an order goes out on the owner's tap in the app, never on words in the chat.
Only the Ask chat can queue a change or a cancel, never an automatic job (agent.CHAT_ONLY).
"""
from __future__ import annotations

import fcntl
import json
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .files import write
from .store import ET

FILE = "chat_actions.json"


@contextmanager
def _locked(state: Path):
    Path(state).mkdir(parents=True, exist_ok=True)
    with open(Path(state) / "chat_actions.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def queue(state: Path, kind: str, pid: str, **kw) -> dict:
    item = dict(qid=uuid.uuid4().hex[:6], kind=kind, id=pid, at=datetime.now(ET).isoformat(timespec="seconds"), **kw)
    with _locked(state):
        q = _load(Path(state) / FILE, [])
        q.append(item)
        write(Path(state) / FILE, json.dumps(q))
    return item


MAX_TRIES = 2


def _take(state: Path) -> list[dict]:
    """What to carry out now. An action stays in the file until its result is saved, so a crash loses none; each of them
    sets a fixed target (a price, a size, "cancelled"), so the second try after a crash changes nothing twice."""
    with _locked(state):
        q = _load(Path(state) / FILE, [])
        known = {r["qid"] for r in results(state, [a.get("qid") for a in q])}
        q = [dict(a, tries=int(a.get("tries") or 0) + 1) for a in q if a.get("qid") not in known]
        write(Path(state) / FILE, json.dumps(q))
    return q


BUYING = ("stock_buy", "option_buy", "debit_spread_open", "stock_cover", "put_spread_close")
MORE = ("that is more than the owner approved (a bigger size or a worse price). Cancel this order and prepare a new one: "
        "their tap in Orders sends it")


def commits_more(it: dict, qty=None, limit=None) -> bool:
    """Would this change go past what the owner's tap approved?"""
    if qty is not None and int(qty) > float(it.get("qty") or 0):
        return True
    if limit is None or float(limit) == float(it.get("limit") or 0):
        return False
    if it.get("type") == "option_close":                      # buys or sells, depending on the position
        return True
    return (float(limit) > float(it.get("limit") or 0)) == (it.get("type") in BUYING)


def protects(p: dict) -> bool:
    """Would cancelling this take a protection away? A filled buy has only its stop left at IBKR."""
    return p["status"] == "filled" or str(p["intent"].get("type")) in ("stock_stop", "option_stop")


def _describe(it: dict) -> str:
    return f"{str(it.get('type', '')).replace('_', ' ')} {it.get('qty')} {it.get('symbol')}" + (
        f" @ {it.get('limit')}" if it.get("limit") else "") + (f" stop {it.get('stop')}" if it.get("stop") else "")


def process(bridge, remote=None, log=print) -> list[str]:
    """Watcher: carry out what the owner asked for in the chat. -> result lines."""
    state = Path(bridge.cfg.state_path)
    q = _take(state)
    out = []
    for a in q:
        p = bridge.store.get(str(a.get("id"))) if a.get("id") else None
        ok, line = False, ""
        if a.get("kind") in ("raise_stop", "fit_stop", "option_stop"):
            try:
                _not_too_often(a)
                if a["kind"] == "option_stop":
                    ref = f"ostop-{str(a['symbol']).upper()}-{a['expiry']}-{float(a['strike']):g}{a['right']}"
                    ids = bridge._with_broker(False, lambda b: b.option_stop(
                        str(a["symbol"]), str(a["expiry"]), float(a["strike"]), str(a["right"]), int(a["qty"]),
                        float(a["stop"]), float(a["limit"]), ref), live=True, account=a.get("account"))
                    ok = bool(ids)
                    line = (f"{a['symbol']} {a['expiry']} {float(a['strike']):g}{a['right']}: stop {float(a['stop']):g} "
                            f"limit {float(a['limit']):g} GTC working at IBKR ({int(a['qty'])} contract(s))")
                elif a["kind"] == "fit_stop":
                    from .stopmove import fit_to_held
                    ok, line = fit_to_held(bridge, str(a["symbol"]), by=str(a.get("by") or "claude"), log=log)
                else:
                    from .stopmove import raise_stop
                    ok, line = raise_stop(bridge, str(a["symbol"]), float(a["stop"]), why=str(a.get("why") or ""),
                                          by=str(a.get("by") or "claude"), log=log)
            except Exception as e:  # noqa: BLE001
                line = f"Couldn't {a['kind']}: {str(e)[:200]}"
            out.append(line)
            log(f"chat action: {line}")
            _remember(state, dict(a, ok=ok, result=line, done=datetime.now(ET).isoformat(timespec="seconds")))
            noop = a["kind"] == "fit_stop" and "stops already match" in line   # nothing changed: no alert
            if remote is not None and not noop:
                try:
                    # a stop that could not be FITTED to the shares or SET on an option is a problem and rings;
                    # a raise that was refused (room, already there) is information (quiet.py)
                    bad = {"raise_stop": "Couldn't raise stop: ", "fit_stop": "Stop size NOT fixed: ",
                           "option_stop": "Option stop NOT set: "}[a["kind"]]
                    remote.alert(("Stop raised: " if ok else bad) + str(a["symbol"]), line,
                                 str(a["symbol"]), "normal", "exits", book="real", route=False)
                except Exception:  # noqa: BLE001
                    pass
            continue
        try:
            _not_too_often(a)
            if not p or p["intent"].get("account") != "live":
                raise ValueError(f"no real-money order {a.get('id')}")
            it = p["intent"]
            if a["kind"] == "modify":
                if p["status"] not in ("submitted", "approved"):
                    raise ValueError(f"{it.get('symbol')} is {p['status']}, not working at IBKR")
                acct = it.get("ibkr_account")
                bits = []
                if a.get("limit") is not None or a.get("qty") is not None:
                    if commits_more(it, a.get("qty"), a.get("limit")):
                        raise ValueError(MORE)
                    n = bridge._with_broker(False, lambda b: b.modify_working(p["id"], a.get("limit"), a.get("qty")),
                                            live=True, account=acct)
                    if not n:
                        raise ValueError("IBKR has no working order to change for it")
                    if a.get("limit") is not None:
                        it["limit"] = float(a["limit"])
                        bits.append(f"limit {float(a['limit']):g}")
                    if a.get("qty") is not None:
                        it["qty"] = int(a["qty"])
                        bits.append(f"size {int(a['qty'])}")
                if a.get("stop") is not None:
                    cur = float(it.get("stop") or 0)
                    if cur and float(a["stop"]) < cur:
                        raise ValueError(f"stops only move up ({cur:g} -> {float(a['stop']):g} refused)")
                    n = bridge._with_broker(False, lambda b: b.adjust_stop(p["id"], price=float(a["stop"])),
                                            live=True, account=acct)
                    if not n:
                        raise ValueError("IBKR has no resting stop for it")
                    it["stop"] = float(a["stop"])
                    bits.append(f"stop {float(a['stop']):g}")
                bridge.store.set_intent(p["id"], it)
                bridge.store.log(p["id"], "modified", f"by the owner in chat: {', '.join(bits)}")
                bridge.store.db.commit()
                ok, line = True, f"Changed {it.get('symbol')}: {', '.join(bits)}"
            elif a["kind"] == "cancel" and a["tries"] > 1 and p["status"] == "cancelled":
                ok, line = True, f"Cancelled {_describe(it)}"          # done just before the server stopped
            elif a["kind"] == "cancel":
                if p["status"] not in ("submitted", "approved", "filled"):
                    raise ValueError(f"{it.get('symbol')} is {p['status']}")
                if protects(p) and not a.get("tap"):            # it was a buy when it was queued, and it filled meanwhile
                    raise ValueError(f"{it.get('symbol')} is filled: only its stop is left, "
                                     "and that takes your OK in Controls")
                n = bridge._with_broker(False, lambda b: b.cancel_ref(p["id"]), live=True, account=it.get("ibkr_account"))
                if not n:
                    raise ValueError("nothing working at IBKR for it")
                if p["status"] != "filled":
                    bridge.store.set_status(p["id"], "cancelled", f"cancelled by Owner in chat: {a.get('why') or ''}")
                else:
                    bridge.store.log(p["id"], "stop_cancelled", f"by the owner in chat: {a.get('why') or ''}")
                    bridge.store.db.commit()
                ok, line = True, f"Cancelled {_describe(it)} ({n} order(s) at IBKR)"
            else:
                raise ValueError(f"unknown action {a['kind']}")
        except Exception as e:  # noqa: BLE001
            line = f"Couldn't {a.get('kind')} {a.get('id')}: {str(e)[:200]}"
        out.append(line)
        log(f"chat action: {line}")
        _remember(state, dict(a, ok=ok, result=line, done=datetime.now(ET).isoformat(timespec="seconds")))
        if remote is not None:
            try:
                sym = str(((p or {}).get("intent") or {}).get("symbol") or "MARKET")
                remote.alert(("Done: " if ok else "Couldn't: ") + line.split(":", 1)[-1].strip()[:70], line, sym,
                             "high", "orders", book="real", route=False)
            except Exception:  # noqa: BLE001
                pass
    return out


def _not_too_often(a: dict) -> None:
    if a["tries"] > MAX_TRIES:
        raise RuntimeError("the server stopped twice while it did this. Check it in the IBKR app")


def _remember(state: Path, row: dict):
    """Save the result, then take the action out of the queue."""
    p = Path(state) / "chat_actions_log.json"
    log = _load(p, [])
    log.append(row)
    write(p, json.dumps(log[-200:], default=str))
    with _locked(state):
        write(Path(state) / FILE, json.dumps([a for a in _load(Path(state) / FILE, []) if a.get("qid") != row["qid"]]))


def results(state: Path, qids: list[str]) -> list[dict]:
    return [r for r in _load(Path(state) / "chat_actions_log.json", []) if r.get("qid") in set(qids)]
