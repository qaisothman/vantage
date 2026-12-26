"""The example rule: the market filter, the setup, the stop, the size and the exit."""
import pytest

from ibkr_bridge import strategy
from ibkr_bridge.strategy import Bars
from ibkr_bridge.strategy.rules import average_range


def flat(days: int, last: float = 100, price: float = 100, width: float = 1) -> Bars:
    """`days` sessions around `price`, each `width` up and down, and a last close at `last`."""
    closes = [price] * (days - 1) + [last]
    return Bars(high=tuple([price + width] * (days - 1) + [max(last, price + width)]),
                low=tuple([price - width] * (days - 1) + [min(last, price - width)]), close=tuple(closes))


@pytest.mark.parametrize("last, allowed", [(101, True), (99, False)])
def test_the_market_filter_is_the_average_of_200_days(last, allowed):
    assert strategy.market_open(flat(200, last=last)) is allowed


def test_the_market_filter_says_nothing_on_a_short_history():
    assert strategy.market_open(flat(199, last=120)) is None


@pytest.mark.parametrize("last, ready", [(101.01, True), (101, False), (100, False)])
def test_a_setup_needs_a_close_above_the_high_of_the_20_days_before(last, ready):
    s = strategy.setup(flat(30, last=last))
    assert s.ready is ready and s.breakout == 101


def test_a_high_older_than_20_days_does_not_count():
    bars = flat(30, last=102)
    old = Bars(high=(150, *bars.high[1:]), low=bars.low, close=bars.close)
    recent = Bars(high=(*bars.high[:12], 150, *bars.high[13:]), low=bars.low, close=bars.close)
    assert strategy.setup(old).ready and not strategy.setup(recent).ready


def test_the_last_day_is_not_part_of_the_high_it_has_to_pass():
    s = strategy.setup(flat(21, last=105))
    assert s.ready and s.breakout == 101
    assert strategy.setup(flat(20, last=105)) is None


def test_the_daily_range_counts_a_gap():
    assert average_range(flat(30)) == 2
    assert average_range(flat(30, last=110)) == pytest.approx((13 * 2 + 11) / 14)      # the last day: from 99 to 110


def test_the_stop_is_two_ranges_under_the_entry_and_the_exit_is_the_10_day_low():
    s = strategy.setup(flat(30))
    assert strategy.stop(103, s.daily_range) == 99
    bars = flat(30)
    dip = Bars(high=bars.high, low=(*bars.low[:-10], 95, *bars.low[-9:]), close=bars.close)
    older = Bars(high=bars.high, low=(*bars.low[:-11], 95, *bars.low[-10:]), close=bars.close)
    assert strategy.setup(dip).exit == strategy.exit_line(dip) == 95 and strategy.exit_line(older) == 99


@pytest.mark.parametrize("account, entry, stop, n", [(30_000, 103, 99, 37), (30_000, 480, 460, 7), (1_000, 480, 460, 0),
                                                     (30_000, 99, 99, 0), (30_000, 99, 100, 0)])
def test_the_loss_at_the_stop_is_half_a_percent_of_the_account(account, entry, stop, n):
    assert strategy.shares(account, entry, stop) == n and n * (entry - stop) <= account * 0.005


def test_the_text_for_claude_names_the_numbers_of_the_code():
    for part in ("20 days", "200-day", "2 average daily ranges", "0.5% of the account", "last 10 days"):
        assert part in strategy.SUMMARY and part in strategy.JUDGE
    assert len(set(strategy.WATCHLIST)) == len(strategy.WATCHLIST) and strategy.MARKET not in strategy.WATCHLIST
