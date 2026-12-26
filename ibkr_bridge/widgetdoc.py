"""What the Lock Screen widget says: does the owner need to do something?

The document 'widget' carries `action`, the one thing for the owner, by priority:
  1. something only the owner can do: the IBKR login, a system problem that needs them       red
  2. real orders that wait for the owner's tap ("3 orders need you · MSFT KO")                orange
  3. a holding within NEAR_STOP of its stop ("MSFT 0.9% above its stop")                      orange
  4. nothing: "All set"                                                                       green
and with it the market session, the day's P&L and the real results of the last 30 days. action.link says where a tap goes in
the app: login, system, orders or today.
"""
from __future__ import annotations

import json
from datetime import datetime, time, timedelta
from pathlib import Path

from .store import ET

NEAR_STOP = 0.02
OWNER_KEYS = ("gateway",)                    # system problems only the owner can fix
OWNER_WORDS = ("approve", "log in", "login", "your phone", "permission")


def _load(p, default):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return default


def session_line(now: datetime) -> dict:
    """{open, label, opensAt}: 'Open' / 'Closed until Mon 09:30 ET'. (pure on mcal)"""
    from . import mcal
    et = now.astimezone(ET)
    if mcal.regular(et):
        return dict(open=True, label="Market open", opensAt=None)
    d = et.date()
    if not (mcal.is_trading_day(d) and et.time() < time(9, 30)):
        d = mcal.next_trading_day(d)
    opens = datetime.combine(d, time(9, 30), tzinfo=ET)
    pre = mcal.is_trading_day(et.date()) and time(4, 0) <= et.time() < time(9, 30)
    after = mcal.is_trading_day(et.date()) and et.time() >= time(16, 0) and et.time() < time(20, 0)
    label = "Pre-market" if pre else "After hours" if after else f"Closed until {opens.strftime('%a')}"
    return dict(open=False, label=label, opensAt=opens.isoformat())


def action(problems: list[dict], waiting: list[dict], near: list[dict], sess: dict) -> dict:
    """The one thing for the owner. (pure)"""
    by_owner = [p for p in problems if p.get("key") in OWNER_KEYS or any(w in str(p.get("what", "")).lower() for w in OWNER_WORDS)]
    if by_owner:
        p = by_owner[0]
        if p.get("key") == "gateway":
            # the owner can log in from the app any time: the button restarts the gateway, IBKR asks their phone
            return dict(title="IBKR is logged out", tone="red", link="login",
                        detail="Tap Log in — IBKR Key on your phone asks you to approve")
        return dict(title="The system needs you", detail=str(p.get("what"))[:80], tone="red", link="system")
    if waiting:
        syms = []
        for w in waiting:
            if w["symbol"] not in syms:
                syms.append(w["symbol"])
        n = len(waiting)
        return dict(title=f"{n} order{'s' if n != 1 else ''} need{'s' if n == 1 else ''} you",
                    detail=" ".join(syms[:4]), tone="orange", link="orders")
    if near:
        x = near[0]
        return dict(title=f"{x['symbol']} {x['dist'] * 100:.1f}% above its stop",
                    detail=f"stop {x['stop']:g} · now {x['last']:g}", tone="orange", link="today")
    return dict(title="All set", detail="Nothing needs you" + ("" if sess.get("open") else f" · {sess['label'].lower()}"),
                tone="green", link="today")


