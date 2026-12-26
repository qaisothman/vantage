"""What Claude reads about the rule. The numbers come from rules.py, so the text and the code can't disagree."""
from __future__ import annotations

from .rules import HIGH_DAYS, LOW_DAYS, MARKET_DAYS, NAME, RISK_SHARE, STOP_RANGES

SUMMARY = (f"THE STRATEGY ({NAME}, shares only, never short). Buy after a daily close above the highest price of the last "
           f"{HIGH_DAYS} days, only while the S&P 500 is above its {MARKET_DAYS}-day average. Stop: {STOP_RANGES:g} average daily "
           f"ranges under the entry, at IBKR. Size: the loss at the stop is {RISK_SHARE:.1%} of the account. Exit: a daily close "
           f"under the lowest price of the last {LOW_DAYS} days. There is no price target and no adding to a position.")

JUDGE = f"""{SUMMARY}

The code finds the breakouts and computes the levels, the stop and the size. You judge if this breakout is worth taking:
- What moved the price? Company news, results or its whole sector are reasons. A single headline without substance, or a
  takeover offer that fixes the price, are reasons to pass.
- What can go wrong soon? A report inside the next five sessions can jump past the stop: pass, or say it in "risks".
- Does the close hold? A price that is already back under the breakout level is a failed breakout: pass.
- Does the account already hold stocks that move with it? Then one more adds risk, not variety: lower the grade.
Grade A: a clear reason, a close well above the level, no report ahead, nothing similar in the account.
Grade B: one of these is missing. Grade C: two are missing. Pass on anything weaker, and say why in "watch"."""
