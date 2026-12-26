"""A chart read of one symbol over several time frames. Pure functions on bars, no orders and no forecasts.

  time frames  monthly, weekly and daily from daily bars; 4-hour and 1-hour from hourly bars
  score        the mean of up to eight yes / no checks per time frame (averages, swings, momentum), from -100 to +100
  levels       highs and lows of the last periods, averages, swing points and round numbers. Levels close to each other
               become one zone; its strength is the number of sources in it
  sentiment    a gauge from 0 to 100: the mean RSI of the daily and the weekly chart
  bias         the higher time frames set the direction, the daily and the hourly ones confirm it or not
"""
from __future__ import annotations

import math

from . import ta

TF_ORDER = ("M", "W", "D", "4H", "1H")
TF_NAME = {"M": "Monthly", "W": "Weekly", "D": "Daily", "4H": "4-hour", "1H": "1-hour"}
MIN_BARS = 30                       # a time frame with fewer bars is left out
TREND, STRONG = 20, 50              # score of a trend, of a strong trend
TRENDING_ADX = 25
OVERBOUGHT, OVERSOLD = 70, 30       # RSI
STRETCHED = 2.0                     # ATRs away from the 21-bar average
HEAVY_VOLUME = 2.0                  # times the 20-bar average
YEAR = 252                          # sessions
LEVEL_BAND = 0.10                   # levels further away from the price are left out
ZONE_ATR = 0.25                     # levels within this many daily ATRs are one zone
KEY_SOURCES = 2                     # a key level has at least this many sources
KEY_LEVELS = 4                      # shown per side
AVERAGES = (("ema8", ta.ema, 8), ("ema21", ta.ema, 21), ("sma10", ta.sma, 10), ("sma20", ta.sma, 20),
            ("sma50", ta.sma, 50), ("sma100", ta.sma, 100), ("sma200", ta.sma, 200))
SLOPE_BARS = 5


def _r(x, n=2):
    return round(x, n) if isinstance(x, (int, float)) and x == x else None


# ------------------------------------------------------------------ one time frame
def trend_word(score: float) -> str:
    if abs(score) < TREND:
        return "range"
    return ("strong " if abs(score) >= STRONG else "") + ("uptrend" if score > 0 else "downtrend")


def _averages(c: list[float]) -> dict:
    out = {}
    for name, average, n in AVERAGES:
        if len(c) >= n:
            xs = average(c, n)
            before = xs[-1 - SLOPE_BARS] if len(xs) > SLOPE_BARS else None
            out[name] = dict(v=_r(xs[-1]), pct=_r(c[-1] / xs[-1] - 1, 4), rising=None if before is None else xs[-1] > before)
    return out


def tf_read(bars: dict, tf: str) -> dict | None:
    c, h, l, v = bars["c"], bars["h"], bars["l"], bars["v"]
    if len(c) < MIN_BARS:
        return None
    px, mas = c[-1], _averages(c)
    rsi, atr = ta.last(ta.rsi(c)), ta.last(ta.atr(h, l, c))
    hist = [x for x in ta.macd(c)[2] if x is not None]
    pdi, mdi, adx = (ta.last(x) for x in ta.adx(h, l, c))
    structure = ta.structure(h, l, 3 if tf in ("D", "W", "M") else 2)
    usual = sum(v[-21:-1]) / 20
    rvol = v[-1] / usual if usual else None
    stretch = (px - mas["ema21"]["v"]) / atr if atr else None

    slow = [mas[k] for k in ("sma200", "sma100", "sma50", "sma20") if k in mas][:2]     # the two slowest there are
    checks = [px > mas["ema21"]["v"], mas["ema8"]["v"] > mas["ema21"]["v"], *(px > m["v"] for m in slow), slow[-1]["rising"],
              {"up": True, "down": False}.get(structure), hist[-1] > 0 if hist else None, None if rsi is None else rsi > 50]
    known = [1 if x else -1 for x in checks if x is not None]
    score = round(100 * sum(known) / len(known))

    flags = []
    if rsi is not None and rsi >= OVERBOUGHT:
        flags.append("overbought")
    if rsi is not None and rsi <= OVERSOLD:
        flags.append("oversold")
    if stretch is not None and abs(stretch) >= STRETCHED:
        flags.append("stretched " + ("up" if stretch > 0 else "down"))
    if rvol is not None and rvol >= HEAVY_VOLUME:
        flags.append("heavy volume")
    return dict(tf=tf, px=_r(px), score=score, label=trend_word(score), trending=adx is not None and adx >= TRENDING_ADX,
                structure=structure, mas=mas, rsi=_r(rsi, 1), macd=_r(hist[-1], 4) if hist else None,
                macdRising=hist[-1] > hist[-2] if len(hist) > 1 else None, adx=_r(adx, 1),
                di="+" if (pdi or 0) > (mdi or 0) else "-", stoch=_r(ta.last(ta.stoch(h, l, c)), 1), atr=_r(atr),
                bbPctB=_r(ta.last(ta.percent_b(c)), 2), rvol=_r(rvol), stretch=_r(stretch), flags=flags, asOf=bars["d"][-1])


