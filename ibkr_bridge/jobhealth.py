"""Detects silent failures: jobs that stop, bad data, a frozen watcher. It checks from OUTSIDE the watcher (server
cron, deploy/watchdog.sh every 10 min, in the `daily` container):

  stale jobs   every app document vs its schedule (Supabase bridge_docs.updated_at via RPC bridge_docs_ages):
               continuous jobs need a fresh doc inside their hours, daily jobs must have run after their slot.
  watcher      .state/watch_heartbeat (written every loop) older than 30 min -> prints RESTART_WATCH (the
               watchdog restarts the `watch` container; at most once an hour).
  data         weekend rows in the daily price caches; IBKR's live prices against Yahoo's; real
               positions without live prices; IB Gateway down; real orders waiting > 45 min
               in market hours without Claude's review.

-> doc 'health' {ok, checked, problems[{key, what, fix}], jobs[{kind, label, age, ok}]} + one push (kind system)
per NEW problem (once a day each) and an "All clear" push when everything is back. CLI `jobhealth [--quiet]`.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .store import ET

WATCH_STALE_MIN = 30
RESTART_EVERY_MIN = 60

# kind, label, days ('wk' | 'fx' = Sun 18:00 -> Fri 20:00), window (ET h:m from, to), max age in minutes
CONTINUOUS = [
    ("pulse", "Market pulse", "wk", (8, 40), (16, 20), 15),
    ("regime", "Market status", "wk", (8, 40), (16, 20), 15),
    ("analysis", "Technical read", "wk", (10, 0), (15, 50), 75),
    ("headlines", "Headlines", "wk", (7, 15), (20, 0), 45),
    ("global", "Around the clock", "fx", (0, 0), (24, 0), 30),
    ("account_live", "Real account", "wk", (9, 40), (16, 0), 20),
    ("sleeves", "Sleeves", "wk", (9, 40), (16, 0), 20),
]
# kind, label, ET slot (h, m) it must have run after, grace minutes
DAILY = [
    ("news", "Morning brief (Claude)", (7, 15), 45),
    ("events", "Events & earnings", (8, 15), 45),
    ("indicators", "Indicators", (9, 10), 50),
    ("evidence", "Report card", (16, 30), 180),
    ("weekscore", "The week by part", (16, 55), 75),
]
WEEKLY = [("evaluation", "Weekly review (Claude)", 5, (10, 0), 90, 8)]     # Saturday 10:00, max 8 days old


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def _ts(s) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _in_window(et: datetime, days: str, a: tuple, b: tuple) -> bool:
    """Uses the market calendar, not the weekday: on a holiday market jobs are not stale, and on a half day their
    window ends early. A false alarm wakes Claude and can restart the watcher."""
    from .mcal import close_time, is_trading_day
    hm = (et.hour, et.minute)
    if days == "wk":
        c = close_time(et.date()) if is_trading_day(et) else None
        if c is None:
            return False
        if b <= (16, 20):                          # a regular-hours job ends with the real close (13:00 on half days)
            b = min(b, (c.hour, c.minute + b[1])) if b[0] >= 16 else min(b, (c.hour, c.minute))
    if days == "fx":            # the hours overnight.py itself runs (+ 30 min grace for the first run)
        from .overnight import session
        if "closed" in (session(et), session(et - timedelta(minutes=30))):
            return False
    return a <= hm < b


def _regular(now: datetime) -> bool:
    from .mcal import regular
    return regular(now)


def _trading(et: datetime) -> bool:
    from .mcal import is_trading_day
    return is_trading_day(et.date())


def _age_min(t: datetime | None, now: datetime) -> float | None:
    return None if t is None else (now - t).total_seconds() / 60


def jobs(ages: dict, now: datetime) -> tuple[list[dict], list[dict]]:
    """(rows for the doc, problems) from {kind: updated_at}."""
    et = now.astimezone(ET)
    rows, problems = [], []
    for kind, label, days, a, b, mx in CONTINUOUS:
        if not _in_window(et, days, a, b):
            continue
        t = _ts(ages.get(kind))
        age = _age_min(t, now)
        ok = age is not None and age <= mx
        rows.append(dict(kind=kind, label=label, ageMin=None if age is None else round(age), maxMin=mx, ok=ok))
        if not ok:
            problems.append(dict(key=f"stale:{kind}", what=f"{label} hasn't updated for "
                                 f"{'ever' if age is None else _human(age)} (expected every {mx} min or less)",
                                 fix="the server job may be stuck — it restarts with the watcher"))
    from .mcal import is_trading_day
    if is_trading_day(et):
        for kind, label, (h, m), grace in DAILY:
            slot = et.replace(hour=h, minute=m, second=0, microsecond=0)
            if et < slot + timedelta(minutes=grace):
                continue
            t = _ts(ages.get(kind))
            ok = t is not None and t >= slot - timedelta(minutes=30)
            rows.append(dict(kind=kind, label=label, ageMin=None if t is None else round(_age_min(t, now)), ok=ok,
                             due=f"{h:02d}:{m:02d}"))
            if not ok:
                problems.append(dict(key=f"missed:{kind}", what=f"{label} didn't run today (due {h:02d}:{m:02d} New "
                                     f"York; last {_when(t)})", fix="check the job's run.log on the server"))
    for kind, label, wd, (h, m), grace, max_days in WEEKLY:
        t = _ts(ages.get(kind))
        ok = t is not None and (now - t) <= timedelta(days=max_days)
        rows.append(dict(kind=kind, label=label, ageMin=None if t is None else round(_age_min(t, now)), ok=ok))
        if not ok:
            problems.append(dict(key=f"missed:{kind}", what=f"{label} is older than {max_days} days (last {_when(t)})",
                                 fix="the Saturday job didn't run"))
    return rows, problems


def rounds_check(state, now: datetime) -> str | None:
    """A decision round of today whose time is over and that never finished (rounds.py)."""
    from .rounds import missed
    gone = missed(state, now)
    return f"The {', '.join(gone)} decision round didn't finish today (.state/rounds/run.log)" if gone else None


def _human(m: float) -> str:
    return f"{m:.0f} min" if m < 120 else f"{m / 60:.1f} h" if m < 48 * 60 else f"{m / 1440:.0f} days"


def _when(t: datetime | None) -> str:
    return "never" if t is None else t.astimezone(ET).strftime("%a %d %b %H:%M")


# ------------------------------------------------------------------ data sanity
def weekend_rows(state: Path) -> list[str]:
    """Daily price caches must hold weekdays only (weekend rows, which crypto has, skew every moving average)."""
    bad = []
    try:
        import pandas as pd
        hp = state / "indicators" / "hist.pkl"
        if hp.exists():
            df = pd.read_pickle(hp)
            idx = getattr(df, "index", None)
            if idx is not None and len(idx) and hasattr(idx, "weekday"):
                n = int((idx.weekday >= 5).sum())
                if n:
                    bad.append(f"indicators history has {n} weekend rows")
    except Exception:  # noqa: BLE001
        pass
    from datetime import date
    for folder, label in (("corr", "correlation price cache"), ("closes", "daily closes cache")):
        for p in sorted((state / folder).glob("closes-*.json"))[-1:]:
            days = [d for s, by_day in _load(p, {}).items() if s != "_failed" for d in by_day]
            n = sum(1 for d in days if date.fromisoformat(d).weekday() >= 5)
            if n:
                bad.append(f"{label} has {n} weekend rows")
    return bad


def _yahoo_last(syms: list[str]) -> dict:
    import yfinance as yf
    df = yf.download(syms, period="1d", interval="5m", progress=False, auto_adjust=False, threads=False)
    out = {}
    if df is None or not len(df):
        return out
    multi = getattr(df.columns, "nlevels", 1) > 1
    for s in syms:
        try:
            c = (df["Close"][s] if multi else df["Close"]).dropna()
            if len(c):
                out[s] = float(c.iloc[-1])
        except Exception:  # noqa: BLE001
            continue
    return out


def feeds_check(state: Path, now: datetime, fetch=None) -> str | None:
    """Data-feed check: every real holding (+ SPY/QQQ), IBKR's live price vs Yahoo's, regular hours.
    > 1.5% apart = one feed is wrong (the system trusts IBKR for orders; Yahoo feeds the levels and the technical read).
    Also: an IBKR price that hasn't moved for 30 min while Yahoo moved 0.5%+ = a frozen feed."""
    import time as _t
    et = now.astimezone(ET)
    from . import mcal
    if not mcal.regular(now) or not ((9, 50) <= (et.hour, et.minute) < (15, 55)):
        return None
    q = _load(state / "stream" / "quotes.json", {})
    if not q or _t.time() - float(q.get("ts") or 0) > 120:
        return None                                           # stream_check covers a dead stream
    snap = _load(state / "ibkr_live_snapshot.json", {})
    held = sorted({str(p.get("symbol")) for p in snap.get("all_positions") or []
                   if str(p.get("sec_type")) == "STK" and float(p.get("qty") or 0) > 0
                   and str(p.get("symbol")).isalpha()})
    syms = (["SPY", "QQQ"] + held)[:20]
    ib = {s: (q.get("quotes") or {}).get(s) or {} for s in syms}
    ib = {s: v for s, v in ib.items() if v.get("last")}
    if not ib:
        return None
    try:
        y = (fetch or _yahoo_last)(list(ib))
    except Exception:  # noqa: BLE001
        return None
    led_p = state / "jobhealth" / "feeds.json"
    led = _load(led_p, {})
    bad, frozen = [], []
    for s, v in ib.items():
        yl, il = y.get(s), float(v["last"])
        if yl and abs(yl / il - 1) > 0.015:
            bad.append(f"{s} IBKR {il:.2f} vs Yahoo {yl:.2f} ({yl / il - 1:+.1%})")
        prev = led.get(s) or {}
        if prev.get("ib") == il and prev.get("y") and yl and abs(yl / prev["y"] - 1) > 0.005 \
                and _t.time() - float(prev.get("since") or _t.time()) >= 1800:
            frozen.append(s)
        if prev.get("ib") != il or not prev.get("since"):
            led[s] = dict(ib=il, y=yl, since=_t.time())
        else:
            led[s] = {**prev, "y": prev.get("y") or yl}
    led_p.parent.mkdir(parents=True, exist_ok=True)
    led_p.write_text(json.dumps(led))
    parts = []
    if bad:
        parts.append("prices disagree: " + "; ".join(bad[:4]))
    if frozen:
        parts.append("IBKR price frozen 30+ min while Yahoo moved: " + ", ".join(frozen[:5]))
    return " · ".join(parts) or None


