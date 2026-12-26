"""The week by part: what each part of the system made or lost this week, real money only, after fees, next to SPY.

The parts are the strategies (by the order that bought), "you through Claude" (the owner's chat and app buttons) and "you in
the IBKR app", counted as the P&L page counts them (pnlbook.settle). Claude's own buy calls and passes get a line from their
graded record (trust.py): a rolling record, not this week's money.

The verdict comes from the whole record of closed trades: too early under MIN_TRADES of them, otherwise earning or losing by
their sum, with "could still be luck" while |t| < T_SURE. A losing strategy that is still switched on is marked as a
candidate. That is information for the owner: nothing here changes a switch or an order.

run() is called every trading night and publishes the document 'weekscore' with the week so far. The week's last trading day
makes it final and sends one push (marker weekscore/pushed-<monday>.json).
"""
from __future__ import annotations

import fcntl
import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ET = __import__("zoneinfo").ZoneInfo("America/New_York")
MIN_TRADES = 10            # closed trades before a part is called earning or losing
MIN_CALLS = 20             # graded calls before Claude's passes get a verdict
T_SURE = 2.0               # |t| under this = "could still be luck"
STALE_DAYS = 7             # an older file is not shown to Claude
SNAP_FRESH_S = 900         # the account snapshot must be this fresh to settle today's expired options the same evening
JUDGE_STALE_DAYS = 3       # an older record is marked old
OWN = ("asked", "app")
OWN_LABEL = {"asked": "You through Claude", "app": "You in the IBKR app"}
# orders Claude proposed on its own under "ask" (meta.auto) belong to the system
SYS_LABEL = {"ask": "Claude's own orders (not asked by you)", "other": "Not on record"}


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return d


def _r(x) -> float:
    return round(float(x or 0.0), 2)


def monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def last_trading_day_of_week(d: date) -> bool:
    """d is a trading day and the next one is in another week (Friday, or Thursday before a Friday holiday)."""
    try:
        from .mcal import is_trading_day, next_trading_day
        return bool(is_trading_day(d)) and monday(next_trading_day(d)) != monday(d)
    except Exception:  # noqa: BLE001
        return d.weekday() == 4


def part_key(owner, strategy) -> str:
    o = "app" if owner in ("app", "yours") else owner
    return o if o in OWN else f"sys:{strategy or 'other'}"


def part_label(key: str) -> str:
    if key in OWN_LABEL:
        return OWN_LABEL[key]
    k = key.split(":", 1)[1]
    if k in SYS_LABEL:
        return SYS_LABEL[k]
    try:
        from .pnlbook import strategy_label
        return strategy_label(k)
    except Exception:  # noqa: BLE001
        return k


def _tstat(xs: list[float]) -> float | None:
    """Per-trade t. All trades the same sign and size (no spread at all) = as sure as it gets: +-inf."""
    n = len(xs)
    if n < 3:
        return None
    m = sum(xs) / n
    v = sum((x - m) ** 2 for x in xs) / (n - 1)
    if v <= 1e-12:
        return math.copysign(math.inf, m) if abs(m) > 1e-9 else None
    return m / math.sqrt(v / n)


def verdict(n: int, closed_net: float, t: float | None) -> tuple[str, str]:
    """Judged on the CLOSED trades only (what they made after fees): their sum and their per-trade t."""
    if n < MIN_TRADES:
        return "early", f"too early: {n} closed trade{'s' if n != 1 else ''}, judged from {MIN_TRADES}"
    sure = t is not None and abs(t) >= T_SURE
    if closed_net < 0:
        return "losing", "losing" + ("" if sure else " (could still be luck)")
    if closed_net > 0:
        return "earning", "earning" + ("" if sure else " (could still be luck)")
    return "early", "flat"


NO_SWITCH = {"other", "hedge"}                       # not on record; a hedge is expected to lose in most weeks


def switch_state(strat: str | None, switches: dict, cuts: dict, now: datetime | None = None) -> tuple[bool, str | None]:
    """(off, why) the way Controls reads it: the strategy's own switch, OFF and not expired
    (sysctl._active honours `until`), or cut by the report card (refused for new real openings)."""
    if not strat:
        return False, None
    from .owner import is_owner
    from .sysctl import _active
    sw = switches.get(strat)
    if isinstance(sw, dict) and _active(sw, now):
        return True, f"switched off by {'Owner' if is_owner(sw.get('by')) else 'Claude'}"
    if strat in (cuts or {}):
        return True, "cut by the report card (no new real openings)"
    return False, None


