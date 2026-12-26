"""Gatekeeper in front of the alert dispatcher: a small model filters events, so the larger model runs only when a decision
may be needed. Most dispatcher runs change nothing, and this keeps their cost down.

The small model reads the events and a short picture of the account and answers one question per event: does this need a
decision now? It never decides anything about money. A yes wakes the larger model with its tools; a no leaves the event in
the inbox, where it already is.

Never filtered: tripwires Claude set itself, guard, system and buy-back events, anything with high priority, anything that
mentions a crash, a halt or a stop.

Modes (AIConfig.gate_mode): 'shadow' = both models run on every batch and both are logged, so the record shows whether a "no"
would have hidden an order; 'on' = a batch with only "no" skips the larger model; 'off'. 'auto' (default) = shadow until
AIConfig.gate_live_from, then on, but only if the shadow record has no miss (a skipped batch where the larger model made an
order or did more than set tripwires). If the small model fails, the larger one runs.
"""
from __future__ import annotations

import fcntl
import json
from datetime import datetime, timezone
from pathlib import Path

from .store import ET

LOG_KEEP = 400
URGENT_WORDS = ("crash", "shock", "halt", "circuit", "stop gapped", "stop filled", "stopped out", "no stop",
                "short ", "margin", "logged out", "offline", "failing")

SYSTEM = """You are the triage desk in front of a trading system's decision-maker (another Claude with tools that can
place orders, move stops and set alerts for a real account). You do NOT decide trades. For each event, answer
one thing: does it need the decision-maker NOW, or can it stay in the inbox?

Say decide=true when the event could change what should be done with real money today: a holding or waiting order
is directly affected (news on that stock that is new information, a big move on it, a level hit), the market moved
enough to matter for the book, a scheduled check-in where something in the book changed (a position near its stop,
a large move, new risk), or anything you are unsure about.

Say decide=false only when the event is clearly noise for this book: repeated / follow-up coverage of a story already
handled, general market commentary, a stock the owner does not hold and has no order on, small moves, a
check-in where nothing material changed since the last one.

When in doubt, decide=true. Answer ONLY JSON:
{"events":[{"i":1,"decide":true,"why":"max 15 words"}]}"""


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def bypass(ev: dict) -> bool:
    """Events that always go to the decision-maker without a triage call."""
    from .agentic import is_wire
    if is_wire(ev) or ev.get("kind") in ("guard", "system", "reentry") or ev.get("priority") == "high":
        return True
    text = (str(ev.get("title", "")) + " " + str(ev.get("body", ""))).lower()
    return any(w in text for w in URGENT_WORDS)


def mode(cfg, state, now: datetime | None = None) -> str:
    ac = getattr(cfg, "ai", None)
    m = str(getattr(ac, "gate_mode", "auto") or "auto")
    if m in ("off", "shadow", "on"):
        return m
    now = now or datetime.now(timezone.utc)
    live_from = str(getattr(ac, "gate_live_from", "") or "")
    if not live_from or now.astimezone(ET).date().isoformat() < live_from:
        return "shadow"
    return "shadow" if report(state).get("misses") else "on"