def live_prices(state: Path, now: datetime) -> str | None:
    """Real positions should carry market prices, not their cost or $0."""
    et = now.astimezone(ET)
    if not _regular(now) or not ((9, 45) <= (et.hour, et.minute) < (16, 0)):
        return None
    snap = _load(state / "ibkr_live_snapshot.json", {})
    stk = [p for p in snap.get("all_positions") or [] if str(p.get("sec_type")) == "STK" and float(p.get("qty") or 0)]
    if len(stk) < 2:
        return None
    flat = [p["symbol"] for p in stk if not p.get("market_price")
            or abs(float(p["market_price"]) - float(p.get("avg_cost") or 0)) < 1e-6]
    if len(flat) == len(stk):
        return f"no live prices for the real positions ({', '.join(flat[:5])} show cost or $0)"
    return None


def stream_check(state: Path, now: datetime) -> str | None:
    """The IBKR live price stream (stream.py) must be fresh in regular hours."""
    et = now.astimezone(ET)
    if not _regular(now) or not ((9, 35) <= (et.hour, et.minute) < (16, 0)):
        return None
    if not (state / "stream" / "quotes.json").exists():
        return None                          # stream never started on this machine (tests, for example)
    d = _load(state / "stream" / "quotes.json", {})
    try:
        age = now.timestamp() - float(d.get("ts") or 0)
    except (TypeError, ValueError):
        age = 1e9
    if age > 180:
        return (f"IBKR live price stream is {'down' if age > 1e8 else f'{age / 60:.0f} min old'} — prices fall back "
                "to Yahoo (slower)")
    return None