def _week_pct(spy: dict, start: date, end: date) -> float | None:
    """SPY over the same days: last close of the week vs the last close before it."""
    ok = {d: v for d, v in (spy or {}).items() if isinstance(v, (int, float)) and math.isfinite(v) and v > 0}
    days = sorted(ok)
    inside = [d for d in days if start.isoformat() <= d <= end.isoformat()]
    before = [d for d in days if d < start.isoformat()]
    if not inside or not before:
        return None
    return round(ok[inside[-1]] / ok[before[-1]] - 1, 4)


def build(fills: list[dict], owner_of, snapshot: dict | None, closes: dict | None, today: date,
          week: date | None = None, spy: dict | None = None, switches: dict | None = None,
          judges: list[dict] | None = None, market: dict | None = None,
          cuts: dict | None = None, now: datetime | None = None, settle_day: date | None = None) -> dict:
    """Pure. today = the last New York day counted; week = its Monday (default).
    switches = sysctl switches; cuts = report-card cuts. -> the 'weekscore' doc.

    Money as the P&L page counts it (pnlbook.settle, events up to `today`). Trades: a position closed on day d is one
    trade (as on the P&L page) for the totals; for a part it is a trade when that part had money in it, net = that
    part's share (its realized + fees on that position)."""
    from .pnlbook import settle, ny_date
    week = week or monday(today)
    end = min(today, week + timedelta(days=6))
    # settle_day = today + 1 after the close (fresh snapshot): options that expired today are booked today, else
    # a Friday expiry would land in no week at all. The window itself still ends at `today`.
    events, open_pos, closed, gaps, _rows, _held = settle(fills, owner_of, snapshot, closes, settle_day or today)
    events = [e for e in events if e["d"] <= today]
    parts: dict[str, dict] = {}

    def row(k):
        return parts.setdefault(k, dict(key=k, label=part_label(k), week=0.0, weekFees=0.0, weekTrades=0,
                                        weekWins=0, total=0.0, fees=0.0, nets=[], wins=0, symbols={}))

    per_pos: dict[int, dict[str, float]] = {}
    tw = dict(week=0.0, weekFees=0.0, system=0.0, yours=0.0)
    for e in events:
        k = part_key(e["owner"], e.get("strategy"))
        r = row(k)
        amt = float(e["amount"])
        r["total"] += amt
        if e["fee"]:
            r["fees"] += -amt
        if week <= e["d"] <= end:
            r["week"] += amt
            tw["week"] += amt
            tw["yours" if k in OWN else "system"] += amt
            if e["fee"]:
                r["weekFees"] += -amt
                tw["weekFees"] += -amt
            r["symbols"][e["sym"]] = r["symbols"].get(e["sym"], 0.0) + amt
        pos = e.get("pos")
        if pos is not None:
            per_pos.setdefault(id(pos), {})
            per_pos[id(pos)][k] = per_pos[id(pos)].get(k, 0.0) + amt
    wk_trades = wk_wins = 0
    for P in closed:
        if not P.closed:
            continue
        cd = ny_date(P.closed)
        if cd > today:
            continue
        if week <= cd <= end:
            wk_trades += 1
            wk_wins += P.net > 0
        for k, net in (per_pos.get(id(P)) or {}).items():
            r = row(k)
            r["nets"].append(net)
            r["wins"] += net > 0
            if week <= cd <= end:
                r["weekTrades"] += 1
                r["weekWins"] += net > 0
    out_parts = []
    sw = switches or {}
    for k, r in parts.items():
        n = len(r["nets"])
        closed_net = sum(r["nets"])
        t = _tstat(r["nets"])
        v, vtext = verdict(n, closed_net, t)
        strat = k.split(":", 1)[1] if k.startswith("sys:") else None
        off, why = switch_state(strat, sw, cuts or {}, now)
        note = why
        if v == "losing" and strat and not off and strat not in NO_SWITCH:
            note = "losing and still switched on — whether to switch it off is the owner's decision (Controls)"
        top = sorted(r["symbols"].items(), key=lambda kv: kv[1])
        out_parts.append(dict(
            key=k, label=r["label"], group="yours" if k in OWN else "system", strategy=strat,
            week=_r(r["week"]), weekFees=_r(r["weekFees"]), weekTrades=r["weekTrades"], weekWins=r["weekWins"],
            total=_r(r["total"]), closedNet=_r(closed_net), fees=_r(r["fees"]), trades=n, wins=r["wins"],
            avg=_r(closed_net / n) if n else None,
            t=(round(t, 2) if t is not None and math.isfinite(t) else None),
            verdict=v, verdictText=vtext, off=off, note=note, candidate=note is not None and not off and v == "losing",
            worst=[dict(symbol=s_, amount=_r(a)) for s_, a in top[:3] if a < -0.005],
            best=[dict(symbol=s_, amount=_r(a)) for s_, a in reversed(top[-3:]) if a > 0.005]))
    out_parts = [p for p in out_parts if p["trades"] or abs(p["week"]) >= 0.005 or abs(p["total"]) >= 0.005]
    out_parts.sort(key=lambda p: (p["group"] != "system", p["week"]))
    tot = dict(week=_r(tw["week"]), weekFees=_r(tw["weekFees"]), system=_r(tw["system"]), yours=_r(tw["yours"]),
               trades=wk_trades, wins=wk_wins)
    mk = dict(market or {})
    mk["spyPct"] = _week_pct(spy or {}, week, end)
    return dict(week=week.isoformat(), through=end.isoformat(), final=False, totals=tot, market=mk,
                parts=out_parts, judges=judges or [], gaps=gaps[:8],
                note=("Real money only, after fees. A result belongs to whoever bought: a system strategy (by the "
                      "order that bought), you through Claude, or you in the IBKR app. The week is realized money "
                      "(closing fills that week). The verdict is judged on the closed trades since the journal "
                      f"started: from {MIN_TRADES} of them; under t {T_SURE:g} the result could still be luck. "
                      "\"Realized so far\" also holds fees and partial sales of positions still open. After the "
                      "close, options that expired today are counted today (the P&L page shows them the next "
                      "morning)."))


