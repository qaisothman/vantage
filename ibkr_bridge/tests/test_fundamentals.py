"""The business score: pillars, flags, strengths."""
from ibkr_bridge import fundamentals as fd

HEALTHY = dict(marketCap=100e9, totalRevenue=20e9, revenueGrowth=0.18, earningsGrowth=0.25, earningsQuarterlyGrowth=0.2,
               grossMargins=0.7, operatingMargins=0.3, freeCashflow=6e9, returnOnEquity=0.3, totalDebt=5e9,
               totalCash=8e9, ebitda=8e9, currentRatio=1.8, debtToEquity=40, forwardPE=16, enterpriseToEbitda=12,
               trailingPegRatio=0.9, epsNextY=10.5, epsNextY90=10.0, revUp30=6, revDown30=1, upgrades60=3,
               downgrades60=0, targetMeanPrice=130, currentPrice=100, recommendationMean=1.8, numberOfAnalystOpinions=30)
TROUBLED = dict(marketCap=10e9, totalRevenue=5e9, revenueGrowth=-0.12, earningsGrowth=-0.5, grossMargins=0.2,
                operatingMargins=-0.05, freeCashflow=-0.8e9, returnOnEquity=-0.1, totalDebt=9e9, totalCash=0.5e9,
                ebitda=1.5e9, currentRatio=0.8, debtToEquity=320, forwardPE=45, enterpriseToEbitda=25,
                epsNextY=1.0, epsNextY90=1.4, revUp30=0, revDown30=8, upgrades60=0, downgrades60=4,
                shortPercentOfFloat=0.22, targetMeanPrice=20, currentPrice=22)


def test_a_healthy_company_scores_high_with_strengths():
    r = fd.score(HEALTHY, [HEALTHY, TROUBLED, dict(HEALTHY, forwardPE=30)])
    assert r["business"] >= 70 and not r["flags"]
    assert "net cash" in r["strengths"] and any("target" in x for x in r["strengths"])


def test_a_troubled_company_has_named_flags():
    r = fd.score(TROUBLED, [HEALTHY, TROUBLED])
    assert r["business"] < 35 and not r["strengths"]
    text = " ".join(r["flags"])
    for k in ("heavy debt", "burning cash", "revenue shrinking", "cut next-year EPS", "downgrades", "short interest",
              "current ratio"):
        assert k in text


def test_a_missing_measure_is_left_out_instead_of_counted_as_bad():
    r = fd.score(dict(marketCap=1e9, totalRevenue=1e9, revenueGrowth=0.20))
    assert r["business"] == 100 and r["pillars"]["growth"] == 100 and r["pillars"]["balance"] is None and not r["flags"]
    assert fd.score({})["business"] is None


def test_the_price_against_peers():
    cheap = fd.score(dict(HEALTHY, forwardPE=12), [dict(HEALTHY, forwardPE=x) for x in (15, 20, 25)])
    dear = fd.score(dict(HEALTHY, forwardPE=30), [dict(HEALTHY, forwardPE=x) for x in (15, 20, 25)])
    assert cheap["pillars"]["valuation"] > dear["pillars"]["valuation"]


def test_mixed_currencies_use_the_ratio_from_yahoo():
    mixed = dict(HEALTHY, currency="USD", financialCurrency="JPY", enterpriseToRevenue=5.0)
    assert fd.metrics(mixed)["fcfYield"] == round(0.3 / 5.0, 4)
