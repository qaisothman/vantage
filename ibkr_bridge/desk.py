"""Claude's desk: the strategy sends ideas, Claude decides them together with the whole book in view.

Judged one by one, ideas compete for the same cash and can be the same bet twice. So Bridge.propose stores a real-money
opening from a strategy as usual (all risk checks ran) and marks it meta.desk_pending: it is not shown in the app, not
reviewed alone and not placed by a standing rule. The watcher starts the desk once the ideas have settled. Claude decides
each one:
  take   the mark goes away, with optional changes (a better limit, a smaller size, GTC or DAY). The order then follows
         its normal path: the desk never replaces the owner's tap.
  wait   it stays pending until a time. The same idea posted again keeps the wait (key = symbol|strategy|type).
  drop   it is withdrawn with the reason. The same idea is passed again without asking Claude for `days` (1).
Not through the desk: what the owner asked for or only the owner can send, Claude's own decisions (rounds, alerts, crash
protocol, review fixes), hedges, exits and stops.
When Claude can't be reached, or an idea has waited for RELEASE_MIN, the ideas are released to the normal review: an idea is
never lost.
State .state/desk/ (state.json, log.json, run.lock); command `desk [--dry]`.
"""
from __future__ import annotations

import fcntl
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .principles import RUIN_RULE
from .store import ET
from .strategy import text as strategy

GATED_TYPES = ("stock_buy", "option_buy", "put_spread_open", "csp_open", "cc_open", "debit_spread_open")
EXEMPT_FLAGS = ("asked", "claude_decided", "claude_fix", "desk", "crash_buyback", "kill_request", "hedge", "needs_tap",
                "tap_only")
SETTLE_S = 45            # a strategy posts several ideas at once: wait until none arrived for this long
MAX_WAIT_S = 180         # ... but never longer than this after the oldest new idea
RELEASE_MIN = 30         # pending this long without a decision (desk down) -> released to the normal review
MAX_IDEAS = 20           # per desk run
DEFAULT_WAIT_MIN = 45
DESK = """CLAUDE'S DESK. The strategy (code) found the trade ideas below for real money, with a stop and a size. Decide
which are worth taking now with the whole book in view. Look before you decide: get_portfolio (holdings, waiting and working
orders), get_risk (what everything loses if every stop hits), get_market, and for a name you are unsure of get_chart,
get_business, get_headlines or get_events.
Decide every idea:
- take: it fits now. Optional changes: limit (a better level from the chart; a buy stays above its stop), qty_factor
  0.25-1 (smaller only), tif DAY|GTC. WHO DECIDES in the rules below says which orders then wait for the owner's tap.
- wait: right idea, wrong moment. Give `until` (HH:MM New York or YYYY-MM-DD). If a price decides it, set a tripwire there
  (set_tripwire).
- drop: not worth the money or the risk now. Give `days` (0-5) before the same idea may come back.
Compare the ideas with each other and with what the owner holds: of two that are the same bet, take the better one. Judge an
idea by the rules of its strategy. An idea that is over a limit waits for the owner's tap: say what speaks for it.
An idea may carry `thesis` (why the owner holds that name, the line that makes it wrong, what not to do) or `recentlyClosed`
(how the last position in it ended). Stay consistent with them, or change the thesis with update_thesis and say why.
Answer with ONE JSON object and nothing after it:
{"decisions": [{"id": "<idea id>", "action": "take|wait|drop", "limit": null, "qty_factor": null, "tif": null,
  "until": null, "days": null, "why": "<one plain sentence the owner will read>"}],
 "summary": "<two short lines: what you took and why the rest waits>"}"""
DESK += f"\n\n{strategy.SUMMARY}\n\n{RUIN_RULE}"


# ---------------------------------------------------------------- the gate (Bridge.propose)
def gate(intent: dict) -> bool:
    """Should this real-money proposal wait for the desk instead of going to review / the owner's tap directly?"""
    if intent.get("account") != "live" or intent.get("purpose", "sleeve") != "sleeve":
        return False
    if intent.get("type") not in GATED_TYPES:
        return False
    m = intent.get("meta") or {}
    if any(m.get(f) for f in EXEMPT_FLAGS) or m.get("rule"):
        return False
    return True


