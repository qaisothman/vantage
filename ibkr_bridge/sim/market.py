"""A made-up market.

Every price comes from a seed: the same seed gives the same prices on every machine. The symbols are real
tickers. The prices, the volumes and the history are invented.

`script` sets the price of a symbol on the simulated day, as points on the New York clock:
{"MSFT": [("09:30", 480), ("10:25", 479.5), ("10:26", 455)]}. The price moves in a straight line between two points and
stays at the last one.
"""
from __future__ import annotations

import zlib
from datetime import date, datetime, time, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from .. import mcal

ET = ZoneInfo("America/New_York")
DAY_START, DAY_MINUTES = time(4, 0), 960         # one price a minute, 04:00 to 20:00
OPEN_MIN, CLOSE_MIN = 330, 720                   # 09:30 and 16:00
HISTORY, AHEAD = 756, 30                         # sessions before and after the simulated day
KEEP_MINUTES = 60                                # sessions whose minutes are kept
MARKET_VOL, DRIFT = 0.008, 0.0006                # a day of the whole market
LEVELS = {"SPY": 600.0, "QQQ": 520.0, "IWM": 230.0, "MSFT": 480.0, "^VIX": 15.0, "^VIX3M": 17.0, "^TNX": 4.2,
          "^GSPC": 6000.0, "^SPX": 6000.0, "^VIX9D": 14.0, "^VVIX": 95.0, "^SKEW": 140.0, "^MOVE": 90.0, "GC=F": 4000.0,
          "CL=F": 65.0,
          "BTC-USD": 90000.0, "USDJPY=X": 150.0, "JPY=X": 150.0, "DX-Y.NYB": 100.0}
FEAR = ("^VIX", "^VIX3M", "^VIX9D", "^VVIX")     # these rise when the market falls


