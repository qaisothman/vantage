"""The example rule, in shares and for rising prices only.

  market   new buys only while the S&P 500 (SPY) closed above its 200-day average
  setup    the last close is above the highest price of the 20 days before it
  entry    at the market price of the next session
  stop     two average daily ranges under the entry; it rests at IBKR
  size     the loss at the stop is 0.5% of the account
  exit     a daily close under the lowest price of the 10 days before it

Pure functions of finished daily bars: no network, no files, no clock.
"""
from __future__ import annotations

from dataclasses import dataclass

NAME = "20-day breakout"
MARKET = "SPY"
# two large companies of each sector
WATCHLIST = ("AAPL", "MSFT", "GOOGL", "VZ", "AMZN", "HD", "WMT", "KO", "JPM", "V", "JNJ", "UNH", "CAT", "HON", "XOM", "CVX",
             "LIN", "NEM", "NEE", "DUK", "PLD", "AMT")
MARKET_DAYS, HIGH_DAYS, LOW_DAYS, RANGE_DAYS = 200, 20, 10, 14
STOP_RANGES = 2.0
RISK_SHARE = 0.005


@dataclass(frozen=True)
class Bars:
    """Finished daily sessions, the oldest first."""
    high: tuple[float, ...]
    low: tuple[float, ...]
    close: tuple[float, ...]

    def __len__(self) -> int:
        return len(self.close)


@dataclass(frozen=True)
class Setup:
    """A stock on its last close. `ready` = the rule allows a buy, apart from the market filter."""
    ready: bool
    breakout: float           # the price that the close had to pass
    daily_range: float        # the average daily range, in dollars
    exit: float               # a daily close under this price ends the trade


def market_open(market: Bars) -> bool | None:
    """Does the market filter allow new buys? None = too little history to say, which counts as no."""
    if len(market) < MARKET_DAYS:
        return None
    return market.close[-1] > sum(market.close[-MARKET_DAYS:]) / MARKET_DAYS


def average_range(bars: Bars, days: int = RANGE_DAYS) -> float:
    """The mean true range: the day's high to low, or from the close before it when that is further."""
    h, l, c = bars.high, bars.low, bars.close
    ranges = [max(h[i], c[i - 1]) - min(l[i], c[i - 1]) for i in range(len(bars) - days, len(bars))]
    return sum(ranges) / days


def exit_line(bars: Bars) -> float:
    return min(bars.low[-LOW_DAYS:])


def setup(bars: Bars) -> Setup | None:
    """None = too little history."""
    if len(bars) < HIGH_DAYS + 1:
        return None
    breakout = max(bars.high[-HIGH_DAYS - 1:-1])
    return Setup(ready=bars.close[-1] > breakout, breakout=round(breakout, 2), daily_range=average_range(bars),
                 exit=round(exit_line(bars), 2))


def stop(entry: float, daily_range: float) -> float:
    return round(entry - STOP_RANGES * daily_range, 2)


def shares(account: float, entry: float, stop_at: float) -> int:
    """How many shares lose RISK_SHARE of the account between the entry and the stop."""
    return int(account * RISK_SHARE / (entry - stop_at)) if entry > stop_at else 0
