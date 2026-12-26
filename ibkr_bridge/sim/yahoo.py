"""The made-up market behind the functions of `yfinance` that the code calls.

Prices and volumes only. There is no company data and no news, so a rule that needs one of them sees the same as on a
day when Yahoo has nothing. With `market.full` (the iPhone app is connected) the index funds have option chains and the
companies have earnings dates.
"""
from __future__ import annotations

import math
import re
import types
import zlib
from datetime import date, timedelta

import numpy as np
import pandas as pd

from ..sectors import is_fund, stock_sector
from .market import ET, Market


def _since(market: Market, period: str | None, start) -> date:
    if start is not None:
        return pd.Timestamp(start).date()
    p = period or "1mo"
    if p in ("max", "ytd"):
        return market.days[0] if p == "max" else date(market.day.year, 1, 1)
    n, unit = re.fullmatch(r"(\d+)(d|wk|mo|y)", p).groups()
    if unit == "d":
        return market.session_back(int(n))
    today = market.now().astimezone(ET).date()
    return today - timedelta(days=round(int(n) * {"wk": 7, "mo": 30.44, "y": 365.25}[unit]))


def _bars(market: Market, sym: str, period, start, interval: str, prepost: bool, auto_adjust: bool) -> pd.DataFrame:
    since = _since(market, period, start)
    if interval == "1d":
        f = market.daily(sym, since)
    else:
        n, unit = re.fullmatch(r"(\d+)(m|h)", interval).groups()
        f = market.intraday(sym, since, int(n) * (60 if unit == "h" else 1), prepost)
    return f if auto_adjust else f.assign(**{"Adj Close": f["Close"]})


# ------------------------------------------------------------------ options
STEPS = {"SPY": 2, "QQQ": 2, "IWM": 1, "^SPX": 20}                 # symbol -> distance between two strikes
OPEN_MINUTES = 390


def _expirations(market: Market) -> list[date]:
    """Every session of the next two weeks, then each Friday."""
    today = market.now().astimezone(ET).date()
    ahead = [d for d in market.days if d >= today]
    return ahead[:10] + [d for d in ahead[10:] if d.weekday() == 4]


def _worth(px: float, k: float, years: float, iv: float, call: bool) -> float:
    """Black-Scholes, without interest."""
    s = iv * math.sqrt(years)
    d1 = math.log(px / k) / s + s / 2
    n = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))  # noqa: E731
    value = px * n(d1) - k * n(d1 - s)
    return value if call else value - px + k


def _side(market: Market, sym: str, expiry: date, call: bool) -> pd.DataFrame:
    now, px, step = market.now().astimezone(ET), market.price(sym), STEPS[sym]
    years = max((expiry - now.date()).days, 0.3) / 365
    minutes = (now - now.replace(hour=9, minute=30, second=0, microsecond=0)).total_seconds() / 60
    part = min(max(minutes / OPEN_MINUTES, 0), 1)
    r = np.random.default_rng([market.seed, zlib.crc32(f"{sym}{expiry}{call}".encode())])
    rows = []
    for k in np.arange(math.ceil(px * 0.88 / step) * step, px * 1.12, step):
        away = k / px - 1
        iv = 0.14 + max(-away, 0) * 0.9 + max(away, 0) * 0.2
        mid = max(_worth(px, k, years, iv, call), 0.01)
        near = math.exp(-((away - (0.02 if call else -0.03)) / 0.04) ** 2)
        held = int(r.uniform(2000, 9000) * near * (4 if k % (step * 5) == 0 else 1))
        traded = int(held * r.uniform(0.4, 1.2) * part)
        rows.append(dict(strike=float(k), bid=round(mid * 0.99, 2), ask=round(mid * 1.01, 2) + 0.01,
                         lastPrice=round(mid * 1.01, 2),
                         impliedVolatility=iv, openInterest=held, volume=traded, lastTradeDate=pd.Timestamp(now)))
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ earnings
def _reports(market: Market, sym: str) -> list[date]:
    """One report every 13 weeks, on a trading day: the last eight and the next one, which is 2 to 85 days away."""
    n = 2 + zlib.crc32(sym.encode()) % 83
    days = [market.now().astimezone(ET).date() + timedelta(days=n - 91 * i) for i in range(9)]
    return [next((d for d in market.days if d >= day), day) for day in days]


def _company(sym: str) -> bool:
    return bool(stock_sector(sym)) and not is_fund(sym)


def module(market: Market) -> types.ModuleType:
    """-> an object to put in the place of the `yfinance` module."""

    def download(tickers, start=None, end=None, period=None, interval="1d", group_by="column", auto_adjust=True,
                 prepost=False, **_):
        syms = tickers.replace(",", " ").split() if isinstance(tickers, str) else list(tickers)
        frames = {s.upper(): _bars(market, s.upper(), period, start, interval, prepost, auto_adjust) for s in syms}
        if interval == "1d":                              # yfinance: daily rows carry no time zone
            frames = {s: f.tz_localize(None) for s, f in frames.items()}
        out = pd.concat(frames, axis=1, names=["Ticker", "Price"])
        if end is not None:
            out = out[out.index < pd.Timestamp(end, tz=out.index.tz)]
        return out if group_by == "ticker" else out.swaplevel(0, 1, axis=1).sort_index(axis=1)

    class Ticker:
        news = ()

        def __init__(self, symbol: str, **_):
            self.ticker, self.info, self.calendar = symbol.upper(), {}, {}
            self.options, self._reports = (), []
            if market.full and self.ticker in STEPS:
                self.options = tuple(d.isoformat() for d in _expirations(market))
            if market.full and _company(self.ticker):
                self._reports = _reports(market, self.ticker)
                self.calendar = {"Earnings Date": [self._reports[0]], "Earnings Average": None}

        def option_chain(self, expiry: str):
            e = date.fromisoformat(expiry)
            return types.SimpleNamespace(calls=_side(market, self.ticker, e, True),
                                         puts=_side(market, self.ticker, e, False))

        def get_earnings_dates(self, limit: int = 12):
            at = pd.DatetimeIndex([pd.Timestamp(d, tz=ET) + pd.Timedelta(hours=16) for d in self._reports[:limit]])
            return pd.DataFrame({"Reported EPS": [math.nan] + [1.0] * (len(at) - 1)} if len(at) else {}, index=at)

        def history(self, period=None, interval="1d", start=None, end=None, prepost=False, auto_adjust=True, **_):
            f = _bars(market, self.ticker, period, start, interval, prepost, auto_adjust)
            return f if end is None else f[f.index < pd.Timestamp(end, tz=ET)]

        def __getattr__(self, name):
            raise AttributeError(f"the made-up market has no {name} for {self.ticker}")

    m = types.ModuleType("yfinance", __doc__)
    m.download, m.Ticker = download, Ticker
    m.screen = lambda *a, **k: {"quotes": []}
    m.set_tz_cache_location = lambda *a, **k: None
    return m