class Market:
    def __init__(self, seed: int, day: date, now: Callable[[], datetime], script: dict | None = None,
                 levels: dict | None = None):
        self.full = False                                # also option chains and earnings dates (yahoo.py)
        if not mcal.is_trading_day(day):
            raise ValueError(f"{day} is not a trading day")
        self.seed, self.day, self.now = seed, day, now
        self.levels = {**LEVELS, **(levels or {})}       # symbol -> yesterday's close
        self.script = {s.upper(): points for s, points in (script or {}).items()}
        back, d = [], day
        while len(back) < HISTORY:
            d -= timedelta(days=1)
            if mcal.is_trading_day(d):
                back.append(d)
        ahead = [mcal.trading_days_after(day, n) for n in range(1, AHEAD + 1)]
        self.days = [*reversed(back), day, *ahead]
        self.index = {d: i for i, d in enumerate(self.days)}
        self._market = self._rng("market").normal(DRIFT, MARKET_VOL, len(self.days))
        self._cache: dict[str, dict] = {}

    def _rng(self, name: str) -> np.random.Generator:
        return np.random.default_rng([self.seed, zlib.crc32(name.encode())])

    # ------------------------------------------------------------ prices
    def _load(self, sym: str) -> dict:
        """-> minutes (session x minute) for the last sessions, and a daily table with one row for each session."""
        if sym in self._cache:
            return self._cache[sym]
        r, n = self._rng(sym), len(self.days)
        level = self.levels.get(sym) or round(float(r.uniform(40, 400)), 2)
        index, currency = sym in ("SPY", "^GSPC", "^SPX"), sym.endswith("=X")
        vol = MARKET_VOL if index else 0.003 if currency else float(r.uniform(0.010, 0.024))
        own = r.normal(0, vol, n)
        if sym in FEAR:
            x = np.zeros(n)
            for i in range(1, n):
                x[i] = 0.9 * x[i - 1] - 4 * self._market[i] + 0.03 * own[i] / vol
        else:
            x = np.cumsum(self._market if index else own if currency else 0.9 * self._market + 0.8 * own)
        start = HISTORY - 1                               # the session before the simulated day closes at `level`
        close = level * np.exp(x - x[start])
        before = np.concatenate([[close[0]], close[:-1]])
        walk = np.cumsum(r.normal(0, vol / np.sqrt(CLOSE_MIN) * 0.8, (n, DAY_MINUTES)), axis=1)
        k = np.minimum(np.arange(DAY_MINUTES) / (CLOSE_MIN - 1), 1.0)
        end = walk[:, CLOSE_MIN - 1:CLOSE_MIN]
        minutes = np.round(before[:, None] * np.exp(walk - k * end + k * np.log(close / before)[:, None]), 2)
        volume = np.round(r.uniform(0.5, 1.5, (n, DAY_MINUTES)) * float(r.uniform(2e3, 4e4)))
        volume[:, :OPEN_MIN] *= 0.05
        volume[:, CLOSE_MIN:] *= 0.05
        if sym in self.script:
            minutes[self.index[self.day]] = self._scripted(self.script[sym])
        ends = np.array([minute_of(mcal.close_time(d)) for d in self.days])
        rows = [self._row(minutes[i, OPEN_MIN:e], volume[i, OPEN_MIN:e]) for i, e in enumerate(ends)]
        first = max(0, HISTORY - KEEP_MINUTES)
        out = self._cache[sym] = dict(first=first, minutes=minutes[first:].copy(), volume=volume[first:].copy(),
                                      daily=np.array(rows))
        return out

    def steer(self, sym: str, points: list) -> None:
        """Set the price from now on: [(minutes from now, price), ...]. What has traded stays as it is."""
        i, m = self._where()
        d = self._load(sym)
        row = d["minutes"][i - d["first"]]
        ahead = np.arange(DAY_MINUTES - m)
        row[m:] = np.round(np.interp(ahead, [0, *(at for at, _ in points)], [row[m], *(p for _, p in points)]), 2)
        end = minute_of(mcal.close_time(self.days[i]))
        d["daily"][i] = self._row(row[OPEN_MIN:end], d["volume"][i - d["first"], OPEN_MIN:end])

    @staticmethod
    def _scripted(points: list) -> np.ndarray:
        at = [minute_of(time.fromisoformat(t)) for t, _ in points]
        return np.round(np.interp(np.arange(DAY_MINUTES), at, [float(p) for _, p in points]), 2)

    @staticmethod
    def _row(p: np.ndarray, v: np.ndarray) -> tuple:
        return p[0], p.max(), p.min(), p[-1], v.sum()

    def price(self, sym: str) -> float:
        """The last trade at the simulated time."""
        i, m = self._where()
        d = self._load(sym)
        return float(d["minutes"][i - d["first"], m])

    def previous_close(self, sym: str) -> float:
        i, m = self._where()
        return float(self._load(sym)["daily"][i - 1, 3])

    def _where(self) -> tuple[int, int]:
        """(session, minute) of the last trade: at night and on a closed day, the end of the session before."""
        et = self.now().astimezone(ET)
        if et.date() in self.index and et.time() >= DAY_START:
            return self.index[et.date()], min(minute_of(et.time()), DAY_MINUTES - 1)
        d = et.date() - timedelta(days=1)
        while d not in self.index:
            d -= timedelta(days=1)
        return self.index[d], DAY_MINUTES - 1

    # ------------------------------------------------------------ bars
    def daily(self, sym: str, since: date) -> pd.DataFrame:
        """One row for each session. The row of a running session holds what has traded so far."""
        i, m = self._where()
        d = self._load(sym)
        rows = d["daily"][:i + 1].copy()
        end = min(m + 1, minute_of(mcal.close_time(self.days[i])))
        if end > OPEN_MIN:
            j = i - d["first"]
            rows[i] = self._row(d["minutes"][j, OPEN_MIN:end], d["volume"][j, OPEN_MIN:end])
        else:
            rows = rows[:i]                               # before the open there is no row for today
        index = pd.DatetimeIndex([pd.Timestamp(x) for x in self.days[:len(rows)]], name="Date").tz_localize(ET)
        f = pd.DataFrame(rows, columns=["Open", "High", "Low", "Close", "Volume"], index=index)
        return f[f.index >= pd.Timestamp(since, tz=ET)]

    def intraday(self, sym: str, since: date, minutes: int, extended: bool) -> pd.DataFrame:
        i, m = self._where()
        d = self._load(sym)
        rows, index = [], []
        for s in range(max(d["first"], self.index_after(since)), i + 1):
            day, j = self.days[s], s - d["first"]
            lo, hi = (0, DAY_MINUTES) if extended else (OPEN_MIN, minute_of(mcal.close_time(day)))
            hi = min(hi, m + 1) if s == i else hi
            for a in range(lo, hi, minutes):
                b = min(a + minutes, hi)
                rows.append(self._row(d["minutes"][j, a:b], d["volume"][j, a:b]))
                index.append(datetime.combine(day, DAY_START, ET) + timedelta(minutes=a))
        return pd.DataFrame(rows, columns=["Open", "High", "Low", "Close", "Volume"], dtype=float,
                            index=pd.DatetimeIndex(index, name="Datetime", **({} if index else {"tz": ET})))

    def index_after(self, d: date) -> int:
        """The first session on or after `d`."""
        return next((i for i, x in enumerate(self.days) if x >= d), len(self.days))

    def session_back(self, n: int) -> date:
        """The first of the last `n` sessions."""
        return self.days[max(0, self._where()[0] - n + 1)]


def minute_of(t: time) -> int:
    return (t.hour - DAY_START.hour) * 60 + t.minute


# ------------------------------------------------------------------ the live quote file
def feed(state, market: Market, exchange, symbols) -> None:
    """One step of the price stream: send the prices to the simulated IBKR and write what stream.py writes."""
    from types import SimpleNamespace

    from .. import stream
    lines, now = {}, market.now()
    for s in symbols:
        yahoo = {"VIX": "^VIX", "VIX3M": "^VIX3M"}.get(s, s)
        exchange.tick(s, market.price(yahoo))
        q, day = exchange.quotes[s], market.daily(yahoo, market.session_back(1))
        lines[s] = SimpleNamespace(last=q.last, bid=q.bid, ask=q.ask, close=market.previous_close(yahoo), time=now,
                                   high=float(day["High"].iloc[-1]) if len(day) else q.last,
                                   low=float(day["Low"].iloc[-1]) if len(day) else q.last)
    stream._write(state / "stream" / "quotes.json", {"ts": now.timestamp(), "quotes": stream.snapshot(lines, now)})