def mark(intent: dict, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    return {**intent, "meta": {**(intent.get("meta") or {}), "desk_pending": now.isoformat(timespec="seconds")}}


def is_pending(p: dict) -> bool:
    return p.get("status") == "proposed" and bool((p.get("intent", {}).get("meta") or {}).get("desk_pending"))


def is_dropped(p: dict) -> bool:
    return ((p.get("intent", {}).get("meta") or {}).get("desk") or {}).get("action") == "drop"


def key(intent: dict) -> str:
    m = intent.get("meta") or {}
    return "|".join([str(intent.get("symbol", "")).upper(), str(m.get("strategy") or ""),
                     str(intent.get("type") or "")])


# ---------------------------------------------------------------- state
def _p(state) -> Path:
    d = Path(state) / "desk"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def _save(p: Path, d):
    tmp = Path(p).with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1, default=str))
    tmp.replace(p)


def _state(state) -> dict:
    s = _load(_p(state) / "state.json", {})
    s.setdefault("waits", {})
    s.setdefault("drops", {})
    s.setdefault("seen", {})
    return s


def pending(store) -> list[dict]:
    return [p for p in store.list(statuses=("proposed",), limit=400) if is_pending(p)]


def _until_dt(until, now: datetime) -> datetime:
    et = now.astimezone(ET)
    try:
        s = str(until or "").strip()
        if len(s) <= 5 and ":" in s:
            h, m = (int(x) for x in s.split(":"))
            t = et.replace(hour=h, minute=m, second=0, microsecond=0)
            return t if t > et else t + timedelta(days=1)
        if len(s) >= 10:
            d = datetime.fromisoformat(s[:10]).replace(hour=9, minute=35, tzinfo=ET)
            return d if d > et else et + timedelta(minutes=DEFAULT_WAIT_MIN)
    except (ValueError, TypeError):
        pass
    return et + timedelta(minutes=DEFAULT_WAIT_MIN)


def todo(store, state, now: datetime | None = None) -> tuple[list[dict], list[tuple[dict, str]]]:
    """-> (ideas Claude must decide now, [(idea, drop reason)] passed again without asking)."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    st = _state(state)
    ask, auto_drop = [], []
    for p in pending(store):
        k = key(p["intent"])
        d = st["drops"].get(k)
        if d and d.get("until", "") > now.isoformat():
            auto_drop.append((p, d.get("why") or "passed earlier today"))
            continue
        w = st["waits"].get(k)
        if w and w.get("until", "") > now.isoformat():
            continue
        ask.append(p)
    return ask[:MAX_IDEAS], auto_drop


def ready(store, state, now: datetime | None = None) -> bool:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    ask, auto_drop = todo(store, state, now)
    if auto_drop:
        return True
    if not ask:
        return False
    times = [datetime.fromisoformat(p["intent"]["meta"]["desk_pending"]) for p in ask]
    newest, oldest = max(times), min(times)
    return (now - newest).total_seconds() >= SETTLE_S or (now - oldest).total_seconds() >= MAX_WAIT_S


def release(bridge, p: dict, why: str, now: datetime | None = None) -> None:
    """Release an idea from the desk to per-symbol review + standing rules / the owner's tap."""
    it = dict(p["intent"])
    m = {k: v for k, v in (it.get("meta") or {}).items() if k != "desk_pending"}
    at = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    m["desk"] = {"action": "released", "why": why[:200], "at": at}
    it["meta"] = m
    bridge.store.set_intent(p["id"], it, now)
    bridge.store.log(p["id"], "desk_released", why[:300], now)
    bridge.store.db.commit()


