"""Daily prices from Yahoo, for the jobs that judge on completed days.

closes()   completed daily closes, cached per New York day
history()  two years of open, high, low, close and volume
frames()   the same as tables, prices not adjusted for dividends, cached per day
"""
from __future__ import annotations

import json
import os
import pickle
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .store import ET

FAIL_WAIT_S = 600          # a symbol Yahoo returned nothing for is asked again after 10 minutes, not on every order
FRAME_DAYS = 120           # how far back frames() goes


def ny_day(now: datetime | None = None) -> date:
    return (now or datetime.now(timezone.utc)).astimezone(ET).date()


def _table(df, symbol: str):
    return df[symbol] if getattr(df.columns, "nlevels", 1) > 1 else df


def _fetch(symbols: list[str]) -> dict[str, dict[str, float]]:
    import yfinance as yf
    df = yf.download(symbols, period="13mo", interval="1d", auto_adjust=True, progress=False, group_by="ticker",
                     threads=4, timeout=10)
    out: dict[str, dict[str, float]] = {}
    for s in symbols:
        try:
            out[s] = {str(i.date()): float(v) for i, v in _table(df, s)["Close"].dropna().items()}
        except Exception:  # noqa: BLE001
            out[s] = {}
    return out


def closes(state, symbols: list[str], day: date, fetch=None) -> dict[str, dict[str, float]]:
    """{symbol: {date: close}} of the days before `day`. A symbol Yahoo returned nothing for is not cached."""
    p = Path(state) / "closes" / f"closes-{day.isoformat()}.json"
    try:
        cache = json.loads(p.read_text()) if p.exists() else {}
    except Exception:  # noqa: BLE001
        cache = {}
    failed = cache.get("_failed") or {}                # symbol -> time of the last empty answer
    need = sorted({s for s in symbols if s and not cache.get(s) and time.time() - float(failed.get(s) or 0) > FAIL_WAIT_S})
    if need:
        try:
            got = (fetch or _fetch)(need)
        except Exception:  # noqa: BLE001
            got = {}
        for s in need:
            done = {d: v for d, v in (got.get(s) or {}).items() if d < day.isoformat()}
            if done:
                cache[s] = done
                failed.pop(s, None)
            else:
                failed[s] = time.time()
        cache["_failed"] = failed
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(cache))
            tmp.replace(p)
            for old in p.parent.glob("closes-*.json"):
                if old != p:
                    old.unlink(missing_ok=True)
        except OSError:
            pass
    return {s: cache.get(s) or {} for s in symbols}


def history(symbols: list[str]) -> dict:
    """{symbol: {d, o, h, l, c, v}}, two years, adjusted. A symbol with under 120 days is left out."""
    import yfinance as yf
    df = yf.download(symbols, period="2y", interval="1d", group_by="ticker", threads=6, progress=False,
                     auto_adjust=True)
    out = {}
    for s in symbols:
        try:
            x = _table(df, s).dropna()
            if len(x) < 120:
                continue
            out[s] = dict(d=[i.date().isoformat() for i in x.index],
                          **{k[0].lower(): [float(v) for v in x[k]] for k in ("Open", "High", "Low", "Close", "Volume")})
        except Exception:  # noqa: BLE001
            continue
    return out


def frames(symbols: list[str], state: Path, today: date) -> dict:
    """{symbol: table of Open, High, Low, Close by date}."""
    cache = Path(state) / "closes" / f"frames-{today.isoformat()}.pkl"
    try:
        have = pickle.loads(cache.read_bytes())
    except Exception:  # noqa: BLE001
        have = {}
    todo = [s for s in symbols if s not in have]
    if not todo:
        return have
    import pandas as pd
    import yfinance as yf
    start = (today - timedelta(days=FRAME_DAYS)).isoformat()
    for k in range(0, len(todo), 150):
        chunk = todo[k:k + 150]
        try:
            df = yf.download(chunk, start=start, auto_adjust=False, progress=False, threads=6, group_by="ticker")
        except Exception:  # noqa: BLE001
            continue
        for s in chunk:
            try:
                d = _table(df, s)[["Open", "High", "Low", "Close"]].dropna()
                d.index = [pd.Timestamp(i).date() for i in d.index]
                if len(d):
                    have[s] = d
            except Exception:  # noqa: BLE001
                continue
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(pickle.dumps(have))
        for old in cache.parent.glob("frames-*.pkl"):
            if old != cache:
                old.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass
    return have


def range_pct(closes: list[float], n: int = 14) -> float | None:
    """The average daily range as a share of the price, estimated from closes alone: 1.25 x the mean change."""
    v = [x for x in closes if x]
    if len(v) < 6:
        return None
    ch = [abs(b / a - 1) for a, b in zip(v[-n - 1:-1], v[-n:]) if a]
    return 1.25 * sum(ch) / len(ch) if ch else None
