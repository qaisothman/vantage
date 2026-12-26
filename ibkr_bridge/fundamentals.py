"""A business score from public company data (Yahoo): a generic scorer with round example numbers.

fetch_one(sym)   company info, analyst estimates and how they changed. Cached in .state/fundamentals/deep.json for STALE_DAYS
score(f, peers)  the mean of six pillars from 0 to 100 (growth, profitability, balance sheet, cash, valuation, estimates) and
                 plain-language flags and strengths. A pillar is the mean of its measures, each on a line from bad to good
"""
from __future__ import annotations

import json
import math
import time
from datetime import datetime, timedelta
from pathlib import Path

INFO_KEYS = ["shortName", "sector", "industry", "marketCap", "totalRevenue", "revenueGrowth", "earningsGrowth",
             "earningsQuarterlyGrowth", "grossMargins", "operatingMargins", "ebitdaMargins", "profitMargins",
             "freeCashflow", "operatingCashflow", "totalCash", "totalDebt", "ebitda", "debtToEquity", "currentRatio",
             "quickRatio", "enterpriseValue", "enterpriseToEbitda", "enterpriseToRevenue", "forwardPE", "trailingPE",
             "trailingPegRatio", "pegRatio", "priceToBook", "returnOnEquity", "returnOnAssets", "sharesOutstanding",
             "shortPercentOfFloat", "shortRatio", "heldPercentInsiders", "heldPercentInstitutions",
             "recommendationMean", "recommendationKey", "numberOfAnalystOpinions", "targetMeanPrice",
             "targetLowPrice", "targetHighPrice", "overallRisk", "auditRisk", "dividendYield", "payoutRatio",
             "forwardEps", "trailingEps", "beta", "currentPrice", "currency", "financialCurrency"]
STALE_DAYS = 3
RECENT_DAYS = 60                     # rating changes older than this don't count
MIN_PEERS = 3                        # fewer peers give no rank