def release_stale(bridge, now: datetime | None = None, log=print) -> int:
    """An idea the desk never decided (desk process down) must not sit hidden: release it after RELEASE_MIN."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    n = 0
    for p in pending(bridge.store):
        try:
            t = datetime.fromisoformat(p["intent"]["meta"]["desk_pending"])
        except (KeyError, ValueError, TypeError):
            continue
        st = _state(bridge.cfg.state_path)
        w = st["waits"].get(key(p["intent"]))
        if w and w.get("until", "") > now.isoformat():
            continue                                   # Claude is waiting on purpose
        if (now - t).total_seconds() >= RELEASE_MIN * 60 and not _running(bridge.cfg.state_path):
            release(bridge, p, f"Claude's desk didn't decide in {RELEASE_MIN} min — normal review", now)
            n += 1
    if n:
        log(f"desk: released {n} undecided idea(s) to the normal review")
    return n


def _running(state) -> bool:
    try:
        with open(_p(state) / "run.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
        return False
    except OSError:
        return True


# ---------------------------------------------------------------- one desk run
def _book(state) -> str:
    """What the one decider sees of the book when it sits at the desk (it has no tools): the market, what the owner
    holds with each position's thesis, total risk."""
    try:
        from . import mind
        from .ai import market
        mk = market(Path(state))
        keep = {k: mk.get(k) for k in ("status", "base", "why", "realAccount", "held", "sleeves", "totalRisk",
                                       "sessionTempo") if mk.get(k)}
        return json.dumps(keep, default=str)[:6000] + "\n" + mind.block(state)[:6000]
    except Exception:  # noqa: BLE001
        return ""


def describe_idea(p: dict, state=None) -> dict:
    from .broker import describe
    it = p["intent"]
    m = it.get("meta") or {}
    try:
        lines = describe(it)
    except Exception:  # noqa: BLE001
        lines = []
    sc = m.get("score") or {}
    st = m.get("stop") or {}
    try:
        from .standing import risk_tier
        tier = risk_tier(it)
    except Exception:  # noqa: BLE001
        tier = m.get("tier")
    tap = tier == "approve" or m.get("over_limit")
    out = dict(id=p["id"], symbol=it.get("symbol"), strategy=m.get("strategy") or it.get("type"),
               order=" | ".join(lines)[:260], why=str(it.get("rationale") or "")[:380],
               score=sc.get("value"), grade=sc.get("grade"), reasons=(sc.get("reasons") or [])[:5],
               stopPct=st.get("riskPct"), sector=m.get("sector"), overLimit=m.get("over_limit"),
               heatAfterPct=(m.get("heat") or {}).get("afterPct"),
               tier="needs the owner's tap" if tap else "autopilot")
    if state is not None:
        try:                               # what the theses already say about this name
            from .mind import for_symbol
            th = for_symbol(state, it.get("symbol")) or {}
            live_ = [t for t in th.get("theses") or [] if t.get("status") != "planned" or t.get("doNot")]
            if live_:
                out["thesis"] = live_
            if th.get("recentlyClosed"):
                out["recentlyClosed"] = th["recentlyClosed"]
        except Exception:  # noqa: BLE001
            pass
    return {k: v for k, v in out.items() if v not in (None, [], "")}