def gateway(state: Path) -> str | None:
    h = _load(state / "health.json", {})
    if h and (h.get("paper_fail", 0) >= 2 or h.get("live_fail", 0) >= 2):
        down = [n for n, k in (("paper", "paper_ok"), ("real", "live_ok")) if h.get(k) is False]
        return (f"IB Gateway ({' + '.join(down) or 'connection'}) down for 2+ checks — tap Log in to IBKR in the "
                "app (Today) and approve the IBKR prompt on your phone (only you can); the server also retries by itself "
                "Sun–Fri 07:00–18:00 ET")
    return None


def claude_down_check(state: Path, now: datetime) -> str | None:
    """Claude unreachable (the 08:00 preflight failed, or 3+ calls in a row just failed). Protection
    acts on rules, everything that opens risk waits for the owner's tap (degrade.py)."""
    try:
        from .ai import claude_down
        why = claude_down(state, now)
    except Exception:  # noqa: BLE001
        return None
    return (why + " — protection acts on rules, new orders wait for your tap") if why else None


def trace_check(state: Path, now: datetime) -> str | None:
    """A step of Claude's trace couldn't be saved today (trace.py). Orders and stops went on without it."""
    e = _load(state / "ai" / "trace_error.json", {})
    at = _ts(e.get("at"))
    if at and now - at < timedelta(hours=24):
        return f"Claude's trace has a gap at {_when(at)}: {e.get('why')}"
    return None


