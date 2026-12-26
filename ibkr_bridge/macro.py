"""US economic data from FRED (St. Louis Fed): free, no key, the public CSV endpoint, cached per series and day.

board()   the economy rows of the indicators board, judged by the board's one percentile rule (indicators.py)
lookup()  any series by its FRED id or a plain name (ALIASES), for Claude's tool get_macro

Most FRED series are today's revised numbers, not the first release.
"""
from __future__ import annotations

import io
import json
import pickle
import urllib.request
from datetime import date
from pathlib import Path

from .indicators import ECONOMY, HIGH, LOW, YEARS, lines_of, row

URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={}"

ALIASES = {
    "claims": "ICSA", "initial_claims": "ICSA", "continuing_claims": "CCSA", "payrolls": "PAYEMS",
    "unemployment": "UNRATE", "sahm": "SAHMREALTIME", "temp_help": "TEMPHELPS", "job_openings": "JTSJOL",
    "quits": "JTSQUR", "permits": "PERMIT", "housing_starts": "HOUST", "new_home_sales": "HSN1F",
    "existing_home_sales": "EXHOSLUSM495S", "home_prices": "CSUSHPINSA", "mortgage_rate": "MORTGAGE30US",
    "months_supply_new_homes": "MSACSR", "cpi": "CPIAUCSL", "core_cpi": "CPILFESL", "pce": "PCEPI",
    "core_pce": "PCEPILFE", "inflation_expectations_5y": "T5YIE", "retail_sales": "RSAFS",
    "industrial_production": "INDPRO", "capex_orders": "NEWORDER", "durable_goods": "DGORDER",
    "consumer_sentiment": "UMCSENT", "savings_rate": "PSAVERT", "real_gdp": "GDPC1", "gdpnow": "GDPNOW",
    "lending_standards": "DRTSCILM", "card_delinquency": "DRCCLACBS", "financial_conditions": "NFCI",
    "baa_spread": "BAA10Y", "hy_spread": "BAMLH0A0HYM2", "curve_10y_3m": "T10Y3M", "curve_10y_2y": "T10Y2Y",
    "10y": "DGS10", "2y": "DGS2", "fed_funds": "DFF", "m2": "M2SL", "fed_balance_sheet": "WALCL",
    "reverse_repo": "RRPONTSYD", "treasury_account": "WTREGEN", "freight": "FRGSHPUSM649NCIS",
    "truck_tonnage": "TRUCKD11", "oil": "DCOILWTICO", "dollar": "DTWEXBGS", "vix": "VIXCLS",
}


def _load(p: Path, d):
    try:
        return json.loads(Path(p).read_text()) if Path(p).exists() else d
    except Exception:  # noqa: BLE001
        return d


def _get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Vantage-macro/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode()


def series(state: Path, sid: str, fetch=None):
    """One FRED series as a float pandas Series (dated by FRED's observation date), cached per day."""
    import pandas as pd
    sid = sid.upper()
    d = Path(state) / "macro"
    p = d / f"{sid}.pkl"
    today = date.today().isoformat()
    if p.exists():
        try:
            day, s = pickle.loads(p.read_bytes())
            if day == today:
                return s
        except Exception:  # noqa: BLE001
            pass
    try:
        text = (fetch or (lambda i: _get(URL.format(i))))(sid)
        df = pd.read_csv(io.StringIO(text))
        if df.shape[1] < 2:
            raise ValueError(f"FRED has no series '{sid}'")
        s = pd.to_numeric(df.iloc[:, 1], errors="coerce")
        s.index = pd.to_datetime(df.iloc[:, 0])
        s = s.dropna().astype(float)
        if s.empty:
            raise ValueError(f"FRED series '{sid}' is empty")
    except Exception:
        if p.exists():                                  # an older copy is better than none
            return pickle.loads(p.read_bytes())[1]
        raise
    d.mkdir(parents=True, exist_ok=True)
    p.write_bytes(pickle.dumps((today, s)))
    return s


# ---------------------------------------------------------------- the economy rows
def _year_on_year(s):
    return (s / s.shift(12) - 1) * 100