# ------------------------------------------------------------------ Claude's calls (a rolling record)
def _age_days(at, now: datetime) -> float | None:
    try:
        t = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return (now - t).total_seconds() / 86400
    except (TypeError, ValueError):
        return None


def judges(state, now: datetime) -> list[dict]:
    state = Path(state)
    out = []
    tr = _load(state / "learned" / "trust.json", {})
    lg, av = tr.get("long") or {}, tr.get("avoid") or {}
    if lg.get("n"):
        st = tr.get("status") or "unproven"
        out.append(dict(key="claude_buys", label="Claude's buy calls",
                        verdict={"weak": "losing", "good": "earning"}.get(st, "early"),
                        line=f"{lg.get('right')}/{lg.get('n')} beat SPY 10 sessions later, "
                             f"{(lg.get('edge') or 0) * 100:+.1f}% vs SPY a call · status {st.upper()}",
                        old=(_age_days(tr.get("at"), now) or 0) > JUDGE_STALE_DAYS))
    if av.get("n"):
        hit, enough = av.get("hit") or 0, av["n"] >= MIN_CALLS
        out.append(dict(key="claude_nos", label="Claude's skip / wait calls",
                        verdict="earning" if enough and hit >= 0.55 else "losing" if enough and hit < 0.45 else "early",
                        line=f"{av.get('right')}/{av.get('n')} right (the stock lagged SPY afterwards)",
                        old=(_age_days(tr.get("at"), now) or 0) > JUDGE_STALE_DAYS))
    return out


# ------------------------------------------------------------------ files, push
def _snap_fresh(snapshot, now: datetime) -> bool:
    age = _age_days((snapshot or {}).get("at"), now)
    return age is not None and 0 <= age * 86400 <= SNAP_FRESH_S


def _dir(state) -> Path:
    d = Path(state) / "weekscore"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _money(x) -> str:
    x = float(x or 0)
    return f"{'+' if x > 0 else '−' if x < 0 else ''}${abs(x):,.0f}"


def short(label: str) -> str:
    """'Buy-backs after a crash sale (…)' -> the words before the bracket."""
    return str(label).partition(" (")[0]


