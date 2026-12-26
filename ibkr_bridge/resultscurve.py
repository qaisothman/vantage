"""Results chart: the real-money result as a line against SPY.

Real money only. Day by day since the first real fill: cumulative realized P&L of the system's trades, of the
owner's own trades (through Claude + in the IBKR app), the two together, and what the same money would have
made in SPY (SPY's change since the start x the account's net liq). Open P&L is added on the last point so the
line ends where the account is today.
-> bridge_docs 'results' {points[{d, system, yours, total, spy}], start, netLiq, open{system, yours}, line}.

The numbers come from the P&L book (pnlbook: every real fill, average cost, who bought), so they match the P&L
page. SPY's last point: corrisk's close cache is written once a day, usually before the open, so its bar of
today is not the day's close. spy_closes() never uses that bar; it adds today's close after the bell (one
fetch, cached) or the live IBKR price while the market trades.
"""
from __future__ import annotations

import json
import time as _time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .store import ET

LIVE_QUOTE_MAX_S = 180          # a stream quote older than this is not "now"


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def _m(x):
    return f"{'+' if x >= 0 else '−'}${abs(x):,.0f}"


def curve(daily: list[dict], open_by: dict, spy: dict[str, float], net_liq: float | None, today: date,
          yard: dict | None = None) -> dict:
    """Pure. daily = pnlbook 'daily' rows {d, system, asked, app, ...}; open_by = pnlbook open.by
    {system, asked, app}; spy = SPY closes by ISO day; yard = yardstick.build (SPY at your exposure, optional)."""
    rows = sorted((r for r in daily or [] if r.get("d") and r["d"] <= today.isoformat()), key=lambda r: r["d"])
    if not rows:
        return dict(points=[], line="No real trades yet")
    start = rows[0]["d"]
    spy_days = sorted(k for k in spy if k >= start and spy.get(k))
    base = spy[spy_days[0]] if spy_days else None
    pts, s_cum, y_cum, last_spy = [], 0.0, 0.0, None
    by_day = {r["d"]: r for r in rows}
    d = date.fromisoformat(start)
    while d <= today:
        k = d.isoformat()
        r = by_day.get(k)
        if r:
            s_cum += float(r.get("system") or 0.0)
            y_cum += float(r.get("asked") or 0.0) + float(r.get("app") or 0.0)
        if spy.get(k):
            last_spy = spy[k]
        if d.weekday() < 5:
            sp = round((last_spy / base - 1) * net_liq, 2) if (base and last_spy and net_liq) else None
            pt = dict(d=k, system=round(s_cum, 2), yours=round(y_cum, 2), total=round(s_cum + y_cum, 2), spy=sp)
            if yard and yard.get("byDay"):
                mk = [v for dd, v in yard["byDay"].items() if dd <= k]
                pt["market"] = round(mk[-1], 2) if mk else 0.0
            pts.append(pt)
        d += timedelta(days=1)
    ob = open_by or {}
    open_s = round(float(ob.get("system") or 0.0), 2)
    open_y = round(float(ob.get("asked") or 0.0) + float(ob.get("app") or 0.0), 2)
    if pts:
        last = pts[-1]
        last.update(system=round(last["system"] + open_s, 2), yours=round(last["yours"] + open_y, 2),
                    total=round(last["total"] + open_s + open_y, 2), withOpen=True)
    end = pts[-1] if pts else {}
    d0 = date.fromisoformat(start)
    line = f"Since {d0.strftime('%-d %b')}: you + system {_m(end.get('total', 0))}"
    if end.get("spy") is not None:
        diff = end["total"] - end["spy"]
        line += f" · SPY would be {_m(end['spy'])} · {'ahead' if diff >= 0 else 'behind'} by {_m(abs(diff))[1:]}"
    out = dict(start=start, points=pts, open=dict(system=open_s, yours=open_y), netLiq=net_liq, line=line)
    if yard and yard.get("byDay") and end:
        from .yardstick import compare
        cmp_ = compare(end.get("total"), yard, net_liq)
        if cmp_:
            out["exposure"] = dict(cmp_, weeks=yard.get("weeks") or [], gaps=yard.get("gaps") or [],
                                   method=yard.get("method"))
    return out


CLOSE_SETTLE_MIN = 20           # Yahoo's daily bar is the final close only some minutes after the bell
FETCH_RETRY_MIN = 30            # a failed / empty fetch is tried again at most this often


