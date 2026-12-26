"""The chart read: made-up rising and falling markets, levels, zones."""
import math
from datetime import date, timedelta

from ibkr_bridge import mtf


def bars(price, n=760, start=date(2023, 10, 2)):
    d, o, h, l, c, v = [], [], [], [], [], []
    day = start
    for i in range(n):
        while day.weekday() >= 5:
            day += timedelta(days=1)
        px = price(i)
        d.append(day.isoformat()); o.append(px); h.append(px + 1); l.append(px - 1); c.append(px)
        v.append(1e6)
        day += timedelta(days=1)
    return dict(d=d, o=o, h=h, l=l, c=c, v=v)


def rising(i):
    return 100 * 1.0015 ** i * (1 + 0.02 * math.sin(i / 9))


def falling(i):
    return 200 * 0.9985 ** i * (1 + 0.02 * math.sin(i / 9))


def test_a_rising_market_reads_up_on_every_slow_chart():
    a = mtf.analyze("KO", bars(rising))
    assert a["timeframes"]["M"]["score"] >= mtf.STRONG and a["timeframes"]["W"]["score"] >= mtf.TREND
    assert "uptrend" in a["bias"] and "downtrend" not in a["bias"]
    assert a["lines"][0].startswith("Monthly: strong uptrend") and a["sentiment"]["gauge"] > 50


def test_a_falling_market_reads_down():
    a = mtf.analyze("KO", bars(falling))
    assert a["timeframes"]["M"]["score"] <= -mtf.STRONG and "downtrend" in a["bias"] and a["sentiment"]["gauge"] < 50


def test_the_score_runs_from_minus_100_to_100():
    up = mtf.tf_read(bars(lambda i: 100 + i ** 1.2 + 6 * math.sin(i / 3), 260), "D")
    down = mtf.tf_read(bars(lambda i: 1000 - i ** 1.1 - 6 * math.sin(i / 3), 260), "D")
    assert up["score"] > 0 > down["score"] and up["label"].endswith("uptrend") and down["label"].endswith("downtrend")
    assert mtf.trend_word(100) == "strong uptrend" and mtf.trend_word(-20) == "downtrend" and mtf.trend_word(19) == "range"
    assert mtf.tf_read(bars(rising, mtf.MIN_BARS - 1), "D") is None


def test_the_higher_charts_set_the_direction_and_the_others_confirm_it():
    def bias(m, w, d, h1):
        return mtf.bias_of({k: dict(score=x) for k, x in zip(("M", "W", "D", "1H"), (m, w, d, h1))})
    assert bias(60, 60, 30, 30) == "strong uptrend, every time frame agrees"
    assert bias(60, 60, 30, 0) == "uptrend"
    assert bias(60, 60, -30, 0) == "pullback in an uptrend"
    assert bias(-60, -60, 30, 0) == "bounce in a downtrend"
    assert bias(-60, -60, -30, -30) == "strong downtrend, every time frame agrees"
    assert bias(60, -60, 90, 90) == "range, no clear trend"


def test_levels_close_to_each_other_become_one_zone():
    b = bars(rising)
    px = b["c"][-1]
    b["h"][-2] = round(px / 10 + 1) * 10.0                         # the last session's high sits on a round number
    lv = mtf.levels(px, b, mtf.ta.resample(b, "W"), mtf.ta.resample(b, "M"), 4.0, partial=dict(D=True))
    zone = next(x for x in lv if "last session's high" in x["sources"])
    assert zone["strength"] == len(zone["sources"]) >= 2 and any(s.startswith("round number") for s in zone["sources"])
    assert zone["side"] == "resistance" and zone["lo"] <= zone["price"] <= zone["hi"]
    assert all(abs(x["dist"]) <= mtf.LEVEL_BAND and x["hi"] - x["lo"] <= mtf.ZONE_ATR * 4.0 + 0.01 for x in lv)
    assert [x["price"] for x in lv] == sorted((x["price"] for x in lv), reverse=True)


def test_key_levels_are_the_nearest_zones_with_several_sources():
    def zone(dist, strength):
        return dict(price=100 * (1 + dist), dist=dist, strength=strength, side="support" if dist < 0 else "resistance")
    support, resistance = mtf.key_levels([zone(0.05, 2), zone(0.01, 1), zone(-0.03, 3), zone(-0.02, 2)])
    assert [x["dist"] for x in support] == [-0.02, -0.03] and [x["dist"] for x in resistance] == [0.05]


def test_a_bar_that_still_forms_gives_no_level():
    b = bars(rising)
    b["h"][-1] = b["c"][-1] + 10
    w, m = mtf.ta.resample(b, "W"), mtf.ta.resample(b, "M")

    def high(partial):
        lv = mtf.levels(b["c"][-1], b, w, m, None, partial)
        return next(x["price"] for x in lv if "last session's high" in x["sources"])
    assert high(dict(D=False)) == round(b["h"][-1], 2) and high(dict(D=True)) == round(b["h"][-2], 2)


def test_hourly_bars_add_two_charts_and_the_newer_price():
    b = bars(rising)
    day = b["d"][-1]
    hours = [(date.fromisoformat(day) - timedelta(days=k)).isoformat() for k in range(19, -1, -1)]
    h = dict(d=[f"{d} {t}:30" for d in hours for t in range(10, 16)])
    n, px = len(h["d"]), b["c"][-1]
    h |= dict(o=[px] * n, h=[px + 1] * n, l=[px - 1] * n, c=[px] * (n - 1) + [px + 0.5], v=[1e5] * n)
    a = mtf.analyze("KO", b, h)
    assert set(a["timeframes"]) == set(mtf.TF_ORDER) and a["price"] == round(px + 0.5, 2)
    old = {**h, "d": ["2020-01-02 10:30"] * n}
    assert mtf.analyze("KO", b, old)["price"] == round(px, 2)