def unreviewed(state: Path, store, now: datetime) -> str | None:
    et = now.astimezone(ET)
    if store is None or not _trading(et) or not ((10, 15) <= (et.hour, et.minute) < (16, 0)):
        return None
    reviews = {k: v for k, v in _load(state / "ai" / "reviews.json", {}).items()
               if not (isinstance(v, dict) and v.get("unreached"))}      # a look that never reached Claude is none
    reviewed_syms = {str(v.get("symbol") or "").upper() for v in reviews.values()
                     if (_ts(v.get("at")) or now) >= now - timedelta(hours=12)}
    old = []
    for p in store.list(statuses=("proposed",), limit=300):
        it = p["intent"]
        if it.get("account") != "live" or it.get("type") not in ("stock_buy", "option_buy", "csp_open", "put_spread_open"):
            continue
        if (it.get("meta") or {}).get("desk_pending") or (it.get("meta") or {}).get("needs_tap") \
                or (it.get("meta") or {}).get("tap_only"):
            continue                                   # on Claude's desk on purpose (desk.py releases it after 30 min)
        t = _ts(p.get("created_at"))
        if t and now - t > timedelta(minutes=45) and str(it.get("symbol", "")).upper() not in reviewed_syms \
                and str(p["id"]) not in reviews:
            old.append(str(it.get("symbol")))
    if len(old) >= 2:
        return f"{len(old)} real orders waiting 45+ min without Claude's review ({', '.join(sorted(set(old))[:5])})"
    return None


def order_audit(state: Path) -> str | None:
    """remote._order_audit: stops that would open a short, buys with no stop, buys under a held stop."""
    d = _load(Path(state) / "order_audit.json", {})
    probs = [p["what"] for rows in (d.get("accounts") or {}).values() for p in rows]
    return "; ".join(probs[:4]) + (f" (+{len(probs) - 4} more)" if len(probs) > 4 else "") if probs else None


ORDERS_BLIND_MIN = 20


