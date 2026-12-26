"""Runs the chart read (mtf.py) for the symbols the account cares about and publishes the document 'analysis'.

Symbols    the index funds, the swing desk's watch list (holdings included), the app's watch list, and every symbol asked
           for in the app or the chat in the last KEEP_ASKED days
Daily      Yahoo, five years, cached per day; the last sessions again on every run
Hourly     IBKR, 30 days of regular hours, for the 4-hour and the 1-hour chart
Market     the index funds' reads, the VIX and the market status
On demand  bridge_requests kind 'analyze' -> request(): one symbol now
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

from . import mtf
from .store import ET, now_utc

INDEXES = ("SPY", "QQQ", "IWM", "DIA")
KEEP_ASKED = 14
MIN_DAYS = 60                        # a symbol with fewer daily bars is left out
CLIENT_ID = 33


def _load(p: Path, default):
    try:
        return json.loads(p.read_text())
    except Exception:  # noqa: BLE001
        return default


def _save(p: Path, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, default=str))


def _frame(df, s: str, n: int):
    multi = getattr(df.columns, "nlevels", 1) > 1              # yfinance 1.x: MultiIndex even for one ticker
    return (df[s] if multi or n > 1 else df).dropna(subset=["Open", "High", "Low", "Close"])


def merge_tail(row: dict, tail: dict) -> dict:
    """Replace / append the last few sessions (pure). Both {d, o, h, l, c, v}, dates ascending."""
    out = {k: list(row[k]) for k in ("d", "o", "h", "l", "c", "v")}
    pos = {ds: i for i, ds in enumerate(out["d"][-15:], start=len(out["d"]) - len(out["d"][-15:]))}
    for j, ds in enumerate(tail["d"]):
        if ds in pos:
            for k in ("o", "h", "l", "c", "v"):
                out[k][pos[ds]] = tail[k][j]
        elif ds > out["d"][-1]:
            out["d"].append(ds)
            for k in ("o", "h", "l", "c", "v"):
                out[k].append(tail[k][j])
    return {**row, **out}


def daily_bars(symbols: list[str], sdir: Path, today: date, log=print) -> dict:
    """Five years of daily bars, not adjusted for dividends: a chart shows the traded prices. The full history once a day,
    the last five sessions on every run."""
    import yfinance as yf
    cache = _load(sdir / "daily.json", {})

    def pack(d):
        return dict(d=[x.date().isoformat() for x in d.index], o=[float(x) for x in d["Open"]],
                    h=[float(x) for x in d["High"]], l=[float(x) for x in d["Low"]],
                    c=[float(x) for x in d["Close"]], v=[float(x) for x in d["Volume"].fillna(0)])
    full = [s for s in symbols if (cache.get(s) or {}).get("_day") != today.isoformat()]
    tail = [s for s in symbols if s in cache and s not in full]

    def download(names, period, keep):
        for k in range(0, len(names), 100):
            chunk = names[k:k + 100]
            try:
                df = yf.download(chunk, period=period, interval="1d", group_by="ticker", threads=6, progress=False,
                                 auto_adjust=False)
            except Exception as e:  # noqa: BLE001
                log(f"analysis: daily download failed: {e}")
                continue
            for s in chunk:
                try:
                    keep(s, _frame(df, s, len(chunk)))
                except Exception:  # noqa: BLE001
                    continue

    def keep_history(s, d):
        if len(d) >= MIN_DAYS:
            cache[s] = dict(_day=today.isoformat(), **pack(d))

    def keep_tail(s, d):
        if len(d):
            cache[s] = merge_tail(cache[s], pack(d))
    download(full, "5y", keep_history)
    download(tail, "5d", keep_tail)
    if full or tail:
        _save(sdir / "daily.json", cache)
    return {s: cache[s] for s in symbols if s in cache}


def partial_flags(daily: dict, now: datetime) -> dict:
    """Is the last daily / weekly / monthly bar still forming? Holidays are ignored. (pure)"""
    now = now.astimezone(ET)
    td, closed = now.date(), now.hour >= 16
    last = daily["d"][-1] if daily.get("d") else ""
    day = last == td.isoformat() and td.weekday() < 5 and not closed
    wk_last = date.fromisoformat(last).isocalendar()[:2] if last else None
    week_over = td.weekday() >= 5 or (td.weekday() == 4 and closed)
    week = wk_last == td.isocalendar()[:2] and not week_over
    rest = [td + timedelta(days=i) for i in range(1, 7) if (td + timedelta(days=i)).month == td.month]
    month_over = not any(x.weekday() < 5 for x in rest) and (td.weekday() >= 5 or closed)
    month = last[:7] == td.isoformat()[:7] and not month_over
    return dict(D=day, W=week, M=month)


def hourly_bars(cfg, symbols: list[str], log=print) -> dict:
    """{sym: {d: ['YYYY-MM-DD HH:MM'], o,h,l,c,v}} 30 days of 1-hour RTH bars from IBKR (read-only)."""
    from . import ibkr_data as idt
    from ib_async import Stock
    out = {}
    try:
        ib = idt.connect(cfg, client_id=CLIENT_ID)
    except Exception as e:  # noqa: BLE001
        log(f"analysis: IBKR not reachable for hourly bars ({e})")
        return out
    try:
        for s in symbols:
            try:
                q = ib.qualifyContracts(Stock(s.replace("-", " "), "SMART", "USD"))
                if not q or q[0] is None:
                    continue
                bars = ib.reqHistoricalData(q[0], endDateTime="", durationStr="30 D", barSizeSetting="1 hour",
                                            whatToShow="TRADES", useRTH=True, formatDate=2, timeout=20)
                if not bars:
                    continue
                b = dict(d=[], o=[], h=[], l=[], c=[], v=[])
                for x in bars:
                    t = x.date.astimezone(ET) if hasattr(x.date, "astimezone") else x.date
                    b["d"].append(t.strftime("%Y-%m-%d %H:%M")); b["o"].append(float(x.open)); b["h"].append(float(x.high))
                    b["l"].append(float(x.low)); b["c"].append(float(x.close)); b["v"].append(float(max(x.volume, 0)))
                out[s] = b
            except Exception as e:  # noqa: BLE001
                log(f"analysis: hourly {s}: {e}")
    finally:
        ib.disconnect()
    return out


def universe(root: Path) -> list[str]:
    from .swingdesk import watch_list
    cutoff = (date.today() - timedelta(days=KEEP_ASKED)).isoformat()
    asked = [s for s, day in _load(root / "analysis" / "extra.json", {}).items() if day >= cutoff]
    names = (s.upper() for s in (*INDEXES, *watch_list(root), *asked))
    return list(dict.fromkeys(s for s in names if s.replace("-", "").isalnum()))        # US stocks and funds only


def analyze_symbols(cfg, symbols: list[str], root: Path, today: date, log=print) -> dict:
    daily = daily_bars(symbols, root / "analysis", today, log)
    hourly = hourly_bars(cfg, list(daily), log)
    now = datetime.now(ET)
    out = {}
    for s, bars in daily.items():
        try:
            out[s] = mtf.analyze(s, bars, hourly.get(s), partial_flags(bars, now))
        except Exception as e:  # noqa: BLE001
            log(f"analysis {s}: {e}")
    return out


def market(syms: dict, root: Path) -> dict:
    """The index funds together: their reads, the mean of their gauges, the VIX and the market status."""
    regime = _load(root / "pulse" / "regime.json", {})
    vix = (_load(root / "pulse" / "doc.json", {}).get("vix") or {}).get("level")
    reads = {s: syms[s] for s in INDEXES if s in syms}
    stocks = [a["bias"] for s, a in syms.items() if s not in INDEXES]
    gauge = round(sum(a["sentiment"]["gauge"] for a in reads.values()) / len(reads)) if reads else 50
    notes = [f"{s}: {a['bias']}" for s, a in reads.items()]
    if vix:
        notes.append(f"VIX {vix:.1f}")
    if stocks:
        up = sum("uptrend" in bias for bias in stocks)
        notes.append(f"{up} of {len(stocks)} stocks in an uptrend")
    return dict(indexes={s: dict(bias=a["bias"], score={t: r["score"] for t, r in a["timeframes"].items()})
                         for s, a in reads.items()},
                status=regime.get("state"), statusAction=regime.get("action"),
                sentiment=dict(gauge=gauge, label=mtf.gauge_word(gauge)), notes=notes)


def run(cfg, remote=None, now: datetime | None = None, log=print, only: list[str] | None = None) -> dict:
    now = now or now_utc()
    root = cfg.state_path
    path = root / "analysis" / "doc.json"
    doc = _load(path, {"symbols": {}})
    syms = only or universe(root)
    res = analyze_symbols(cfg, syms, root, now.astimezone(ET).date(), log)
    doc["symbols"] = {**doc["symbols"], **res}
    if not only:                                     # a full run drops the names that left the list
        doc["symbols"] = {s: a for s, a in doc["symbols"].items() if s in syms}
    doc["asOf"] = now.isoformat(timespec="minutes")
    doc["market"] = market(doc["symbols"], root)
    _save(path, doc)
    if remote is not None:
        remote.publish("analysis", doc)
    log(f"analysis: {len(res)} symbol(s) read" + (f" ({', '.join(only)})" if only else ""))
    return doc


def request(cfg, remote, symbol: str, log=print) -> str:
    """Reads one symbol now and keeps it in the list for KEEP_ASKED days."""
    s = symbol.upper().strip()
    if not s or len(s) > 10 or not s.replace("-", "").isalnum():
        raise ValueError(f"'{symbol}' isn't a ticker")
    extra = _load(cfg.state_path / "analysis" / "extra.json", {})
    extra[s] = date.today().isoformat()
    _save(cfg.state_path / "analysis" / "extra.json", extra)
    doc = run(cfg, remote, log=log, only=[s])
    a = doc["symbols"].get(s)
    if not a:
        raise ValueError(f"no price history found for {s}")
    return f"{s}: {a['bias']}"
