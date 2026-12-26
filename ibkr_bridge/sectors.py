"""The sector of a symbol: a fixed map for funds and well-known stocks, else Yahoo's sector from the fundamentals cache."""
from __future__ import annotations

from pathlib import Path


FUND_SECTORS = {
    "Index": {"SPY", "QQQ", "IWM", "DIA", "VOO", "VTI", "VT", "VXUS", "ACWI", "TQQQ", "UPRO", "SPX", "XSP", "NDX", "RUT"},
    "Crypto": {"IBIT", "ETHA", "FBTC", "BITO", "GBTC"},
    "Gold": {"GLD", "IAU"},
    "Bonds & cash": {"BIL", "SHV", "TLT", "IEF", "AGG", "BND", "TIP", "HYG"},
}
STOCK_SECTORS = {                   # the sector names are Yahoo's
    "Technology": {"AAPL", "MSFT", "NVDA", "CRM", "CSCO", "IBM"},
    "Communication Services": {"GOOGL", "VZ", "DIS"},
    "Consumer Cyclical": {"AMZN", "HD", "MCD", "NKE"},
    "Consumer Defensive": {"WMT", "KO", "PG"},
    "Financial Services": {"JPM", "V", "AXP", "GS", "TRV"},
    "Healthcare": {"JNJ", "UNH", "AMGN", "MRK"},
    "Industrials": {"CAT", "HON", "BA", "MMM"},
    "Energy": {"XOM", "CVX"},
    "Basic Materials": {"LIN", "NEM", "SHW"},
    "Utilities": {"NEE", "DUK"},
    "Real Estate": {"PLD", "AMT"},
}
_FIXED = {symbol: sector for table in (FUND_SECTORS, STOCK_SECTORS) for sector, symbols in table.items()
          for symbol in symbols}


def is_fund(symbol: str) -> bool:
    return _FIXED.get(str(symbol).upper()) in FUND_SECTORS


def stock_sector(symbol: str) -> str | None:
    """From the fixed map only."""
    return _FIXED.get(str(symbol).upper())


def sector_of(symbol: str, state_dir) -> str:
    symbol = str(symbol or "").upper()
    if symbol in _FIXED:
        return _FIXED[symbol]
    from .fundamentals import load_cache
    return (load_cache(Path(state_dir)).get(symbol) or {}).get("sector") or "Other"