def apply_take(bridge, p: dict, d: dict, now: datetime) -> tuple[bool, str]:
    it = dict(p["intent"])
    changes = []
    if d.get("limit") is not None and it.get("limit"):
        try:
            lim = round(float(d["limit"]), 2)
            old = float(it["limit"])
            if 0.85 * old <= lim <= 1.15 * old and not (it.get("stop") and lim <= float(it["stop"])) and lim != old:
                it["limit"] = lim
                changes.append(f"limit {old:g} -> {lim:g}")
        except (TypeError, ValueError):
            pass
    if d.get("qty_factor") is not None and it.get("qty"):
        try:
            f = float(d["qty_factor"])
            if 0 < f < 1:
                q = max(1, int(int(it["qty"]) * f))
                if q != int(it["qty"]):
                    changes.append(f"size {it['qty']} -> {q}")
                    it["qty"] = q
        except (TypeError, ValueError):
            pass
    if it.get("type") == "stock_buy" and it.get("account") == "live" and (it.get("qty") != p["intent"].get("qty")
                                                                          or it.get("limit") != p["intent"].get("limit")):
        try:                          # a smaller size must still be worth its fees (costgate.py)
            from .costgate import check as _cost
            q0 = int(p["intent"].get("qty") or 0)

            q_cut = int(it["qty"])

            def _grow():
                """The smallest size from Claude's cut up to the original that still covers its fees (the cost share
                only falls as the size grows, so a binary search finds it in a few checks)."""
                it["qty"] = q_cut
                o, dr = _cost(bridge.cfg.state_path, it, now)
                if not dr or q_cut >= q0:
                    return o, dr
                lo, hi = q_cut, q0                                  # lo is too dear; hi is the original
                while hi - lo > 1:
                    it["qty"] = (lo + hi) // 2
                    if _cost(bridge.cfg.state_path, it, now)[1]:
                        lo = it["qty"]
                    else:
                        hi = it["qty"]
                it["qty"] = hi
                return _cost(bridge.cfg.state_path, it, now)
            out, dear = _grow()
            if dear and it.get("limit") != p["intent"].get("limit"):     # the new limit leaves too little room to the
                it["limit"] = p["intent"].get("limit")                    # stop for its fees: keep the old limit
                changes[:] = [c for c in changes if not c.startswith("limit ")]
                out, dear = _grow()                                       # from Claude's cut again, not the grown size
            if int(it["qty"]) != int(out.get("qty") or 0):
                out = dict(out, qty=it["qty"])
            if changes and changes[-1].startswith("size ") and int(it["qty"]) != int(changes[-1].split(" -> ")[-1]):
                changes[-1] = f"size {p['intent']['qty']} -> {it['qty']} (smaller would not cover its fees)"
                if int(it["qty"]) == q0:
                    changes.pop()
            it = out
        except Exception:  # noqa: BLE001
            pass
    if d.get("tif") in ("DAY", "GTC") and it.get("type") == "stock_buy" and it.get("tif") != d["tif"]:
        it["tif"] = d["tif"]
        changes.append(f"{d['tif']}")
    why = str(d.get("why") or "").strip()[:300]
    m = {k: v for k, v in (it.get("meta") or {}).items() if k != "desk_pending"}
    m["desk"] = {"action": "take", "why": why, "changes": changes, "at": now.isoformat(timespec="seconds")}
    it["meta"] = m
    it["rationale"] = (str(it.get("rationale") or "") + f" Claude's desk: {why}"
                       + (f" (changed: {', '.join(changes)})" if changes else "")).strip()[:1200]
    bridge.store.set_intent(p["id"], it, now)
    bridge.store.log(p["id"], "desk_take", {"why": why, "changes": changes}, now)
    bridge.store.db.commit()
    return True, ", ".join(changes)


def _mark_reviewed(state: Path, remote, items: list[tuple[dict, str]], now_et: datetime):
    rv = _load(state / "ai" / "reviews.json", {})
    try:
        from .decide import price_now
    except Exception:  # noqa: BLE001
        price_now = lambda *_: None
    for p, note in items:
        # desk=True + the price it was decided at: the review looks again only if news or price moved
        # (decide.moved)
        rv[p["id"]] = dict(at=now_et.isoformat(timespec="minutes"), verdict="ok",
                           symbol=str(p["intent"].get("symbol", "")).upper(), usd=0, reused=True, fixed=True,
                           desk=True, px=price_now(state, p["intent"]),
                           strategy=(p["intent"].get("meta") or {}).get("strategy"), note=note[:600])
    (state / "ai").mkdir(parents=True, exist_ok=True)
    (state / "ai" / "reviews.json").write_text(json.dumps(rv))
    if remote is not None:
        for p, note in items:
            try:
                remote.review_save(p["id"], "ok", note[:1500])
            except Exception:  # noqa: BLE001
                pass


def parse(answer: str) -> dict:
    from .ai import parse_json
    d = parse_json(answer, want=dict) if answer else None
    return d if isinstance(d, dict) else {}


