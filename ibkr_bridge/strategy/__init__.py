"""Everything that decides what to trade. The rest of the system asks this folder and does not know the rule.

The rule here is an example: a breakout from a 20-day high, a well-known published rule. It was not tested for this
repository and nobody trades it. Replace the folder with your own rule and keep the names below.

  rules.py   the watch list, the market filter, the setup, the stop, the size and the exit
  text.py    what Claude reads: how to judge a setup, and the rule in a few lines
  cases.py   ten cases that test Claude's judgement on this rule
"""
from __future__ import annotations

from .rules import MARKET, NAME, WATCHLIST, Bars, Setup, exit_line, market_open, setup, shares, stop
from .text import JUDGE, SUMMARY

__all__ = ["JUDGE", "MARKET", "NAME", "SUMMARY", "WATCHLIST", "Bars", "Setup", "exit_line", "market_open", "setup", "shares",
           "stop"]