def orders_blind(state: Path, now: datetime) -> str | None:
    """When IBKR's open orders can't be read for an account, the snapshot keeps the last known orders and the automatic
    stop fixer stands down for it (it must not act blind). That is right for a short outage and wrong as a silent
    permanent state: after ORDERS_BLIND_MIN minutes it is reported as a problem."""
    d = _load(Path(state) / "ibkr_live_snapshot.json", {})
    if d.get("orders_ok") is not False:
        return None
    try:
        at = datetime.fromisoformat(str(d.get("orders_at") or d.get("at")))
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        mins = (now - at).total_seconds() / 60
    except (TypeError, ValueError):
        mins = None
    if mins is not None and mins < ORDERS_BLIND_MIN:
        return None
    who = ", ".join(d.get("orders_failed") or []) or "the real account"
    return (f"IBKR's open orders for {who} could not be read for "
            + (_human(mins) if mins is not None else "an unknown time")
            + " — stops there are not being checked or fixed automatically (the stops resting at IBKR still work)")


PROTECTION_SLOTS = (            # (marker folder, slot, due after New York, label)
    ("stopaudit", "am", (11, 35), "the morning stop check"),
    ("stopaudit", "pm", (16, 5), "the closing stop check"),
)


def protection_slots(state: Path, now: datetime) -> str | None:
    """Protection jobs that should have run today but have no marker."""
    et = now.astimezone(ET)
    if not _trading(et):
        return None
    day = et.date().isoformat()
    missed = []
    for d, suf, (h, m), label in PROTECTION_SLOTS:
        if (et.hour, et.minute) < (h, m):
            continue
        if (Path(state) / d).exists() and not (Path(state) / d / f"done-{day}-{suf}").exists():
            missed.append(label)
    return ("didn't run today: " + ", ".join(missed)) if missed else None


def stale_file(state: Path, name: str, label: str, now: datetime) -> str | None:
    """End-of-day files must be from the last weekday close; an older one means the job failed silently."""
    p = state / name
    if not p.exists():
        return None
    et = now.astimezone(ET)
    d = et.date() if et.hour >= 19 else et.date() - timedelta(days=1)    # the last close the EOD block ran after
    from .mcal import is_trading_day
    while not is_trading_day(d):
        d -= timedelta(days=1)
    made = datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).astimezone(ET).date()
    if made < d:
        return f"{label} last written {made:%a %d %b} — the end-of-day run is failing"
    return None


def watcher(state: Path, now: datetime) -> tuple[str | None, bool]:
    """(problem, restart?) from the watcher heartbeat."""
    t = _ts((state / "watch_heartbeat").read_text().strip()) if (state / "watch_heartbeat").exists() else None
    if t is None:
        return None, False                       # heartbeat not deployed yet
    age = _age_min(t, now)
    if age <= WATCH_STALE_MIN:
        return None, False
    led = _load(state / "jobhealth" / "restarts.json", {})
    last = _ts(led.get("last"))
    restart = last is None or now - last > timedelta(minutes=RESTART_EVERY_MIN)
    if restart:
        (state / "jobhealth").mkdir(parents=True, exist_ok=True)
        (state / "jobhealth" / "restarts.json").write_text(json.dumps(dict(last=now.isoformat(), age=round(age))))
    return (f"the server watcher hasn't looped for {_human(age)} — "
            + ("restarting it now" if restart else "restarted recently; check the server")), restart


def positions_check(state: Path, store=None) -> str | None:
    """positions.py: holdings whose plan contradicts itself (no stop, stops / sells for more than held). Danger lines
    only: the others stay on the board for Claude."""
    try:
        from .positions import build
        d = build(state, store)
    except Exception:  # noqa: BLE001
        return None
    bad = [c["what"] for c in d.get("conflicts") or [] if c.get("severity") == "danger"]
    return "; ".join(bad[:4]) + (f" (+{len(bad) - 4} more)" if len(bad) > 4 else "") if bad else None


