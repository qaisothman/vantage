"""The market indicators board: widely followed measures of volatility, credit, breadth, risk appetite, rates and trend.

Every row is judged by one rule: the percentile of today's value among its own last YEARS years, counted from the calm end.
Under 20% is calm, up to 80% normal, up to 95% a warning, above that extreme. The zones describe how unusual a value is.
They don't forecast anything and they never hold an order back.

run() -> .state/indicators/doc.json and bridge_docs 'indicators', with the economy rows of macro.py. An indicator that enters
the extreme zone is pushed, at most MAX_PUSHES a day.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .store import ET

YEARS = 10
MIN_POINTS = 24                     # a shorter series has no percentile worth showing
ZONES = ((0.20, "calm", "normal"), (0.80, "normal", "normal"), (0.95, "warning", "warn"))   # below: zone, tone
TOP_ZONE = ("extreme", "danger")
MAX_PUSHES = 3
MONTH, QUARTER, YEAR = 21, 63, 252          # sessions
HIGH, LOW = "high", "low"           # which end of a measure is the stressed one
ECONOMY = "Economy"
GROUPS = (ECONOMY, "Volatility", "Credit", "Breadth", "Risk appetite", "Rates & dollar", "Trend")
TICKERS = ("SPY", "^VIX", "^VIX3M", "^VVIX", "^SKEW", "^MOVE", "RSP", "IWM", "HYG", "IEF", "XLY", "XLP", "HG=F", "GC=F",
           "BTC-USD", "^TNX", "DX-Y.NYB", "JPY=X", "CL=F")


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return d


def _save(p: Path, d):
    Path(p).parent.mkdir(parents=True, exist_ok=True)
    Path(p).write_text(json.dumps(d))


def _download():
    import yfinance as yf
    return yf.download(list(TICKERS), period=f"{YEARS}y", progress=False, auto_adjust=True, threads=6)["Close"]


# ------------------------------------------------------------------ the rule
def zone_of(pct: float, stress: str) -> tuple[str, str]:
    """(zone, tone) of a percentile between 0 and 1."""
    p = pct if stress == HIGH else 1 - pct
    return next(((zone, tone) for below, zone, tone in ZONES if p < below), TOP_ZONE)


def row(key: str, name: str, group: str, values, unit: str, stress: str, explain: str, **more) -> dict | None:
    """One line of the board from a pandas Series of values, oldest first."""
    values = values.dropna()
    if len(values) < MIN_POINTS:
        return None
    now = float(values.iloc[-1])
    pct = float((values.iloc[:-1] < now).mean())
    zone, tone = zone_of(pct, stress)
    return dict(key=key, name=name, group=group, value=round(now, 3), unit=unit, zone=zone, tone=tone, pct=round(pct, 3),
                says=f"Higher than {pct:.0%} of the values since {values.index[0].year}.", explain=explain, **more)


# ------------------------------------------------------------------ the measures
def _change(s, n: int):
    return (s / s.shift(n) - 1) * 100


def _from_average(s, n: int):
    return (s / s.rolling(n).mean() - 1) * 100


MEASURES = (
    ("vix", "VIX", "Volatility", lambda d: d["^VIX"], "", HIGH, "The volatility of the S&P 500 that options price."),
    ("term", "VIX ÷ VIX3M", "Volatility", lambda d: d["^VIX"] / d["^VIX3M"], "x", HIGH,
     "One-month against three-month volatility. Above 1, options price more movement now than later."),
    ("vvix", "VVIX", "Volatility", lambda d: d["^VVIX"], "", HIGH, "The expected volatility of the VIX itself."),
    ("skew", "SKEW", "Volatility", lambda d: d["^SKEW"], "", HIGH, "The price of protection against a very large fall."),
    ("move", "MOVE", "Volatility", lambda d: d["^MOVE"], "", HIGH, "The expected volatility of US Treasuries."),
    ("credit", "High-yield bonds against Treasuries, 1 month", "Credit",
     lambda d: _change(d["HYG"] / d["IEF"], MONTH), "%", LOW,
     "HYG ÷ IEF. It falls when lenders ask more for risky loans."),
    ("rsp", "Average stock against the S&P 500, 3 months", "Breadth",
     lambda d: _change(d["RSP"] / d["SPY"], QUARTER), "%", LOW,
     "RSP ÷ SPY. It falls when the largest companies carry the index."),
    ("small", "Small companies against the S&P 500, 3 months", "Breadth",
     lambda d: _change(d["IWM"] / d["SPY"], QUARTER), "%", LOW, "IWM ÷ SPY."),
    ("cons", "Wants against needs, 3 months", "Risk appetite", lambda d: _change(d["XLY"] / d["XLP"], QUARTER), "%", LOW,
     "XLY ÷ XLP: consumer discretionary against consumer staples."),
    ("cu_au", "Copper ÷ gold, 3 months", "Risk appetite", lambda d: _change(d["HG=F"] / d["GC=F"], QUARTER), "%", LOW,
     "An industrial metal against a safe one."),
    ("btc", "Bitcoin from its 200-day average", "Risk appetite", lambda d: _from_average(d["BTC-USD"], 200), "%", LOW,
     "The trend of a speculative asset."),
    ("tnx", "10-year yield, 1-month change", "Rates & dollar",
     lambda d: (d["^TNX"] - d["^TNX"].shift(MONTH)) * 100, "bp", HIGH,
     "How fast long-term interest rates rise."),
    ("dollar", "Dollar index, 3 months", "Rates & dollar", lambda d: _change(d["DX-Y.NYB"], QUARTER), "%", HIGH,
     "The dollar against six other currencies."),
    ("yen", "Dollar in yen, 1 month", "Rates & dollar", lambda d: _change(d["JPY=X"], MONTH), "%", LOW,
     "It falls when the yen gets stronger."),
    ("oil", "Oil, 1 month", "Rates & dollar", lambda d: _change(d["CL=F"], MONTH), "%", HIGH, "The price of US crude oil."),
    ("spy200", "SPY from its 200-day average", "Trend", lambda d: _from_average(d["SPY"], 200), "%", LOW,
     "The long-term trend of the S&P 500."),
    ("drawdown", "SPY from its 52-week high", "Trend",
     lambda d: (d["SPY"] / d["SPY"].rolling(YEAR).max() - 1) * 100, "%", LOW,
     "How far the S&P 500 is under its high."),
)


# ------------------------------------------------------------------ the job
def run(cfg, remote=None, now: datetime | None = None, log=print, fetch=None, alert: bool = True) -> dict:
    from . import macro
    now = (now or datetime.now(ET)).astimezone(ET)
    folder = Path(cfg.state_path) / "indicators"
    prices = (fetch or _download)().sort_index()
    # crypto also trades at weekends: keep the sessions only
    prices = prices[[d.weekday() < 5 for d in prices.index]].ffill(limit=5)
    rows = []
    for key, name, group, values, unit, stress, explain in MEASURES:
        try:
            rows.append(row(key, name, group, values(prices), unit, stress, explain))
        except Exception as e:  # noqa: BLE001
            log(f"indicator {key}: {e}")
    rows = [r for r in rows if r] + macro.board(cfg.state_path, log=log)
    unusual = _unusual(rows)
    headline = f"{len(unusual)} of {len(rows)} measures are outside their usual range" + (
        ": " + ", ".join(f"{r['name']} ({r['zone']})" for r in unusual[:4]) if unusual else "") + "."
    doc = dict(asOf=now.isoformat(timespec="minutes"), headline=headline, rows=rows, groups=list(GROUPS),
               note=f"Zones come from the percentile of each value in its last {YEARS} years, counted from the calm end: "
                    "calm under 20%, normal to 80%, warning to 95%, extreme above. They describe, they don't forecast.")
    _save(folder / "doc.json", doc)
    if remote is not None:
        remote.publish("indicators", doc)
    _push(folder / "state.json", rows, now, remote if alert else None, log)
    log(f"indicators: {headline}")
    return doc


def _unusual(rows: list[dict]) -> list[dict]:
    """The rows in the warning or the extreme zone, extreme first."""
    return sorted((r for r in rows if r["tone"] != "normal"), key=lambda r: r["zone"] != TOP_ZONE[0])


def _push(path: Path, rows: list[dict], now: datetime, remote, log) -> None:
    st = _load(path, {})
    today = now.date().isoformat()
    sent = st.get("pushes", 0) if st.get("day") == today else 0
    before = st.get("zones") or {}
    for r in rows:
        entered = r["zone"] == TOP_ZONE[0] and before.get(r["key"]) not in (None, r["zone"])
        if entered and remote is not None and sent < MAX_PUSHES:
            try:
                remote.alert(f"{r['name']}: {r['zone']}", f"Now {r['value']}{r['unit']}. {r['says']} {r['explain']}",
                             "MARKET", "normal", "market", defer=True)
                sent += 1
            except Exception as e:  # noqa: BLE001
                log(f"indicator push failed: {e}")
    _save(path, dict(day=today, pushes=sent, zones={**before, **{r["key"]: r["zone"] for r in rows}}))


def lines_of(rows: list[dict], n: int) -> list[str]:
    """For Claude: the rows outside their usual range, and how many there are."""
    if not rows:
        return []
    unusual = _unusual(rows)
    return [f"{len(unusual)} of {len(rows)} measures are outside their usual range."] + [
        f"{r['name']}: {r['value']}{r['unit']}, {r['zone']}. {r['says']}" for r in unusual[:n]]


def summary_lines(state: Path, n: int = 8) -> list[str]:
    rows = _load(Path(state) / "indicators" / "doc.json", {}).get("rows") or []
    return lines_of([r for r in rows if r["group"] != ECONOMY], n)