def push_text(doc: dict) -> tuple[str, str]:
    t, mk = doc["totals"], doc.get("market") or {}
    spy = mk.get("spyPct")
    wk = date.fromisoformat(doc["week"]).strftime("%-d %b")
    title = f"Week of {wk}: {_money(t['week'])} realized" + (f" · SPY {spy * 100:+.1f}%" if spy is not None else "")
    lines = [f"System {_money(t['system'])}, you {_money(t['yours'])}; {t['trades']} trades closed, "
             f"{t['wins']} won, ${t['weekFees']:,.0f} fees."]
    sys_parts = [p for p in doc["parts"] if p["group"] == "system" and (p["weekTrades"] or abs(p["week"]) >= 1)]
    worst = [p for p in sorted(sys_parts, key=lambda p: p["week"]) if p["week"] <= -1][:4]
    best = [p for p in sorted(sys_parts, key=lambda p: -p["week"]) if p["week"] >= 1][:2]
    if worst:
        lines.append("Lost: " + ", ".join(f"{short(p['label'])} {_money(p['week'])}" for p in worst) + ".")
    if best:
        lines.append("Made: " + ", ".join(f"{short(p['label'])} {_money(p['week'])}" for p in best) + ".")
    cand = [p for p in doc["parts"] if p.get("candidate")]
    if cand:
        lines.append("Losing over their record and still on: "
                     + ", ".join(f"{short(p['label'])} ({_money(p['closedNet'])}, {p['wins']}/{p['trades']} won)"
                                 for p in cand[:3]) + ".")
    j = {x["key"]: x for x in doc.get("judges") or []}
    if "claude_buys" in j:
        lines.append(f"Claude's buy calls: {j['claude_buys']['line'].split(' · ')[-1].lower()}.")
    return title, " ".join(lines)


def block(state, now: datetime | None = None) -> str | None:
    """For Claude: the last week's parts with a verdict (fresh files only)."""
    now = now or datetime.now(timezone.utc)
    d = _load(Path(state) / "weekscore" / "doc.json", None)
    age = _age_days((d or {}).get("at"), now)
    if not d or age is None or age > STALE_DAYS:
        return None
    judged = [p for p in d.get("parts") or [] if p.get("verdict") in ("earning", "losing")]
    if not judged:
        return None
    rows = []
    for p in sorted(judged, key=lambda p: p.get("closedNet", p.get("total", 0)))[:6]:
        tail = ("; still switched on (switching it off is the owner's decision)" if p.get("candidate")
                else f"; {p['note']}" if p.get("note") else "")
        rows.append(f"- {p['label']}: {p['verdictText']} — {_money(p.get('closedNet', p.get('total')))} over "
                    f"{p['trades']} closed trades ({p['wins']} won); week of {d['week']} {_money(p['week'])}{tail}")
    return ("THE SYSTEM BY PART (real money after fees, whole record since the journal started; information — the "
            "switches are the owner's):\n" + "\n".join(rows))


def _week_end(week: date) -> date:
    """The last trading day of that week (Friday, or earlier before a holiday)."""
    d = week + timedelta(days=4)
    try:
        from .mcal import is_trading_day
        while d > week and not is_trading_day(d):
            d -= timedelta(days=1)
    except Exception:  # noqa: BLE001
        pass
    return d


def _spy(state, spy, now: datetime, log) -> dict:
    if not spy:
        try:
            from .resultscurve import spy_closes
            spy = spy_closes(state, now)               # today's close right after the bell (resultscurve)
        except Exception as e:  # noqa: BLE001
            log(f"weekscore: SPY closes skipped: {e}")
            spy = {}
    out = {}
    for k, v in (spy or {}).items():
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(v) and v > 0:
            out[str(k)[:10]] = v
    return out


