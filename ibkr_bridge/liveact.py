"""Lock Screen Live Activities for followed trades: P&L, distance to stop and target, Sell now.

The app starts an Activity for a held position (Live portfolio -> "Follow on Lock Screen") and stores its push
token in live_activity_tokens. The stream process (stream.py) calls `tick` after each live-portfolio build:
about once a minute (every 20 s when a followed trade is within 1% of its stop) it sends the content state of
every followed trade to the Supabase edge function 'live-activity', which pushes it to the Lock Screen through
APNs. A position that is gone gets an 'end' event (the Activity shows the final P&L for an hour, then
disappears).
"""
from __future__ import annotations

import json
import time as _time
import urllib.request

TOKENS_EVERY_S = 120
SEND_EVERY_S = 60
SEND_NEAR_S = 20
_cache = dict(tokens=[], at=0.0, sent=0.0)


def content(row: dict, target: float | None = None) -> dict:
    """One followed position -> the Activity's ContentState (must match TradeActivityAttributes.ContentState). (pure)"""
    last, avg, stop = row.get("last"), row.get("avg"), row.get("stop")
    dist = (last - stop) / last if last and stop else None
    tdist = (target - last) / last if last and target else None
    return dict(last=float(last or 0), avg=float(avg or 0), qty=float(row.get("qty") or 0),
                pnl=float(row.get("openPnl") or 0), pnlPct=float(row.get("openPct") or 0),
                dayPnl=float(row.get("dayPnl") or 0), stop=float(stop) if stop else None,
                stopDist=round(dist, 4) if dist is not None else None, target=float(target) if target else None,
                targetDist=round(tdist, 4) if tdist is not None else None, updatedAt=_time.time(),
                armedUntil=0.0, note=None)


def states(doc: dict, followed: list[str], targets: dict | None = None) -> tuple[dict, list[str]]:
    """-> ({key: content}, [keys no longer held]). (pure)"""
    by = {str(r.get("key") or r.get("symbol")).upper(): r for r in doc.get("positions") or []}
    out, ended = {}, []
    for k in followed:
        r = by.get(k.upper())
        if r and r.get("last"):
            out[k.upper()] = content(r, (targets or {}).get(k.upper()))
        elif not r:
            ended.append(k.upper())
    return out, ended


def _targets(state) -> dict:
    """First target per symbol from the latest trade check (best effort)."""
    out = {}
    try:
        from .tradecheck import load_all
        for c in load_all(state):
            t = ((c.get("plan") or {}).get("targets") or [None])[0]
            if t:
                out[str(c.get("symbol")).upper()] = float(t)
    except Exception:  # noqa: BLE001
        pass
    return out


def tick(state, remote, doc: dict, log=print, post=None) -> dict | None:
    """Called by the stream after every live-portfolio build; sends at most once a minute. Never raises."""
    try:
        now = _time.time()
        if now - _cache["at"] >= TOKENS_EVERY_S:
            _cache["tokens"] = remote._rpc("bridge_live_activity_tokens", {"p_secret": remote.secret}) or []
            _cache["at"] = now
        toks = _cache["tokens"]
        if not toks:
            return None
        followed = sorted({str(t.get("symbol") or "").upper() for t in toks if t.get("symbol")})
        st, ended = states(doc, followed, _targets(state))
        near = any((s.get("stopDist") is not None and s["stopDist"] < 0.01) for s in st.values())
        if now - _cache["sent"] < (SEND_NEAR_S if near else SEND_EVERY_S) and not ended:
            return None
        _cache["sent"] = now
        body = dict(secret=remote.secret, states=st, ended=ended)
        if post is not None:
            return post(body)
        req = urllib.request.Request(f"{remote.url}/functions/v1/live-activity", data=json.dumps(body).encode(),
                                     method="POST", headers={"apikey": remote.key, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            res = json.loads(r.read().decode() or "{}")
        if ended:
            _cache["at"] = 0.0                              # re-read tokens next time (ended ones are dropped)
        return res
    except Exception as e:  # noqa: BLE001
        log(f"liveact: {e}")
        return None