def compact_state(state) -> str:
    """A short picture of the book for triage: market, tempo, holdings with day move / P&L / stop distance."""
    state = Path(state)
    lines = []
    try:
        from . import regime
        lines.append(f"Market status: {regime.current(state) or '?'}")
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import tempo
        lines.append(f"Session tempo: {(tempo.current(state) or {}).get('level') or '?'}")
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import liveview, stream
        q = stream.read(state, max_age=900)
        lv = liveview.build(state, q, datetime.now(timezone.utc))
        for w in lv.get("watch") or []:
            if w["symbol"] in ("SPY", "QQQ", "VIX") and w.get("chg") is not None:
                lines.append(f"{w['symbol']} {w['last']} ({w['chg']:+.1%} today)")
        for r in (lv.get("positions") or [])[:14]:
            bits = [f"{r['symbol'] if r['secType'] == 'STK' else r['key']} x{r['qty']:g}"]
            if r.get("chg") is not None:
                bits.append(f"today {r['chg']:+.1%}")
            if r.get("openPct") is not None:
                bits.append(f"since buy {r['openPct']:+.1%}")
            if r.get("stop") and r.get("last"):
                bits.append(f"stop {(r['last'] - r['stop']) / r['last']:.1%} below")
            elif r["secType"] == "STK":
                bits.append("NO STOP")
            lines.append("Holding: " + ", ".join(bits))
    except Exception:  # noqa: BLE001
        pass
    try:
        from .store import Store
        st = Store(state / "ibkr.db")
        n = sum(1 for p in st.list(statuses=("proposed", "submitted"), limit=200)
                if (p.get("intent") or {}).get("account") == "live")
        lines.append(f"Live orders waiting or working: {n}")
    except Exception:  # noqa: BLE001
        pass
    return "\n".join(lines)


def screen(cfg, batch: list[dict], post=None) -> tuple[list[dict] | None, float]:
    """The small model's verdict per event (1-based i) -> ([{i, decide, why}], usd). None instead of the list = it failed."""
    from . import ai
    ev_lines = "\n".join(f"{i}. [{e.get('kind')}] {e.get('title')} — {str(e.get('body') or '')[:400]}"
                         for i, e in enumerate(batch, 1))
    user = (f"BOOK NOW (New York {datetime.now(ET):%H:%M}):\n{compact_state(cfg.state_path)}\n\nEVENTS:\n{ev_lines}")
    try:
        r = ai.call(cfg, "gate", cfg.ai.fast_model, SYSTEM, user, max_tokens=600, post=post)
        out = (ai.parse_json(r.get("text") or "", dict) or {}).get("events") or []
    except Exception:  # noqa: BLE001
        return None, 0.0
    usd = float(r.get("usd") or 0)
    by = {int(x["i"]): x for x in out if isinstance(x, dict) and str(x.get("i", "")).isdigit()}
    if not by:
        return None, usd
    return [dict(i=i, decide=bool(by.get(i, {}).get("decide", True)), why=str(by.get(i, {}).get("why") or "")[:120])
            for i in range(1, len(batch) + 1)], usd


def all_skip(verdicts: list[dict] | None) -> bool:
    return bool(verdicts) and not any(v["decide"] for v in verdicts)


def record(state, entry: dict):
    p = Path(state) / "agentic" / "gate.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.parent / "gate.lock", "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            rows = _load(p, [])
            rows.append({**entry, "at": datetime.now(ET).isoformat(timespec="minutes")})
            p.write_text(json.dumps(rows[-LOG_KEEP:], default=str))
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def report(state) -> dict:
    """Shadow record: the batches that would have been skipped, and those where the larger model acted (a miss)."""
    rows = _load(Path(state) / "agentic" / "gate.json", [])
    shadow = [r for r in rows if r.get("mode") == "shadow" and r.get("skip") is not None]
    would_skip = [r for r in shadow if r.get("skip")]
    misses = [r for r in would_skip if r.get("made") or r.get("realActions")]
    saved = round(sum(float(r.get("sonnetUsd") or 0) for r in would_skip if r not in misses), 2)
    live_skipped = [r for r in rows if r.get("mode") == "on" and r.get("skip")]
    return dict(batches=len(shadow), wouldSkip=len(would_skip), misses=len(misses),
                missList=[dict(at=r.get("at"), events=r.get("events"), actions=r.get("realActions"))
                          for r in misses][-10:],
                shadowSavedUsd=saved, liveSkipped=len(live_skipped),
                gateUsd=round(sum(float(r.get("gateUsd") or 0) for r in rows), 3),
                line=(f"Gatekeeper: {len(would_skip)} of {len(shadow)} shadow batches would have skipped Sonnet "
                      f"(${saved} saved), {len(misses)} of those had a real action"
                      + (f"; live: {len(live_skipped)} skipped" if live_skipped else "")))