def _after_close(now: datetime, settle_min: int = 0) -> bool:
    et = now.astimezone(ET)
    from .mcal import close_time, is_trading_day
    if not is_trading_day(et.date()):
        return False
    ct = close_time(et.date())
    if ct is None:
        return False
    return et >= datetime.combine(et.date(), ct, tzinfo=et.tzinfo) + timedelta(minutes=settle_min)


def _live_spy(state: Path, now: datetime) -> float | None:
    """SPY's live IBKR price while the regular session runs (stream quotes.json, fresh only)."""
    from .mcal import regular
    if not regular(now):
        return None
    qf = state / "stream" / "quotes.json"
    try:
        if _time.time() - qf.stat().st_mtime > LIVE_QUOTE_MAX_S:
            return None
    except OSError:
        return None
    q = ((_load(qf, {}) or {}).get("quotes") or {}).get("SPY") or {}
    try:
        v = float(q.get("last") or 0)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def spy_closes(state, now: datetime, fetch=None, allow_fetch: bool = True) -> dict[str, float]:
    """SPY closes by day with TODAY right. Today's bar from corrisk's daily cache is never used (the file is
    rewritten whenever another symbol is fetched, so its time says nothing about SPY's bar). After the bell + 20 min
    today's close is fetched once and cached in .state/results/spy_close.json (a failed try waits 30 min); during
    the session the live IBKR price stands in. allow_fetch=False (the stream's widget build) never downloads."""
    state = Path(state)
    today = now.astimezone(ET).date()
    k = today.isoformat()
    series: dict[str, float] = {}
    try:
        if allow_fetch:
            from .corrisk import closes as _closes
            series = dict((_closes(state, ["SPY"], today) or {}).get("SPY") or {})
        else:                                   # the stream: cached files only, never the network
            from .pnlbook import _local_closes
            series = dict(_local_closes(state).get("SPY") or {})
    except Exception:  # noqa: BLE001
        series = {}
    series.pop(k, None)
    if _after_close(now):
        cp = state / "results" / "spy_close.json"
        c = _load(cp, {})
        if c.get("d") == k and c.get("close"):
            series[k] = float(c["close"])
            return series
        tried = c.get("triedAt") if c.get("d") == k else None
        recent = False
        if tried:
            try:
                recent = (now - datetime.fromisoformat(tried)).total_seconds() < FETCH_RETRY_MIN * 60
            except (TypeError, ValueError):
                recent = False
        if not allow_fetch or recent or not _after_close(now, CLOSE_SETTLE_MIN):
            return series
        try:
            if fetch is None:
                from .corrisk import _fetch as fetch
            v = ((fetch(["SPY"]) or {}).get("SPY") or {}).get(k)
        except Exception:  # noqa: BLE001
            v = None
        rec = dict(d=k, close=float(v), at=now.isoformat(timespec="seconds")) if v else \
            dict(d=k, triedAt=now.isoformat(timespec="seconds"))
        if v:
            series[k] = float(v)
        try:
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_text(json.dumps(rec))
        except OSError:
            pass
        return series
    live = _live_spy(state, now)
    if live:
        series[k] = live
    return series


def build(state, store=None, now: datetime | None = None) -> dict:
    state = Path(state)
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(ET).date()
    from .pnlbook import build_from_state
    pnl = build_from_state(state, store, now)
    spy = spy_closes(state, now)
    nl = None
    snap = _load(state / "ibkr_live_snapshot.json", {})
    try:
        nl = float((snap.get("account") or {}).get("net_liq") or 0) or None
    except (TypeError, ValueError):
        nl = None
    yard = None
    try:                                     # SPY at your exposure (yardstick.py)
        from . import yardstick
        x = yardstick.inputs(state, spy, today)
        yard = yardstick.build(x["fills"], x["snapshot"], x["closes"], spy, today, x["betas"])
    except Exception as e:  # noqa: BLE001
        print(f"yardstick skipped: {e}")
    doc = curve(pnl.get("daily") or [], (pnl.get("open") or {}).get("by") or {}, spy, nl, today, yard)
    doc["at"] = now.isoformat(timespec="seconds")
    doc["source"] = "pnl book"
    return doc


def publish(state, store, remote, now=None) -> dict:
    doc = build(state, store, now)
    try:
        remote.publish("results", doc)
    except Exception as e:  # noqa: BLE001
        print(f"results doc: {e}")
    return doc