def results(daily: list[dict], since: str, spy_pct: float | None = None, net_liq: float | None = None) -> dict:
    """Real-money results since `since` (YYYY-MM-DD): the system's trades vs the owner's own (through Claude + in the
    IBKR app), and SPY over the same days. Pure on the P&L book's daily rows (pnlbook 'daily': realized by who
    bought, closed trades n / wins by who opened), so it agrees with the P&L page."""
    rows = [r for r in daily or [] if str(r.get("d") or "") >= since]

    def part(owners):
        pnl = sum(float(r.get(o) or 0.0) for r in rows for o in owners)
        n = sum(int((r.get("n") or {}).get(o) or 0) for r in rows for o in owners)
        wins = sum(int((r.get("wins") or {}).get(o) or 0) for r in rows for o in owners)
        if not n and abs(pnl) < 0.005:
            return None
        return dict(n=n, wins=wins, pnl=round(pnl, 2))
    sysr, own = part(("system",)), part(("asked", "app"))
    tot = (sysr or {}).get("pnl", 0) + (own or {}).get("pnl", 0)
    line = None
    if sysr or own:
        bits = []
        if sysr:
            bits.append(f"system {'+' if sysr['pnl'] >= 0 else '−'}${abs(sysr['pnl']):,.0f}")
        if own:
            bits.append(f"yours {'+' if own['pnl'] >= 0 else '−'}${abs(own['pnl']):,.0f}")
        line = " · ".join(bits)
        if spy_pct is not None and net_liq:
            line += f" · SPY {spy_pct * 100:+.1f}% (≈ ${spy_pct * net_liq:+,.0f} on your account)"
    return dict(since=since, system=sysr, own=own, total=round(tot, 2), spyPct=spy_pct, line=line)


def _results(state: Path, store, now: datetime, net_liq: float | None) -> dict | None:
    try:
        from .pnlbook import build_from_state
        pnl = build_from_state(state, store, now)
        since = (now.astimezone(ET).date() - timedelta(days=30)).isoformat()
        spy = None
        try:
            from .resultscurve import spy_closes
            c = spy_closes(state, now, allow_fetch=False)    # built inside the stream: never a download here
            pts = [v for k, v in sorted(c.items()) if k >= since and v]
            if len(pts) >= 2:
                spy = round(pts[-1] / pts[0] - 1, 4)
        except Exception:  # noqa: BLE001
            pass
        return results(pnl.get("daily") or [], since, spy, net_liq)
    except Exception:  # noqa: BLE001
        return None


def build(state, store=None, now: datetime | None = None, quotes: dict | None = None) -> dict:
    from datetime import timezone
    now = now or datetime.now(timezone.utc)
    state = Path(state)
    sess = session_line(now)
    # live portfolio (positions with their resting stops)
    if quotes is None:
        quotes = (_load(state / "stream" / "quotes.json", {}) or {}).get("quotes") or {}
    try:
        from .liveview import build as lv
        port = lv(state, quotes, now)
    except Exception:  # noqa: BLE001
        port = {}
    near = []
    for p in port.get("positions") or []:
        if p.get("secType") == "OPT" or not p.get("stop") or not p.get("last"):
            continue
        d = (p["last"] - p["stop"]) / p["last"]
        if 0 <= d <= NEAR_STOP:
            near.append(dict(symbol=p["symbol"], dist=round(d, 4), stop=p["stop"], last=p["last"], qty=p.get("qty")))
    near.sort(key=lambda x: x["dist"])
    # real orders waiting for the owner's tap
    waiting = []
    if store is not None:
        for r in store.list(("proposed",), limit=200):
            it = r.get("intent") or {}
            meta = it.get("meta") or {}
            if it.get("account") != "live" or meta.get("desk_pending"):
                continue
            exp = r.get("expires_at")
            if exp:
                try:
                    if datetime.fromisoformat(str(exp)) < now:
                        continue
                except ValueError:
                    pass
            waiting.append(dict(symbol=str(it.get("symbol") or r.get("symbol") or "").upper()))
    problems = (_load(state / "jobhealth" / "doc.json", {}) or {}).get("problems") or []
    try:
        from .regime import load as rload
        reg = rload(state) or {}
    except Exception:  # noqa: BLE001
        reg = {}
    return dict(asOf=now.isoformat(timespec="seconds"), action=action(problems, waiting, near, sess),
                session=sess, state=reg.get("state"), near=near[:3], waiting=len(waiting),
                dayPnl=port.get("dayPnl"), netLiq=port.get("netLiq"),
                results=_results(state, store, now, port.get("netLiq")),
                otherProblems=[p.get("what") for p in problems][:3])


def publish(state, store, remote, now: datetime | None = None) -> dict | None:
    try:
        d = build(state, store, now)
        if remote is not None:
            remote.publish("widget", d)
        return d
    except Exception:  # noqa: BLE001
        return None