def mind_check(state: Path) -> str | None:
    """mind.py: every real holding should have a thesis (sync() makes one within a snapshot or two)."""
    try:
        from .mind import missing
        gone = missing(state)
    except Exception:  # noqa: BLE001
        return None
    return ("no thesis for " + ", ".join(gone[:6]) + " — the shared mind doesn't know why they are held") if gone else None


def protect_check(state: Path, now: datetime) -> str | None:
    """The protect process (protect.py): heartbeat every 5-15 s. Never deployed = no file = nothing to say."""
    p = state / "protect_heartbeat"
    if not p.exists():
        return None
    try:
        hb = json.loads(p.read_text())
        age = (now.timestamp() - float(hb.get("ts") or 0)) / 60
    except Exception:  # noqa: BLE001
        return None
    if age > 3:
        return (f"the protect process hasn't ticked for {_human(age)} — the watcher runs taps, stops and the guard "
                "itself meanwhile (slower); the sentinel restarts protect")
    try:                                 # alive — but is the guard / crash protocol actually running?
        from . import mcal
        et = now.astimezone(ET)
        if mcal.regular(et) and et.time() >= __import__("datetime").time(9, 40):
            ga = hb.get("guardAt")
            gage = None if not ga else (now - datetime.fromisoformat(ga)).total_seconds() / 60
            if gage is None or gage > 10:
                return ("the protect process ticks but its market guard (crash protocol, alerts) hasn't run "
                        f"for {'ever today' if gage is None else _human(gage)} — restart protect")
        def recent(e):                   # entries are "HH:MM text" (New York); only the last 15 minutes count
            try:
                hh, mm = int(e[:2]), int(e[3:5])
                return 0 <= (et.hour * 60 + et.minute) - (hh * 60 + mm) <= 15
            except (ValueError, IndexError):
                return False
        bad = [e for e in hb.get("errors") or [] if ("guard skipped" in e or "crash protocol skipped" in e)
               and recent(e)]
        if bad:
            return "protect: " + bad[-1]
    except Exception:  # noqa: BLE001
        pass
    return None


def offbox_check(state: Path) -> str | None:
    """offbox.py: the daily off-box copy (04:30 server time). Never run = no file = nothing to say."""
    from .offbox import age_hours
    if not (Path(state) / "offbox").exists():
        return None
    h = age_hours(state)
    if h is None or h > 30:
        return ("the off-box backup to Supabase hasn't run for " + ("ever" if h is None else _human(h * 60))
                + " — check ~/vantage/backups/backup.log")
    return None


DBCOPY_LATE_H = 8 * 24 + 12          # weekly (Sundays 05:00 UTC) + half a day of slack


def dbcopy_check(state: Path, now: datetime) -> str | None:
    """deploy/dbcopy.sh: the weekly copy of the Supabase database (the Free plan has no backups of its own).
    The host script writes .state/dbcopy/last.json; never run = no file = nothing to say."""
    p = Path(state) / "dbcopy" / "last.json"
    if not p.exists():
        return None
    d = _load(p, None)
    if not isinstance(d, dict):
        return "the weekly database copy's result file can't be read — see ~/vantage/backups/dbcopy.log"
    where = " — see ~/vantage/backups/dbcopy.log"
    if not d.get("ok"):
        return "the weekly database copy failed: " + str(d.get("why") or "no reason given")[:200] + where
    try:
        ok_at = datetime.fromisoformat(str(d.get("okAt")))
        if ok_at.tzinfo is None:
            ok_at = ok_at.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return "the weekly database copy has no good copy on record" + where
    h = (now - ok_at).total_seconds() / 3600
    if h > DBCOPY_LATE_H:
        return f"the weekly database copy hasn't made a copy for {_human(h * 60)}" + where
    return None


