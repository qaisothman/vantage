"""Live prices from IBKR, streamed.

Its own process (docker service `stream`, `python -m ibkr_bridge stream`), read-only, client id 39 on the
live gateway (needs the US equity + options streaming subscription). It holds one market-data line per
symbol:
  always   SPY QQQ IWM + VIX, VIX3M (CBOE indexes) + S&P / Nasdaq front-month futures as ES=F / NQ=F (CME,
           real-time, ~23 h a day: the tempo meter reads the night from them; the front month is re-resolved
           every New York day so the roll is followed)
  plus     every real position, every live order waiting or working, names with a tripwire, an alert or an open
           plan, the owner's watchlist; refreshed every 60 s, max MAX_LINES (IBKR's default is ~100 lines)
Every TICK_S seconds -> .state/stream/quotes.json {ts, quotes: {SYM: {last, bid, ask, prevClose, high, low,
at, src}}} (atomic write). ai.quotes() prefers these quotes while the file is < STALE_S old (crash checks, guard,
alerts, Claude's tools, order pricing); Yahoo is the fallback for symbols that are not streamed or when the
stream is down. The same process publishes the app's live portfolio and reports every position change.
A frozen feed (no new tick for 120 s in regular hours) or a gateway drop -> reconnect with backoff; docker
restarts the process if it dies. jobhealth flags a stale stream in market hours.
"""
from __future__ import annotations

import json
import os
import time as _time
from datetime import datetime, timezone
from pathlib import Path

from .config import home
from .store import ET

CLIENT_ID = 39
TICK_S = 2.0
REFRESH_S = 60.0
STALE_S = 20.0
MAX_LINES = 60
ALWAYS = ["SPY", "QQQ", "IWM", "VIX", "VIX3M"]
INDEXES = {"VIX", "VIX3M", "VIX9D", "SPX"}
ALIAS = {"^VIX": "VIX", "^VIX3M": "VIX3M", "^VIX9D": "VIX9D", "^GSPC": "SPX"}
FUTS = {"ES=F": ("ES", "CME"), "NQ=F": ("NQ", "CME")}


_WIDGET = {"at": 0.0}


def fut_contract(ib, key: str):
    """The current front month (IBKR's continuous-future resolution) as a tradable Future contract."""
    from ib_async import ContFuture, Future
    root, ex = FUTS[key]
    cf = ib.qualifyContracts(ContFuture(root, ex))
    if not cf:
        return None
    f = Future(conId=cf[0].conId, exchange=ex)
    ib.qualifyContracts(f)
    return f


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def _write(p: Path, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, default=str))
    os.replace(tmp, p)


def default_state() -> Path:
    return home()


def read(state: Path | None = None, max_age: float = STALE_S) -> dict:
    """Fresh streamed quotes {SYM: {...}} — {} when the stream is down or stale."""
    d = _load(Path(state or default_state()) / "stream" / "quotes.json", {})
    try:
        if _time.time() - float(d.get("ts") or 0) > max_age:
            return {}
    except (TypeError, ValueError):
        return {}
    return d.get("quotes") or {}


DESK_ACTIVE = ("open", "working", "ordered", "proposing", "armed")   # swingdesk.ACTIVE, most urgent first


def symbols(state: Path, store=None, cap: int = MAX_LINES) -> list[str]:
    out = list(ALWAYS)
    snap = _load(state / "ibkr_live_snapshot.json", {})
    for p in snap.get("all_positions") or (snap.get("account") or {}).get("positions") or []:
        if str(p.get("sec_type") or "STK") == "STK" and float(p.get("qty") or 0):
            out.append(str(p["symbol"]).upper())
    from . import todaypnl
    out += [k[2] for k in todaypnl.traded(state) if k[1] == "STK"]      # sold today: its last close is still needed
    if store is not None:
        try:
            for p in store.list(statuses=("proposed", "approved", "submitted"), limit=300):
                it = p["intent"]
                if it.get("account") == "live" and it.get("symbol"):
                    out.append(str(it["symbol"]).upper())
        except Exception:  # noqa: BLE001
            pass
    try:                                   # symbols Claude left tripwires on (tripwires.py)
        out += [str(t.get("symbol", "")).upper() for t in _load(state / "tripwires.json", [])
                if t.get("status") == "armed" and t.get("symbol") not in (None, "ACCOUNT", "TIME")]
    except Exception:  # noqa: BLE001
        pass
    try:                                   # price alerts (a plan's own ticker first in line for live prices)
        al = [x for x in _load(state / "alerts.json", []) if x.get("status") == "active"]
        for x in sorted(al, key=lambda x: not x.get("then")):
            out += [str(x.get("symbol", "")).upper(), str((x.get("then") or {}).get("symbol") or "").upper()]
    except Exception:  # noqa: BLE001
        pass
    try:                                   # the swing desk's open plans: their triggers and the close
        d = _load(state / "swingdesk" / "plans.json", {})    # check read the live price (a name off the stream
        ps = [p for p in ((d or {}).get("plans") or {}).values()            # costs Yahoo calls inside protect)
              if p.get("status") in DESK_ACTIVE and p.get("symbol")]
        for p in sorted(ps, key=lambda p: (DESK_ACTIVE.index(p["status"]), str(p.get("createdAt") or ""))):
            out.append(str(p["symbol"]).upper())
    except Exception:  # noqa: BLE001
        pass
    wl = _load(state / "watchlist.json", [])
    out += [str(s).upper() for s in (wl if isinstance(wl, list) else [])]
    seen, res = set(), []
    for s in out:
        if s and s not in seen and s.replace(".", "").replace("-", "").isalnum():
            seen.add(s)
            res.append(s)
    return res[:cap]