def run(state, store=None, remote=None, today: date | None = None, spy: dict | None = None,
        now: datetime | None = None, log=print, inputs: dict | None = None, force_push: bool = False,
        no_push: bool = False) -> dict:
    """Build the week so far, save + publish it. Push once per week: on the week's last trading day after the
    close (with a fresh IBKR snapshot), else — send failed, stale snapshot, no run that evening — on the next trading
    day's run, as long as a real (not hand) run happened that week. Mid-week runs never push."""
    from . import pnlbook
    state = Path(state)
    now = now or datetime.now(timezone.utc)
    today = today or now.astimezone(ET).date()
    spy = _spy(state, spy, now, log)
    x = inputs or pnlbook.load_inputs(state, now)
    owner_of = pnlbook.owner_lookup(store)
    sw = (_load(state / "ai" / "sysctl.json", {}) or {}).get("switches") or {}
    try:
        from .sysctl import cuts as _cuts
        cuts = _cuts(state)
    except Exception:  # noqa: BLE001
        cuts = {}
    try:
        jd = judges(state, now)
    except Exception as e:  # noqa: BLE001 — a bad grader file never stops the page
        log(f"weekscore: judges skipped: {e}")
        jd = []

    def settle_day(day: date) -> date:
        """Expiries of `day` are done once its close has passed (and IBKR's snapshot after it says what's held)."""
        try:
            from .mcal import close_time
            ct = close_time(day) or __import__("datetime").time(16, 0)
        except Exception:  # noqa: BLE001
            ct = __import__("datetime").time(16, 0)
        et = now.astimezone(ET)
        after = et.date() > day or (et.date() == day and et.time() >= ct)
        fresh = _snap_fresh(x["snapshot"], now) if et.date() == day else True
        return day + timedelta(days=1) if after and fresh else day

    def one(day: date) -> dict:
        mk = {}
        if spy:
            try:
                from . import yardstick
                yi = yardstick.inputs(state, spy, day)
                y = yardstick.build(yi["fills"], yi["snapshot"], yi["closes"], spy, day, yi["betas"])
                wr = next((w for w in y.get("weeks") or [] if w.get("week") == monday(day).isoformat()), None)
                if wr:
                    mk = {k: (float(v) if isinstance(v, (int, float)) and math.isfinite(v) else None)
                          for k, v in dict(spyAtExposure=wr.get("market"), avgExposure=wr.get("avgExposure")).items()}
            except Exception as e:  # noqa: BLE001
                log(f"weekscore: SPY at your exposure skipped: {e}")
        return build(x["fills"], owner_of, x["snapshot"], x["closes"], day, spy=spy, switches=sw,
                     judges=jd, market=mk, cuts=cuts, now=now, settle_day=settle_day(day))

    doc = one(today)
    final = last_trading_day_of_week(today) and now.astimezone(ET).time() >= __import__("datetime").time(16, 5)
    doc["final"] = bool(final)
    doc["at"] = now.isoformat(timespec="seconds")
    d = _dir(state)
    with open(d / "run.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        _write(d / "doc.json", doc)
        _write(d / f"week-{doc['week']}.json", doc)
        if remote is not None:
            try:
                remote.publish("weekscore", doc)
            except Exception as e:  # noqa: BLE001
                log(f"weekscore: publish failed: {e}")
        due = []
        if not no_push:                 # a real run this week: its push is owed once the week is over
            try:
                (d / f"due-{doc['week']}.json").write_text(json.dumps(dict(at=doc["at"])))
            except OSError:
                pass
        # Friday's push only with a fresh IBKR snapshot (it decides which options that expired today are gone);
        # otherwise the next trading day's run sends the week, settled after the weekend
        fresh = _snap_fresh(x["snapshot"], now)
        if final and not fresh:          # the app must not call an unsettled week FINAL
            doc["final"] = False
            _write(d / "doc.json", doc)
            _write(d / f"week-{doc['week']}.json", doc)
            if remote is not None:
                try:
                    remote.publish("weekscore", doc)
                except Exception:  # noqa: BLE001
                    pass
        if (final and fresh or force_push) and not no_push:
            due.append(doc)
        elif final and not no_push:
            log("weekscore: IBKR snapshot not fresh — the week's push waits for the next trading day")
        prev = monday(today) - timedelta(days=7)
        if not (d / f"pushed-{prev.isoformat()}.json").exists() and (d / f"due-{prev.isoformat()}.json").exists():
            pd_ = one(_week_end(prev))                  # last week's push never went out: send it now
            pd_["final"], pd_["at"], pd_["late"] = True, doc["at"], True
            _write(d / f"week-{prev.isoformat()}.json", pd_)
            due.insert(0, pd_)
        for w in due:
            marker = d / f"pushed-{w['week']}.json"
            if no_push or remote is None or marker.exists():
                continue
            title, body = push_text(w)
            try:
                remote.alert(title, body, ticker="MARKET", priority="normal", kind="review", book="real",
                             push=True, route=False, action={})
            except Exception as e:  # noqa: BLE001 — tried again on the next run (or the next trading day)
                log(f"weekscore: push failed: {e}")
                continue
            try:
                marker.write_text(json.dumps(dict(at=doc["at"], title=title)))
            except OSError as e:
                log(f"weekscore: pushed, but the marker couldn't be written ({e}) — it may ring twice")
    log(f"weekscore {doc['week']}: {doc['totals']['week']:+.2f} realized, {len(doc['parts'])} parts"
        + (" (final)" if final else ""))
    return doc


def _write(p: Path, doc: dict):
    tmp = p.with_name(p.name + f".{__import__('os').getpid()}")
    tmp.write_text(json.dumps(doc, indent=1, allow_nan=False))
    tmp.replace(p)
