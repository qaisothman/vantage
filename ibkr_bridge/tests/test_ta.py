"""TA primitives against hand-computed values."""
from ibkr_bridge import ta


def test_sma_ema_rsi():
    xs = [float(i) for i in range(1, 11)]
    assert ta.sma(xs, 3)[2] == 2.0 and ta.sma(xs, 3)[-1] == 9.0 and ta.sma(xs, 3)[1] is None
    e = ta.ema(xs, 3)
    assert e[2] == 2.0 and abs(e[3] - 3.0) < 1e-9                 # linear series: EMA lags by 1
    assert ta.rsi(xs, 5)[-1] == 100.0                               # only up moves
    zig = [10, 11, 10, 11, 10, 11, 10, 11, 10, 11, 10, 11]
    r = ta.last(ta.rsi([float(x) for x in zig], 5))
    assert 40 < r < 60


def test_macd_atr_adx_percent_b_stoch():
    c = [100 + i * 0.5 for i in range(60)]
    h = [x + 1 for x in c]; l = [x - 1 for x in c]
    line, sig, hist = ta.macd(c)
    assert ta.last(line) > 0 and ta.last(hist) is not None
    assert abs(ta.last(ta.atr(h, l, c)) - 2.0) < 0.1
    pdi, mdi, a = ta.adx(h, l, c)
    assert ta.last(pdi) > ta.last(mdi) and ta.last(a) > 25           # steady uptrend = strong trend
    assert 0.5 < ta.last(ta.percent_b(c)) <= 1
    assert ta.percent_b([100.0] * 20)[-1] == 0.5                      # no movement: the middle
    assert ta.last(ta.stoch(h, l, c)) > 80


def test_structure_and_resampling():
    up_h = [10, 12, 11, 14, 13, 16, 15, 18, 17, 20, 19, 22, 21]
    up_l = [x - 2 for x in up_h]
    assert ta.structure(up_h, up_l, k=1) == "up"
    assert ta.structure(up_h[::-1], up_l[::-1], k=1) == "down"
    bars = dict(d=["2026-10-05", "2026-10-06", "2026-10-12", "2026-11-02"], o=[1, 2, 3, 4], h=[5, 6, 7, 8],
                l=[0, 1, 2, 3], c=[2, 3, 4, 5], v=[1, 1, 1, 1])
    w = ta.resample(bars, "W")
    assert len(w["c"]) == 3 and w["h"][0] == 6 and w["c"][0] == 3 and w["v"][0] == 2
    m = ta.resample(bars, "M")
    assert len(m["c"]) == 2 and m["c"][0] == 4
    hb = dict(d=[f"2026-10-21 {h:02d}:30" for h in range(9, 16)], o=[1] * 7, h=list(range(1, 8)), l=[0] * 7,
              c=list(range(1, 8)), v=[1] * 7)
    g = ta.group(hb, 4)
    assert len(g["c"]) == 2 and g["h"][0] == 4 and g["c"][1] == 7