def contract(sym: str):
    from ib_async import Index, Stock
    if sym in INDEXES:
        return Index(sym, "CBOE", "USD")
    return Stock(sym.replace("-", " "), "SMART", "USD")


def _num(x):
    try:
        x = float(x)
        return x if x == x and x not in (float("inf"), float("-inf")) and x > 0 else None
    except (TypeError, ValueError):
        return None


def snapshot(tickers: dict, now: datetime) -> dict:
    at = now.astimezone(ET).strftime("%Y-%m-%d %H:%M:%S")
    q = {}
    for s, t in tickers.items():
        last = _num(getattr(t, "last", None)) or _num(t.marketPrice() if hasattr(t, "marketPrice") else None)
        prev = _num(getattr(t, "close", None))
        if not last and not prev:
            continue
        q[s] = dict(last=round(last or prev, 4), prevClose=round(prev, 4) if prev else None,
                    bid=_num(getattr(t, "bid", None)), ask=_num(getattr(t, "ask", None)),
                    high=_num(getattr(t, "high", None)), low=_num(getattr(t, "low", None)), at=at, src="ibkr")
        tt = getattr(t, "time", None)               # when THIS line last updated (a dead line keeps its
        if isinstance(tt, datetime):                # old bid / ask)
            try:
                q[s]["tickAt"] = (tt if tt.tzinfo else tt.replace(tzinfo=timezone.utc)).astimezone(ET).strftime(
                    "%Y-%m-%d %H:%M:%S")
            except Exception:  # noqa: BLE001
                pass
        if not last:
            q[s]["lastIsPrevClose"] = True
    return q


POS_FILE = "positions_changed.json"


def position_changed(state: Path, known: dict, account: str, key: str, qty: float, avg: float, now=None) -> bool:
    """A position event from IBKR: only a real change of quantity counts (the first snapshot doesn't).
    -> True when it was written to .state/stream/positions_changed.json (the watcher refreshes on it)."""
    k = f"{account}|{key}"
    old = known.get(k)
    known[k] = qty
    if old is None or abs(float(old) - float(qty)) < 1e-9:
        return False
    p = Path(state) / "stream" / POS_FILE
    rows = _load(p, {}).get("events") or []
    rows.append(dict(at=(now or datetime.now(timezone.utc)).isoformat(timespec="seconds"), account=account, contract=key,
                     qty=qty, was=old, avg=avg))
    _write(p, dict(ts=_time.time(), events=rows[-50:]))
    return True


def watch_positions(ib, state: Path, log=print) -> dict:
    """Events, not polling: IBKR pushes every position change of every account to any client.
    Fills by our orders, the owner's manual trades in IBKR Mobile, stop fills: the watcher sees them within
    a loop instead of at the next 5-minute refresh."""
    known: dict = {}

    def key_of(c) -> str:
        if c.secType == "OPT":
            return f"{c.symbol} {c.lastTradeDateOrContractMonth} {float(c.strike):g}{c.right[:1]}"
        return c.symbol

    try:
        for p in ib.positions():
            known[f"{p.account}|{key_of(p.contract)}"] = float(p.position)

        def on_pos(p):
            try:
                if position_changed(state, known, p.account, key_of(p.contract), float(p.position),
                                    float(p.avgCost or 0)):
                    log(f"stream: position change {p.account} {key_of(p.contract)} -> {p.position}")
            except Exception as e:  # noqa: BLE001
                log(f"stream: position event failed ({e})")
        ib.positionEvent += on_pos
        ib.reqPositions()
    except Exception as e:  # noqa: BLE001
        log(f"stream: position events off ({e})")
    return known