# ------------------------------------------------------------------ levels
def _round_step(px: float) -> float:
    """The largest of these steps that is at most a tenth of the price."""
    return next((s for s in (1000, 500, 100, 50, 10, 5, 1, 0.5) if px / s >= 10), 0.5)


def _candidates(px: float, d: dict, w: dict, m: dict, partial: dict) -> list[tuple[float, str]]:
    out = []
    for bars, name, key in ((d, "session", "D"), (w, "week", "W"), (m, "month", "M")):
        i = -2 if partial.get(key) else -1                       # the last completed bar
        if len(bars["c"]) >= 2:
            out += [(bars["h"][i], f"last {name}'s high"), (bars["l"][i], f"last {name}'s low")]
    for n in (20, 50, 100, 200):
        if len(d["c"]) >= n:
            out.append((ta.sma(d["c"], n)[-1], f"{n}-day average"))
    out += [(max(d["h"][-YEAR:]), "52-week high"), (min(d["l"][-YEAR:]), "52-week low")]
    for bars, name, k, count in ((d, "swing", 3, 8), (w, "weekly swing", 2, 5)):
        highs, lows = ta.swings(bars["h"], bars["l"], k)
        out += [(bars["h"][i], f"{name} high {bars['d'][i][:10]}") for i in highs[-count:]]
        out += [(bars["l"][i], f"{name} low {bars['d'][i][:10]}") for i in lows[-count:]]
    step = _round_step(px)
    first = math.ceil(px * (1 - LEVEL_BAND) / step)
    return out + [(k * step, f"round number {k * step:g}") for k in range(first, int(px * (1 + LEVEL_BAND) / step) + 1)]


def levels(px: float, d: dict, w: dict, m: dict, atr: float | None, partial: dict | None = None) -> list[dict]:
    """The zones within LEVEL_BAND of the price, highest first. partial {D, W, M}: is the last bar still forming?"""
    near = sorted((p, name) for p, name in _candidates(px, d, w, m, partial or {}) if abs(p / px - 1) <= LEVEL_BAND)
    zones: list[list] = []
    for p, name in near:
        if zones and p - zones[-1][0][0] <= ZONE_ATR * (atr or 0):
            zones[-1].append((p, name))
        else:
            zones.append([(p, name)])
    out = []
    for zone in zones:
        prices = [p for p, _ in zone]
        price = sum(prices) / len(prices)
        out.append(dict(price=_r(price), lo=_r(prices[0]), hi=_r(prices[-1]), strength=len(zone),
                        sources=[name for _, name in zone], side="support" if price < px else "resistance",
                        dist=_r(price / px - 1, 4), atrs=_r((price - px) / atr, 1) if atr else None))
    return out[::-1]


def key_levels(lv: list[dict]) -> tuple[list[dict], list[dict]]:
    """-> (support, resistance), the nearest first."""
    key = sorted((x for x in lv if x["strength"] >= KEY_SOURCES), key=lambda x: abs(x["dist"]))
    return ([x for x in key if x["side"] == "support"][:KEY_LEVELS],
            [x for x in key if x["side"] == "resistance"][:KEY_LEVELS])