# ------------------------------------------------------------------ run
def run(cfg, remote=None, store=None, now: datetime | None = None, ages: dict | None = None, log=print,
        quiet: bool = False) -> dict:
    now = now or datetime.now(timezone.utc)
    state = Path(cfg.state_path)
    if ages is None:
        try:
            ages = remote._rpc("bridge_docs_ages", {"p_secret": remote.secret}) if remote is not None else {}
        except Exception as e:  # noqa: BLE001
            ages = {}
            log(f"jobhealth: can't read doc ages ({e!r})")
    rows, problems = jobs(ages or {}, now)
    w, restart = watcher(state, now)
    if w:
        problems.insert(0, dict(key="watcher", what=w, fix="the watchdog restarts the watch container"))
    for key, fn in (("data:weekend", lambda: "; ".join(weekend_rows(state)) or None),
                    ("data:liveprices", lambda: live_prices(state, now)),
                    ("data:feeds", lambda: feeds_check(state, now)),
                    ("gateway", lambda: gateway(state)),
                    ("stream", lambda: stream_check(state, now)),
                    ("protect", lambda: protect_check(state, now)),
                    ("positions", lambda: positions_check(state, store)),
                    ("mind", lambda: mind_check(state)),
                    ("claude:down", lambda: claude_down_check(state, now)),
                    ("claude:trace", lambda: trace_check(state, now)),
                    ("claude:reviews", lambda: unreviewed(state, store, now)),
                    ("stale:scorecard_live", lambda: stale_file(state, "scorecard_live.json",
                                                                "Real-money scorecard", now)),
                    ("orders", lambda: order_audit(state)),
                    ("orders:blind", lambda: orders_blind(state, now)),
                    ("protection:slots", lambda: protection_slots(state, now)),
                    ("rounds", lambda: rounds_check(state, now)),
                    ("backup:offbox", lambda: offbox_check(state)),
                    ("backup:db", lambda: dbcopy_check(state, now))):
        try:
            msg = fn()
        except Exception as e:  # noqa: BLE001
            msg = None
            log(f"jobhealth {key}: {e!r}")
        if msg:
            problems.append(dict(key=key, what=msg, fix=""))
    # pushes: each new problem once a day; an all-clear when the last run had problems and this one has none
    led_p = state / "jobhealth" / "state.json"
    led = _load(led_p, {})
    day = now.astimezone(ET).date().isoformat()
    sent = led.get("sent") if led.get("day") == day else {}
    sent = sent or {}
    new = [p for p in problems if p["key"] not in sent]
    prev_bad = bool(led.get("problems"))
    if remote is not None and not quiet:
        try:
            if new:
                title = (f"System check: {new[0]['what']}" if len(new) == 1 else
                         f"System check: {len(new)} problems")[:150]
                # Claude fixes the system too: new problems go to its dispatcher (get_system, run_job,
                # restart_service, set_switch...) and it pushes what it found and did; plain push if Claude is
                # off
                remote.alert(title, "\n".join(f"• {p['what']}" for p in problems)[:1500], "SYSTEM", "high",
                             "system", book="real", route=True)
            elif not problems and prev_bad:
                remote.alert("System check: all clear", "Every job is on schedule and the data checks pass again.",
                             "SYSTEM", "normal", "system", route=False)
        except Exception as e:  # noqa: BLE001
            log(f"jobhealth push failed: {e!r}")
    for p in new:
        sent[p["key"]] = now.isoformat(timespec="minutes")
    doc = dict(ok=not problems, checked=now.astimezone(ET).isoformat(timespec="minutes"), problems=problems,
               jobs=rows, headline=("All jobs on schedule, data checks pass" if not problems else
                                    f"{len(problems)} problem{'s' if len(problems) != 1 else ''}: {problems[0]['what']}"))
    led_p.parent.mkdir(parents=True, exist_ok=True)
    led_p.write_text(json.dumps(dict(day=day, sent=sent, problems=[p["key"] for p in problems]), indent=1))
    (state / "jobhealth" / "doc.json").write_text(json.dumps(doc, indent=1))
    if remote is not None:
        try:
            remote.publish("health", doc)
        except Exception as e:  # noqa: BLE001
            log(f"jobhealth publish failed: {e!r}")
    log(("RESTART_WATCH " if restart else "") + doc["headline"])
    return dict(doc, restart=restart)
