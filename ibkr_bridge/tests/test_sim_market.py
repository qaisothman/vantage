"""The made-up market, its Yahoo stand-in and the simulated clock (sim/market.py, yahoo.py, clock.py)."""
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from ibkr_bridge import stopchase, stream, swingdesk
from ibkr_bridge.sim import gateway, yahoo
from ibkr_bridge.sim.clock import Clock
from ibkr_bridge.sim.market import Market, feed

ET = ZoneInfo("America/New_York")
DAY = date(2026, 12, 22)
SCRIPT = {"MSFT": [("09:30", 480), ("10:25", 479.5), ("10:26", 455)]}


def et(hour, minute=0, second=0, day=DAY):
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=ET)


@pytest.fixture
def clock(tmp_path):
    with Clock(et(10, 20), tmp_path) as c:
        yield c


@pytest.fixture
def market(clock):
    return Market(7, DAY, clock.now, SCRIPT)


# ------------------------------------------------------------ clock
def test_a_wait_moves_the_simulated_time_and_takes_no_real_time(clock):
    time.sleep(3600)
    assert datetime.now(ET) == et(11, 20) and time.time() == et(11, 20).timestamp()


def test_a_wait_with_a_deadline_ends(clock):
    end = time.monotonic() + 5
    while time.monotonic() < end:
        time.sleep(0.5)
    assert datetime.now(ET) == et(10, 20, 5)


def test_a_file_has_the_simulated_time_of_its_last_change(clock, tmp_path):
    f = tmp_path / "a.json"
    f.write_text("1")
    clock.advance(60)
    assert f.stat().st_mtime == et(10, 20).timestamp()
    clock.advance(60)                                    # not changed: it keeps its time
    assert f.stat().st_mtime == et(10, 20).timestamp()
    f.write_text("2")
    clock.advance(1)
    assert f.stat().st_mtime == et(10, 22).timestamp()


def test_the_real_time_is_back_afterwards(tmp_path):
    before = time.sleep, time.monotonic
    with Clock(et(10), tmp_path):
        assert datetime.now(ET).date() == DAY
    assert (time.sleep, time.monotonic) == before


# ------------------------------------------------------------ market
def test_the_same_seed_gives_the_same_prices(clock, market):
    again, other = Market(7, DAY, clock.now), Market(8, DAY, clock.now)
    a, b, c = (m.daily("CAT", date(2026, 1, 1)) for m in (market, again, other))
    assert a.equals(b) and not a.equals(c)


def test_a_script_sets_the_price_of_the_day(clock, market):
    clock.move_to(et(10, 25))
    assert market.price("MSFT") == 479.5
    clock.move_to(et(10, 26))
    assert market.price("MSFT") == 455
    clock.move_to(et(15))
    assert market.price("MSFT") == 455


@pytest.mark.parametrize("at", [et(3), et(8), et(9, 30), et(10, 26, 59), et(16), et(21)])
def test_nothing_shows_a_price_from_the_future(at):
    with Clock(at) as clock:
        market = Market(7, DAY, clock.now, SCRIPT)
        f5 = market.intraday("MSFT", DAY - timedelta(days=4), 5, extended=True)
        daily = market.daily("MSFT", DAY - timedelta(days=9))
    assert f5.index[-1] <= pd.Timestamp(at)
    assert (daily.index[-1].date() == DAY) == (at >= et(9, 30))
    if at < et(10, 26):
        assert f5["Low"].iloc[-1] > 455 and daily["Low"].iloc[-1] > 455


def test_the_daily_row_agrees_with_the_five_minute_bars(clock, market):
    clock.move_to(et(17))
    for day in (DAY, date(2026, 12, 18)):
        bars = market.intraday("CAT", day, 5, extended=False)
        bars = bars[bars.index.date == day]
        row = market.daily("CAT", day).iloc[0]
        assert (row["Open"], row["High"], row["Low"], row["Close"]) == (
            bars["Open"].iloc[0], bars["High"].max(), bars["Low"].min(), bars["Close"].iloc[-1])


def test_the_market_keeps_the_real_calendar(clock, market):
    days = {d.date() for d in market.daily("SPY", date(2026, 11, 20)).index}
    assert date(2026, 11, 26) not in days and date(2026, 11, 27) in days     # Thanksgiving, and the half day after it
    half = market.intraday("SPY", date(2026, 11, 27), 5, extended=False)
    assert max(t for t in half.index if t.date() == date(2026, 11, 27)).time().isoformat() == "12:55:00"
    with pytest.raises(ValueError):
        Market(7, date(2026, 12, 25), clock.now)


# ------------------------------------------------------------ Yahoo
def test_downloads_have_the_shape_of_yfinance(market):
    yf = yahoo.module(market)
    by_ticker = yf.download(["MSFT", "SPY"], period="5d", interval="5m", group_by="ticker", auto_adjust=False)
    assert by_ticker.columns.names == ["Ticker", "Price"] and "Adj Close" in by_ticker["MSFT"]
    assert str(by_ticker.index.tz) == "America/New_York"
    one = yf.download("MSFT", period="1y")
    assert one.columns.names == ["Price", "Ticker"] and one.index.tz is None
    assert 245 <= len(one) <= 255 and one.index[-1].date() == DAY
    assert str(yf.Ticker("MSFT").history(period="5d").index.tz) == "America/New_York"


def test_the_swing_desk_reads_its_daily_bars(monkeypatch, tmp_path, market):
    import sys
    monkeypatch.setitem(sys.modules, "yfinance", yahoo.module(market))
    bars = swingdesk.daily_bars(tmp_path, ["MSFT", "SPY"], datetime(2026, 12, 22, 10, 15, tzinfo=ET))
    assert bars["MSFT"].close[-1] == market.previous_close("MSFT") and len(bars["SPY"]) > 240


# ------------------------------------------------------------ price stream
def test_the_feed_reaches_the_broker_and_the_real_stream_readers(clock, market, tmp_path):
    ex = gateway.Exchange({"SIM000001": 1000}, {4001: "SIM000001"}, now=clock.now)
    feed(tmp_path, market, ex, ["MSFT", "VIX"])
    q = stopchase.stream_quotes(tmp_path)["MSFT"]
    assert q["last"] == ex.quotes["MSFT"].last == market.price("MSFT") and q["bid"] < q["last"] < q["ask"]
    assert stopchase.untrusted(q, time.time()) is None
    assert 5 < stream.read(tmp_path)["VIX"]["last"] < 60
    clock.advance(600)
    assert stopchase.stream_quotes(tmp_path) == {}       # an old quote file is not used