def _f(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _clip01(x: float) -> float:
    return max(0.0, min(1.0, x))


def _lin(v, lo, hi):
    """0 at lo, 1 at hi (works for hi < lo too)."""
    if v is None:
        return None
    return _clip01((v - lo) / (hi - lo))


def _avg(xs):
    xs = [x for x in xs if x is not None]
    return round(100 * sum(xs) / len(xs)) if xs else None


def fetch_one(sym: str) -> dict:
    import yfinance as yf
    t = yf.Ticker(sym)
    info = t.info or {}
    out = {k: info.get(k) for k in INFO_KEYS}
    try:
        tr = t.eps_trend
        if tr is not None and len(tr):
            d = tr.to_dict()
            cur, d30, d90 = d.get("current", {}), d.get("30daysAgo", {}), d.get("90daysAgo", {})
            out["epsNextY"], out["epsNextY30"], out["epsNextY90"] = (_f(x.get("+1y")) for x in (cur, d30, d90))
            out["epsThisY"], out["epsThisY90"] = _f(cur.get("0y")), _f(d90.get("0y"))
    except Exception:  # noqa: BLE001
        pass
    try:
        rv = t.eps_revisions
        if rv is not None and len(rv):
            d = rv.to_dict()
            out["revUp30"] = int(sum((d.get("upLast30days") or {}).get(k) or 0 for k in ("0y", "+1y")))
            out["revDown30"] = int(sum((d.get("downLast30days") or {}).get(k) or 0 for k in ("0y", "+1y")))
    except Exception:  # noqa: BLE001
        pass
    try:
        ud = t.upgrades_downgrades
        if ud is not None and len(ud):
            cut = datetime.now() - timedelta(days=RECENT_DAYS)
            recent = ud[ud.index >= cut]
            out["upgrades60"] = int((recent["Action"] == "up").sum())
            out["downgrades60"] = int((recent["Action"] == "down").sum())
            tgt = recent.get("currentPriceTarget")
            prior = recent.get("priorPriceTarget")
            if tgt is not None and prior is not None:
                ch = [(a - b) / b for a, b in zip(tgt, prior) if a and b]
                out["targetChange60"] = round(sum(ch) / len(ch), 4) if ch else None
    except Exception:  # noqa: BLE001
        pass
    out["_at"] = time.time()
    return out


def load_cache(state: Path) -> dict:
    p = Path(state) / "fundamentals" / "deep.json"
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except Exception:  # noqa: BLE001
        return {}


def refresh(state: Path, symbols: list[str], max_fetch: int = 200, log=print) -> dict:
    """Fetch missing / stale (older than STALE_DAYS) names, oldest first."""
    p = Path(state) / "fundamentals" / "deep.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    cache = load_cache(state)
    now = time.time()
    todo = [s for s in symbols if s not in cache or "currency" not in cache[s]] + sorted(   # new fields -> refetch
        (s for s in symbols if s in cache and "currency" in cache[s]
         and now - cache[s].get("_at", 0) > STALE_DAYS * 86400),
        key=lambda s: cache[s].get("_at", 0))
    n = 0
    for s in todo[:max_fetch]:
        try:
            cache[s] = fetch_one(s)
            n += 1
        except Exception as e:  # noqa: BLE001
            if "429" in str(e) or "Too Many" in str(e):
                log("fundamentals: Yahoo rate limit, continuing next run")
                break
        time.sleep(0.1)
    p.write_text(json.dumps(cache, default=str))
    log(f"fundamentals: {n} refreshed, {sum(1 for s in symbols if s in cache)}/{len(symbols)} on file")
    return cache


def metrics(f: dict, price: float | None = None) -> dict:
    """Derived numbers from the raw Yahoo fields."""
    mc, ebitda = _f(f.get("marketCap")), _f(f.get("ebitda"))
    debt, cash, fcf = _f(f.get("totalDebt")), _f(f.get("totalCash")), _f(f.get("freeCashflow"))
    rev = _f(f.get("totalRevenue"))
    px = price or _f(f.get("currentPrice"))
    fcf_margin = (fcf / rev) if fcf is not None and rev else None
    # A foreign company reports in its home currency while its market value is in dollars. Then the yield comes from
    # EV / revenue, which Yahoo computes in one currency.
    fx_mix = (f.get("financialCurrency") and f.get("currency") and f["financialCurrency"] != f["currency"])
    ev_rev = _f(f.get("enterpriseToRevenue"))
    if fx_mix:
        fcf_yield = (fcf_margin / ev_rev) if fcf_margin is not None and ev_rev and ev_rev > 0 else None
    else:
        fcf_yield = (fcf / mc) if fcf is not None and mc else None
    m = dict(
        revGrowth=_f(f.get("revenueGrowth")), epsGrowth=_f(f.get("earningsGrowth")),
        epsGrowthQ=_f(f.get("earningsQuarterlyGrowth")),
        grossMargin=_f(f.get("grossMargins")), opMargin=_f(f.get("operatingMargins")),
        netMargin=_f(f.get("profitMargins")), roe=_f(f.get("returnOnEquity")),
        fcfMargin=fcf_margin,
        netDebt=(debt - cash) if debt is not None and cash is not None else None,
        netDebtEbitda=((debt or 0) - (cash or 0)) / ebitda if ebitda and ebitda > 0 and debt is not None else None,
        currentRatio=_f(f.get("currentRatio")), debtEquity=_f(f.get("debtToEquity")),
        fcfYield=fcf_yield,
        fpe=_f(f.get("forwardPE")), evEbitda=_f(f.get("enterpriseToEbitda")),
        pFcf=(1 / fcf_yield) if fcf_yield and fcf_yield > 0 else None,
        peg=_f(f.get("trailingPegRatio")) or _f(f.get("pegRatio")),
        epsRev90=((f["epsNextY"] / f["epsNextY90"] - 1) if _f(f.get("epsNextY")) and _f(f.get("epsNextY90"))
                  and f["epsNextY90"] > 0 else None),
        epsRev30=((f["epsNextY"] / f["epsNextY30"] - 1) if _f(f.get("epsNextY")) and _f(f.get("epsNextY30"))
                  and f["epsNextY30"] > 0 else None),
        revUp=f.get("revUp30"), revDown=f.get("revDown30"),
        upgrades=f.get("upgrades60"), downgrades=f.get("downgrades60"), targetChange=f.get("targetChange60"),
        upside=((_f(f.get("targetMeanPrice")) / px - 1) if _f(f.get("targetMeanPrice")) and px else None),
        rating=_f(f.get("recommendationMean")), analysts=f.get("numberOfAnalystOpinions"),
        shortFloat=_f(f.get("shortPercentOfFloat")), insiders=_f(f.get("heldPercentInsiders")),
        govRisk=_f(f.get("overallRisk")), divYield=_f(f.get("dividendYield")), beta=_f(f.get("beta")),
    )
    return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in m.items()}