# key, name, FRED id, values from the series, unit, the stressed end, explain
MEASURES = (
    ("claims", "Jobless claims, 4-week average", "ICSA", lambda s: s.rolling(4).mean() / 1000, "k", HIGH,
     "New claims for unemployment benefits per week."),
    ("unemployment", "Unemployment, 12-month change", "UNRATE", lambda s: s - s.shift(12), "pts", HIGH,
     "The unemployment rate against a year ago."),
    ("permits", "Building permits, year on year", "PERMIT", _year_on_year, "%", LOW, "Homes that builders plan to start."),
    ("orders", "Capital goods orders, year on year", "NEWORDER", _year_on_year, "%", LOW,
     "What companies order for investment, without aircraft and defence."),
    ("lending", "Banks tightening loans", "DRTSCILM", lambda s: s, "%", HIGH,
     "The Fed's survey of loan officers: the share that tightens minus the share that eases."),
    ("cards", "Credit-card delinquency", "DRCCLACBS", lambda s: s, "%", HIGH,
     "The share of card loans that is behind on payments."),
    ("nfci", "Financial conditions (Chicago Fed)", "NFCI", lambda s: s, "", HIGH,
     "Funding, credit and risk in one number. Above 0 is tighter than average."),
    ("baa", "Corporate bond spread (Baa)", "BAA10Y", lambda s: s, "pts", HIGH,
     "The extra yield of medium-grade company bonds over 10-year Treasuries."),
    ("curve", "Yield curve (10 years minus 3 months)", "T10Y3M", lambda s: s, "pts", LOW,
     "Under 0, short-term rates are higher than long-term ones."),
)


def board(state: Path, fetch=None, log=print) -> list[dict]:
    import pandas as pd
    rows = []
    for key, name, sid, values, unit, stress, explain in MEASURES:
        try:
            raw = series(state, sid, fetch)
            v = values(raw)
            v = v[v.index >= raw.index[-1] - pd.DateOffset(years=YEARS)]
            r = row(f"macro_{key}", name, ECONOMY, v, unit, stress, explain, series=sid, dataDate=str(raw.index[-1].date()))
            if r:
                rows.append(r)
        except Exception as e:  # noqa: BLE001
            log(f"macro {key} ({sid}): {e}")
    return rows


def summary_lines(state: Path, n: int = 8) -> list[str]:
    rows = _load(Path(state) / "indicators" / "doc.json", {}).get("rows") or []
    return lines_of([r for r in rows if r["group"] == ECONOMY], n)


# ---------------------------------------------------------------- Claude's tool
def lookup(state: Path, name: str, years: int = 10, fetch=None) -> dict:
    """One series: last value, changes, percentile and recent values, and its row on the board if it has one."""
    import pandas as pd
    q = str(name or "").strip()
    key = q.lower().replace(" ", "_").replace("-", "_")
    if key in ("net_liquidity", "liquidity"):
        w = series(state, "WALCL", fetch)
        t = series(state, "WTREGEN", fetch).reindex(w.index, method="ffill")
        r = series(state, "RRPONTSYD", fetch).reindex(w.index, method="ffill")
        s = ((w - t - r * 1000) / 1e6).dropna()             # WALCL/WTREGEN $M, RRP $B -> $ trillions
        sid, label = "WALCL−WTREGEN−RRPONTSYD", "Net liquidity ($ trillions)"
    else:
        sid = ALIASES.get(key, q.upper())
        s, label = series(state, sid, fetch), sid
    s = s[s.index >= s.index[-1] - pd.Timedelta(days=365 * max(1, min(int(years or 10), 60)))]
    days = (s.index[-1] - s.index[0]).days / max(len(s) - 1, 1)
    freq = "daily" if days < 4 else "weekly" if days < 10 else "monthly" if days < 45 else "quarterly"

    def back(n_days):
        prior = s[s.index <= s.index[-1] - pd.Timedelta(days=n_days)]
        return float(prior.iloc[-1]) if len(prior) else None

    last = float(s.iloc[-1])
    ch = {}
    for lbl, nd in (("1m", 30), ("3m", 91), ("12m", 365)):
        b = back(nd)
        if b is not None:
            ch[lbl] = dict(change=round(last - b, 4), pct=round((last / b - 1) * 100, 2) if b else None)
    yr = s[s.index >= s.index[-1] - pd.Timedelta(days=365)]
    m = s.resample("ME").last() if freq in ("daily", "weekly") else s
    out = dict(series=sid, name=label, frequency=freq, last=round(last, 4), date=str(s.index[-1].date()),
               changes=ch, high12m=round(float(yr.max()), 4), low12m=round(float(yr.min()), 4),
               percentileInWindow=round(float((s < last).mean()), 3), since=str(s.index[0].date()),
               recent=[[str(i.date()), round(float(v), 4)] for i, v in m.tail(36).items()])
    for r in _load(Path(state) / "indicators" / "doc.json", {}).get("rows") or []:
        if r.get("series") == sid:
            out["board"] = {k: r.get(k) for k in ("name", "value", "unit", "zone", "says")}
    return out