def regular(now_et: datetime) -> bool:
    from .mcal import regular as _reg
    return _reg(now_et, close_pad_min=1)


def run(cfg, remote=None, store=None, log=print, once: bool = False):
    from . import ibkr_data, liveview
    state = Path(cfg.state_path)
    qpath = state / "stream" / "quotes.json"
    backoff = 10
    while True:
        ib = None
        try:
            ib = ibkr_data.connect(cfg, client_id=CLIENT_ID)
            log(f"stream: connected (client {CLIENT_ID})")
            backoff = 10
            tickers = {}
            last_refresh = last_pub = 0.0
            watch_positions(ib, state, log)          # fills / manual trades -> the watcher refreshes in seconds
            last_change, last_sig = _time.time(), None
            fut_day = None
            while ib.isConnected():
                now = datetime.now(timezone.utc)
                if _time.time() - last_refresh >= REFRESH_S:
                    want = set(symbols(state, store)) | set(FUTS)
                    today = now.astimezone(ET).date()
                    if fut_day != today:                       # follow the futures roll: re-resolve once a day
                        for k in FUTS:
                            if k in tickers:
                                ib.cancelMktData(tickers.pop(k).contract)
                        fut_day = today
                        try:                                   # the market calendar from IBKR's own hours
                            from .mcal import refresh_from_ibkr
                            refresh_from_ibkr(ib, state)
                        except Exception as e:  # noqa: BLE001
                            log(f"stream: calendar refresh failed ({e})")
                    opts = {o["key"]: o for o in liveview.option_positions(state)}     # held options too (app)
                    want |= set(opts)
                    for s in list(tickers):
                        if s not in want:
                            ib.cancelMktData(tickers.pop(s).contract)
                    for s in want - set(tickers):
                        try:
                            if s in FUTS:
                                f = fut_contract(ib, s)
                                c = [f] if f else []
                            elif s in opts:
                                from ib_async import Option
                                o = opts[s]
                                c = ib.qualifyContracts(Option(o["symbol"], o["expiry"], o["strike"], o["right"], "SMART"))
                            else:
                                c = ib.qualifyContracts(contract(s))
                            if c:
                                tickers[s] = ib.reqMktData(c[0], "", False, False)
                        except Exception as e:  # noqa: BLE001
                            log(f"stream: {s} not subscribed ({e})")
                    last_refresh = _time.time()
                ib.sleep(TICK_S)
                q = snapshot(tickers, now)
                net = now.astimezone(ET)
                _write(qpath, dict(ts=_time.time(), asOf=now.isoformat(timespec="seconds"), n=len(q), quotes=q))
                if remote is not None and _time.time() - last_pub >= (liveview.PUB_S if liveview.busy(now)
                                                                       else liveview.PUB_QUIET_S):
                    last_pub = _time.time()                    # live portfolio for the app (liveview.py)
                    try:
                        lv_doc = liveview.build(state, q, now)
                        remote.publish("quotes", lv_doc)
                        from . import liveact               # Lock Screen Live Activities (followed trades)
                        liveact.tick(state, remote, lv_doc, log=log)
                        if _time.time() - _WIDGET["at"] >= 240:  # Lock Screen widget: the one thing to do
                            _WIDGET["at"] = _time.time()
                            from . import widgetdoc
                            from .store import Store
                            widgetdoc.publish(state, Store(state / "ibkr.db"), remote, now)
                    except Exception as e:  # noqa: BLE001
                        log(f"stream: quotes publish failed: {e}")
                sig = tuple(round((q.get(s) or {}).get("last") or 0, 4) for s in ("SPY", "QQQ", "VIX"))
                if sig != last_sig:
                    last_sig, last_change = sig, _time.time()
                elif regular(net) and _time.time() - last_change > 120:
                    raise RuntimeError("no new ticks for 2 minutes in regular hours — reconnecting")
                if once:
                    return q
        except Exception as e:  # noqa: BLE001
            log(f"stream: {e!r} — retry in {backoff}s")
        finally:
            try:
                if ib is not None:
                    ib.disconnect()
            except Exception:  # noqa: BLE001
                pass
        if once:
            return {}
        _time.sleep(backoff)
        backoff = min(backoff * 2, 120)