def _cheapness(v, peers: list) -> float | None:
    """The share of peers that cost more, 0 to 1."""
    xs = [x for x in peers if x is not None and x > 0]
    if v is None or v <= 0 or len(xs) < MIN_PEERS:
        return None
    return sum(x > v for x in xs) / len(xs)


def _share(up, down) -> float | None:
    up, down = up or 0, down or 0
    return up / (up + down) if up + down else None


def score(f: dict, peers: list[dict] | None = None, price: float | None = None) -> dict:
    """-> {business, pillars{...}, flags[], strengths[], m{metrics}}; business is None when there is no data."""
    if not f or f.get("totalRevenue") is None and f.get("marketCap") is None:
        return dict(business=None, pillars={}, flags=["no financial data"], strengths=[], m={})
    m = metrics(f, price)
    pm = [metrics(p) for p in (peers or [])]
    debt = m["netDebtEbitda"]
    pillars = dict(
        growth=_avg([_lin(m["revGrowth"], 0, 0.20), _lin(m["epsGrowth"], 0, 0.20), _lin(m["epsGrowthQ"], 0, 0.20)]),
        profitability=_avg([_lin(m["grossMargin"], 0, 0.50), _lin(m["opMargin"], 0, 0.20), _lin(m["fcfMargin"], 0, 0.20),
                            _lin(m["roe"], 0, 0.20)]),
        balance=_avg([_lin(debt, 5, 0), _lin(m["currentRatio"], 1, 2), _lin(m["debtEquity"], 200, 0)]),
        cash=_avg([_lin(m["fcfYield"], 0, 0.05)]),
        valuation=_avg([_cheapness(m[k], [x[k] for x in pm]) for k in ("fpe", "evEbitda", "pFcf")]
                       + [_lin(m["fpe"], 50, 10) if (m["fpe"] or 0) > 0 else None]),
        estimates=_avg([_lin(m["epsRev90"], -0.10, 0.10), _share(m["revUp"], m["revDown"]), _lin(m["upside"], 0, 0.20),
                        _share(m["upgrades"], m["downgrades"])]))
    known = [v for v in pillars.values() if v is not None]

    def over(key, limit):
        return m[key] is not None and m[key] > limit

    def under(key, limit):
        return m[key] is not None and m[key] < limit
    flags = [text for bad, text in (
        (over("netDebtEbitda", 5), f"heavy debt: net debt {debt or 0:.1f}x EBITDA"),
        (under("fcfMargin", 0), "burning cash (negative free cash flow)"),
        (under("revGrowth", -0.05), f"revenue shrinking {m['revGrowth'] or 0:.0%}"),
        (under("epsRev90", -0.10), f"analysts cut next-year EPS {m['epsRev90'] or 0:.0%} in 90 days"),
        ((m["downgrades"] or 0) > (m["upgrades"] or 0),
         f"{m['downgrades'] or 0} downgrades and {m['upgrades'] or 0} upgrades in {RECENT_DAYS} days"),
        (over("shortFloat", 0.20), f"short interest {m['shortFloat'] or 0:.0%} of the float"),
        (under("currentRatio", 1), f"current ratio {m['currentRatio'] or 0:.2f}: more short-term debt than assets"),
        (over("fpe", 50), f"forward P/E {m['fpe'] or 0:.0f}")) if bad]
    strengths = [text for good, text in (
        (debt is not None and debt <= 0, "net cash"),
        (over("fcfYield", 0.05), f"free cash flow yield {m['fcfYield'] or 0:.1%}"),
        (over("revGrowth", 0.10), f"revenue {m['revGrowth'] or 0:+.0%}"),
        (over("epsRev90", 0.05), f"EPS estimates raised {m['epsRev90'] or 0:.0%} in 90 days"),
        (over("upside", 0.20), f"the analysts' mean target is {m['upside'] or 0:.0%} higher")) if good]
    return dict(business=round(sum(known) / len(known)) if known else None, pillars=pillars, flags=flags,
                strengths=strengths, m=m)
