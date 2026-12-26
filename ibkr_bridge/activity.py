"""What the system did with the owner's money.

One feed of REAL-money events, newest first, grouped by New York day:
  • every fill in a real account (journal/fills.json — the owner's own IBKR-app trades too), with who sent it
    (you / autopilot rule + Claude's check / Claude decided) and why (the order's rationale), $ moved and
    realized P&L
  • stops the system raised (events 'stop_raised') with the dollars they locked in
  • Claude refusing an automatic order ('claude_no') and IBKR rejecting one ('error')
-> bridge_docs 'activity' (remote.publish_docs every 5 min) -> the app's Today "What happened" + Activity page.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .store import ET

DAYS = 7
MAX_ITEMS = 160


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def _f(x, d=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def _ts(s) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00").replace(" ", "T"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def who_from(text: str | None) -> str:
    """Plain words for who sent an order, from the 'approved' event detail."""
    t = str(text or "")
    low = t.lower()
    if "owner" in low or "app_approve" in low:
        if "chat" in low:
            return "You (in chat with Claude)"
        if "sell now" in low:
            return "You (Sell now)"
        return "You (your tap)"
    if "kill" in low:
        return "Kill switch"
    m = re.search(r"standing approval \(([^)]+)\)", t)
    rule = m.group(1) if m else None
    if "decided by claude" in low:
        return "Claude decided · autopilot sent it"
    if rule:
        names = {"exits": "exits & stops", "claude": "Claude's OK", "ladders": "ladder you approved"}
        base = f"Autopilot ({names.get(rule, rule)})"
        return base + (" · Claude checked" if "checked by claude" in low else "")
    if "claude" in low:
        return "Claude"
    return "The system"


def _short(text: str | None, n: int = 160) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if not s:
        return ""
    cut = re.split(r"(?<=[.!?])\s", s, maxsplit=1)[0]
    return (cut if len(cut) <= n else cut[: n - 1].rstrip() + "…")


def _proposals(store) -> dict:
    out = {}
    if store is None:
        return out
    try:
        rows = store.db.execute(
            "SELECT p.id, p.intent, (SELECT e.detail FROM events e WHERE e.proposal_id = p.id AND e.kind IN "
            "('approved') ORDER BY e.rowid DESC LIMIT 1) FROM proposals p "
            "WHERE p.created_at >= datetime('now', ?)", (f"-{DAYS + 30} days",)).fetchall()
    except Exception:  # noqa: BLE001
        return out
    for pid, intent, appr in rows:
        try:
            it = json.loads(intent or "{}")
        except Exception:  # noqa: BLE001
            it = {}
        out[str(pid)] = (it, appr)
    return out


def build(state, store=None, now: datetime | None = None) -> dict:
    state = Path(state)
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=DAYS)
    props = _proposals(store)
    items: list[dict] = []

    fills = _load(state / "journal" / "fills.json", {})
    for f in (fills.values() if isinstance(fills, dict) else fills):
        if f.get("book") == "paper":
            continue
        t = _ts(f.get("t"))
        if not t or t < since:
            continue
        sym, side = str(f.get("sym") or "").upper(), f.get("side")
        qty, px, mult = _f(f.get("qty")), _f(f.get("px")), _f(f.get("mult"), 1.0) or 1.0
        opt = f.get("sec") == "OPT"
        what = sym if not opt else f"{sym} {f.get('exp')} {_f(f.get('k')):g}{str(f.get('right') or '')[:1]}"
        ref = str(f.get("ref") or "")
        it, appr = props.get(ref, ({}, None))
        stop_hit = str(f.get("otype") or "").startswith("STP") or str(f.get("otype") or "") == "TRAIL"
        if ref and it:
            who = who_from(appr)
            why = _short(it.get("rationale"))
            strat = (it.get("meta") or {}).get("strategy")
            if stop_hit:                      # the stop sold — not whoever sent the buy it was attached to
                who = "IBKR stop"
                why = (_short(it.get("rationale")) if it.get("type") == "stock_stop"
                       else "the stop that went in with the buy")
        else:
            who, why, strat = ("IBKR stop" if stop_hit else "You (IBKR app)"), "", None
        buy = side == "BOT"
        usd = round(qty * px * mult, 2)
        title = (("Bought " if buy else ("Stop sold " if stop_hit else "Sold ")) +
                 f"{qty:g} {what} @ {px:,.2f}")
        realized = _f(f.get("realized")) if not buy and abs(_f(f.get("realized"))) < 1e9 else None
        items.append(dict(at=t.isoformat(timespec="seconds"), symbol=sym,
                          kind="buy" if buy else ("stop" if stop_hit else "sell"),
                          title=title, who=who,
                          why=why, usd=-usd if buy else usd, pnl=round(realized, 2) if realized else None,
                          strategy=strat, comm=round(_f(f.get("comm")), 2)))

    if store is not None:
        try:
            rows = store.db.execute(
                "SELECT e.ts, e.kind, e.detail, p.intent FROM events e JOIN proposals p ON p.id = e.proposal_id "
                "WHERE e.kind IN ('stop_raised', 'claude_no', 'error') AND e.ts >= ?", (since.isoformat(),)).fetchall()
        except Exception:  # noqa: BLE001
            rows = []
        for ts, kind, detail, intent in rows:
            try:
                it = json.loads(intent or "{}")
            except Exception:  # noqa: BLE001
                it = {}
            if it.get("account") != "live":
                continue
            sym = str(it.get("symbol") or "").upper()
            try:
                det = json.loads(detail) if detail and str(detail)[:1] in "{[" else {"text": detail}
            except Exception:  # noqa: BLE001
                det = {"text": detail}
            t = _ts(ts)
            if not t:
                continue
            if kind == "stop_raised":
                fr, to, q = _f(det.get("from")), _f(det.get("to")), _f(it.get("qty"))
                if to <= fr:
                    continue
                by = str(det.get("by") or "system")
                items.append(dict(at=t.isoformat(timespec="seconds"), symbol=sym, kind="raise",
                                  title=f"Stop raised {sym} {fr:,.2f} → {to:,.2f}",
                                  who=("You" if "owner" in by.lower() else "Claude" if "claude" in by.lower()
                                       else "The system"),
                                  why=_short(det.get("why")), usd=None,
                                  locked=round((to - fr) * q, 2) if q else None))
            elif kind == "claude_no":
                items.append(dict(at=t.isoformat(timespec="seconds"), symbol=sym, kind="no",
                                  title=f"Claude stopped an automatic order on {sym}", who="Claude",
                                  why=_short(det.get("text") if isinstance(det, dict) else detail, 220), usd=None))
            elif kind == "error":
                txt = str(det.get("text") if isinstance(det, dict) else detail)
                items.append(dict(at=t.isoformat(timespec="seconds"), symbol=sym, kind="error",
                                  title=f"IBKR refused an order on {sym}", who="IBKR",
                                  why=_short(txt.replace("IBKR rejected: ", ""), 200), usd=None))

    items.sort(key=lambda x: x["at"], reverse=True)
    items = items[:MAX_ITEMS]
    days: dict[str, dict] = {}
    for x in items:
        d = _ts(x["at"]).astimezone(ET).date().isoformat()
        g = days.setdefault(d, dict(day=d, bought=0.0, sold=0.0, realized=0.0, fills=0, raises=0, items=[]))
        g["items"].append(x)
        if x["kind"] == "buy":
            g["bought"] += -_f(x.get("usd"))
            g["fills"] += 1
        elif x["kind"] in ("sell", "stop"):
            g["sold"] += _f(x.get("usd"))
            g["realized"] += _f(x.get("pnl"))
            g["fills"] += 1
        elif x["kind"] == "raise":
            g["raises"] += 1
    out = []
    for d in sorted(days, reverse=True):
        g = days[d]
        for k in ("bought", "sold", "realized"):
            g[k] = round(g[k], 2)
        parts = []
        if g["bought"]:
            parts.append(f"bought ${g['bought']:,.0f}")
        if g["sold"]:
            parts.append(f"sold ${g['sold']:,.0f}")
        if g["realized"]:
            parts.append(f"realized {'+' if g['realized'] >= 0 else '−'}${abs(g['realized']):,.0f}")
        if g["raises"]:
            parts.append(f"{g['raises']} stop{'s' if g['raises'] != 1 else ''} raised")
        g["summary"] = " · ".join(parts) or "nothing traded"
        out.append(g)
    return dict(at=now.isoformat(timespec="seconds"), days=out)


def publish(state, store, remote, now=None) -> dict:
    doc = build(state, store, now)
    try:
        remote.publish("activity", doc)
    except Exception as e:  # noqa: BLE001
        print(f"activity doc: {e}")
    return doc