def run(bridge, remote=None, log=print, post=None, dry: bool = False, now: datetime | None = None,
        decide=None) -> dict:
    """One desk pass. `decide(question) -> (answer_text, usd, actions)` replaces Claude in tests."""
    state = Path(bridge.cfg.state_path)
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    lock = open(_p(state) / "run.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return dict(skipped="another desk run is going")
    try:
        return _run(bridge, remote, log, post, dry, now, decide, state)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def _run(bridge, remote, log, post, dry, now, decide, state) -> dict:
    st = _state(state)
    ask, auto_drop = todo(bridge.store, state, now)
    out = dict(taken=[], waiting=[], dropped=[], passed=[], released=[])
    for p, why in auto_drop:                              # same idea, already passed: no Claude call
        if not dry:
            it = dict(p["intent"])
            it["meta"] = {**{k: v for k, v in (it.get("meta") or {}).items() if k != "desk_pending"},
                          "desk": {"action": "drop", "why": why, "at": now.isoformat(timespec="seconds")}}
            bridge.store.set_intent(p["id"], it, now)
            bridge.reject(p["id"], f"Claude's desk passed earlier: {why}"[:300], now=now)
        out["passed"].append(p["intent"].get("symbol"))
    if not ask:
        return out
    ideas = [describe_idea(p, state) for p in ask]
    question = (f"{len(ideas)} idea(s) from the strategies wait for your decision (New York {now.astimezone(ET):%H:%M}):\n"
                + json.dumps(ideas, default=str)[:14000])
    start = now
    try:
        from . import decide as _dec
        ones = {}
        if decide is None and _dec.mode(bridge.cfg, "desk") == "on":      # the one decider, one answer format
            facts = question + "\n\nTHE BOOK\n" + _book(state)
            res1 = _dec.decide(bridge.cfg, "desk", "DESK", facts, post=post, max_tokens=6000)
            ones = {str(x.get("id")): x for x in res1["decisions"]}
            answer = json.dumps({"decisions": [_dec.to_desk(x) for x in res1["decisions"]], "summary": res1["summary"]})
            usd, actions = res1["usd"], []
        elif decide is not None:
            answer, usd, actions = decide(question)
        else:
            from . import agent
            res = agent.run(bridge.cfg, question, bridge=bridge, remote=remote, symbol="DESK", post=post, log=log,
                            system_extra=DESK, job="desk", max_tokens=6000)
            answer = res["answer"].split("**Done in the system:**")[0]
            usd, actions = res.get("usd"), res.get("actions") or []
        dec = parse(answer)
        decisions = {str(x.get("id")): x for x in dec.get("decisions") or [] if isinstance(x, dict)}
        if decide is None and not ones and decisions and not dry:   # shadow: same ideas to the one decider, later
            _dec.queue_shadow(bridge.cfg, "desk", "DESK", question + "\n\nTHE BOOK\n" + _book(state),
                              dict(decisions={k: str(x.get("action") or "").lower() for k, x in decisions.items()},
                                   usd=usd), refs=list(decisions))
        for pid, x in ones.items():                                 # on: thesis updates of the taken ideas
            cur_ = bridge.store.get(pid)
            if cur_ and x.get("thesisUpdate") and not dry:
                from . import mind as _mind
                _dec.apply_thesis(state, _mind.key_of(cur_["intent"]), "desk", x)
        if not decisions:
            raise RuntimeError("no decisions in Claude's answer")
    except Exception as e:  # noqa: BLE001 — never hide ideas: back to the normal review
        log(f"desk: Claude unavailable ({e}) — releasing {len(ask)} idea(s) to the normal review")
        if not dry:
            for p in ask:
                release(bridge, p, f"Claude's desk unavailable ({str(e)[:80]}) — normal review", now)
        out["released"] = [p["intent"].get("symbol") for p in ask]
        return out
    now_et = now.astimezone(ET)
    reviewed = []
    for p in ask:
        d = decisions.get(p["id"])
        sym = p["intent"].get("symbol")
        k = key(p["intent"])
        if not d:                                         # not answered: look again a bit later
            st["waits"][k] = dict(until=(now + timedelta(minutes=20)).isoformat(), why="not decided in that pass")
            continue
        act = str(d.get("action") or "").lower()
        why = str(d.get("why") or "").strip()[:300]
        if not dry:                                   # one place for every Claude decision (decisions.py)
            from .decisions import record as _decided
            _decided(bridge.cfg.state_path, "desk", sym,
                     act if p["intent"].get("type") == "stock_buy" or act != "take" else "note", why, refs=[p["id"]])
        if dry:
            out[{"take": "taken", "wait": "waiting", "drop": "dropped"}.get(act, "waiting")].append(f"{sym}: {why}")
            continue
        if act == "take":
            cur = bridge.store.get(p["id"])
            if not cur or not is_pending(cur):
                continue
            _, ch = apply_take(bridge, cur, d, now)
            try:                           # the thesis records who took it and why (mind.py)
                from . import mind
                mind.touch(state, mind.key_of(cur["intent"]), "claude (desk)", "took the idea",
                           why + (f" (changed: {ch})" if ch else ""), now)
            except Exception:  # noqa: BLE001
                pass
            reviewed.append((bridge.store.get(p["id"]),
                             f"Claude's desk took it: {why}" + (f" (changed: {ch})" if ch else "")))
            st["waits"].pop(k, None)
            out["taken"].append(dict(id=p["id"], symbol=sym, why=why, changes=ch,
                                     tap=describe_idea(cur).get("tier") == "needs the owner's tap"))
        elif act == "drop":
            try:
                days = max(0, min(5, int(d.get("days") if d.get("days") is not None else 1)))
            except (TypeError, ValueError):
                days = 1
            it = dict(p["intent"])
            it["meta"] = {**{k_: v for k_, v in (it.get("meta") or {}).items() if k_ != "desk_pending"},
                          "desk": {"action": "drop", "why": why, "at": now.isoformat(timespec="seconds")}}
            bridge.store.set_intent(p["id"], it, now)
            try:
                bridge.reject(p["id"], f"Claude's desk passed: {why}"[:300], now=now)
            except ValueError:
                pass
            until = (now_et.replace(hour=23, minute=59) + timedelta(days=days - 1) if days
                     else now + timedelta(minutes=DEFAULT_WAIT_MIN))
            st["drops"][k] = dict(until=until.astimezone(timezone.utc).isoformat(), why=why)
            out["dropped"].append(dict(symbol=sym, why=why))
        else:                                             # wait (or anything unclear)
            u = _until_dt(d.get("until"), now)
            st["waits"][k] = dict(until=u.astimezone(timezone.utc).isoformat(), why=why)
            out["waiting"].append(dict(symbol=sym, why=why, until=u.strftime("%a %H:%M")))
    if dry:
        return out
    for q in bridge.store.list(statuses=("proposed",), limit=200):       # orders the desk itself prepared
        qm = q["intent"].get("meta") or {}
        if (qm.get("desk") or {}).get("action") == "new" and q["created_at"] >= start.isoformat():
            reviewed.append((q, "Prepared by Claude's desk"))
    if reviewed:
        _mark_reviewed(state, remote, reviewed, now_et)
    cut = (now - timedelta(days=6)).isoformat()
    st["waits"] = {k: v for k, v in st["waits"].items() if v.get("until", "") > cut}
    st["drops"] = {k: v for k, v in st["drops"].items() if v.get("until", "") > cut}
    _save(_p(state) / "state.json", st)
    entry = dict(at=now_et.isoformat(timespec="minutes"), ideas=len(ask), usd=usd, summary=dec.get("summary"),
                 taken=out["taken"], waiting=out["waiting"], dropped=out["dropped"], passed=out["passed"],
                 extra=actions)
    hist = _load(_p(state) / "log.json", [])
    _save(_p(state) / "log.json", (hist + [entry])[-300:])
    if remote is not None:
        _report(bridge, remote, out, dec.get("summary"), actions, log)
    log(f"desk: {len(ask)} ideas -> took {len(out['taken'])}, waiting {len(out['waiting'])}, "
        f"dropped {len(out['dropped'])} (${float(usd or 0):.3f})")
    return out


def _report(bridge, remote, out: dict, summary, actions, log=print):
    taken, waiting, dropped = out["taken"], out["waiting"], out["dropped"]
    if not (taken or waiting or dropped or actions):
        return
    lines = []
    for t in taken:
        lines.append(f"✓ {t['symbol']}{' — needs your tap' if t.get('tap') else ''}: {t['why']}"
                     + (f" ({t['changes']})" if t.get("changes") else ""))
    for w in waiting:
        lines.append(f"… {w['symbol']} waits until {w['until']}: {w['why']}")
    for d in dropped:
        lines.append(f"✗ {d['symbol']}: {d['why']}")
    if actions:
        lines.append("Also: " + "; ".join(actions)[:400])
    tap = any(t.get("tap") for t in taken)
    title = (f"Claude's desk: took {len(taken)} of {len(taken) + len(waiting) + len(dropped)} ideas"
             + (" — some need your tap" if tap else ""))
    body = ((str(summary).strip() + "\n") if summary else "") + "\n".join(lines)
    try:
        remote.alert(title[:90], body[:1800], "DESK", "high" if tap else "normal", "orders" if taken else "market",
                     book="real", push=bool(taken), route=False)
    except Exception as e:  # noqa: BLE001
        log(f"desk: push failed ({e})")
    if taken:
        try:
            from .remote import push as _push
            _push(bridge, remote)                         # taken ideas appear in Orders at once
        except Exception:  # noqa: BLE001
            pass