# ------------------------------------------------------------------ sentiment and bias
def gauge_word(gauge: float) -> str:
    return ("extreme fear" if gauge <= 20 else "fear" if gauge <= 40 else "neutral" if gauge < 60 else
            "greed" if gauge < 80 else "extreme greed")


def sentiment(px: float, reads: dict, daily: dict) -> dict:
    rsi = {TF_NAME[t].lower(): reads[t]["rsi"] for t in ("D", "W") if reads.get(t) and reads[t]["rsi"] is not None}
    gauge = round(sum(rsi.values()) / len(rsi)) if rsi else 50
    off_high = px / max(daily["h"][-YEAR:]) - 1
    return dict(gauge=gauge, label=gauge_word(gauge), offHigh=_r(off_high, 4),
                notes=[f"{name} RSI {x:.0f}" for name, x in rsi.items()] + [f"{off_high:.0%} from its 52-week high"])


def bias_of(reads: dict) -> str:
    """The monthly and the weekly chart give the direction; "strong" when every other time frame agrees."""
    higher = [reads[t]["score"] for t in ("M", "W") if t in reads]
    others = [reads[t]["score"] for t in ("D", "4H", "1H") if t in reads]
    direction = sum(higher) / len(higher) if higher else 0
    if abs(direction) < TREND:
        return "range, no clear trend"
    up = direction > 0
    agree = [x >= TREND if up else x <= -TREND for x in others]
    if all(agree):
        return f"strong {'uptrend' if up else 'downtrend'}, every time frame agrees"
    if not any(agree):
        return "pullback in an uptrend" if up else "bounce in a downtrend"
    return "uptrend" if up else "downtrend"


def _lines(reads: dict, support: list[dict], resistance: list[dict], mood: dict) -> list[str]:
    lines = []
    for t in TF_ORDER:
        r = reads.get(t)
        if r:
            bits = [r["label"]]
            if r["rsi"] is not None:
                bits.append(f"RSI {r['rsi']:.0f}")
            if r["adx"] is not None:
                bits.append(f"{'trending' if r['trending'] else 'no clear trend'} (ADX {r['adx']:.0f})")
            lines.append(f"{TF_NAME[t]}: " + ", ".join(bits + r["flags"]))
    for name, zones in (("Support", support), ("Resistance", resistance)):
        if zones:
            lines.append(f"{name}: " + "; ".join(
                (f"{x['lo']:g}–{x['hi']:g}" if x["hi"] > x["lo"] else f"{x['price']:g}")
                + f" ({', '.join(x['sources'][:3])})"
                for x in zones[:2]))
    lines.append(f"Sentiment: {mood['label']} ({mood['gauge']}/100): " + ", ".join(mood["notes"]))
    return lines


def analyze(sym: str, daily: dict, hourly: dict | None = None, partial: dict | None = None) -> dict:
    """daily: up to five years of daily bars. hourly: about 30 days of one-hour bars, if there are any."""
    w, m = ta.resample(daily, "W"), ta.resample(daily, "M")
    reads = {"M": tf_read(m, "M"), "W": tf_read(w, "W"), "D": tf_read(daily, "D")}
    px = daily["c"][-1]
    if hourly and len(hourly["c"]) >= MIN_BARS:
        reads |= {"4H": tf_read(ta.group(hourly, 4), "4H"), "1H": tf_read(hourly, "1H")}
        if hourly["d"][-1][:10] >= daily["d"][-1]:
            px = hourly["c"][-1]
    reads = {t: r for t, r in reads.items() if r}
    atr = (reads.get("D") or {}).get("atr")
    lv = levels(px, daily, w, m, atr, partial)
    support, resistance = key_levels(lv)
    mood = sentiment(px, reads, daily)
    scores = [r["score"] for r in reads.values()]
    return dict(symbol=sym, price=_r(px), bias=bias_of(reads),
                aligned=dict(bull=sum(x >= TREND for x in scores), bear=sum(x <= -TREND for x in scores), of=len(scores)),
                lines=_lines(reads, support, resistance, mood), support=support, resistance=resistance,
                timeframes=reads, levels=lv, sentiment=mood)
