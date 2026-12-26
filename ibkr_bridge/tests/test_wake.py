"""Fast taps (wake.py): the loops' sleep returns early on a wake, never busy-loops, and falls back to sleeping."""
import time

from ibkr_bridge import wake


def test_wait_returns_early_on_a_wake():
    w = wake.Waker("https://example.supabase.co", "sb_publishable_test")      # not started: no network
    assert w.ws_url.startswith("wss://example.supabase.co/realtime/v1/websocket?apikey=")
    w.event.set()
    t0 = time.time()
    assert w.wait(5) is True
    assert time.time() - t0 < 1.0
    t0 = time.time()
    assert w.wait(0.2) is False                                             # nothing pending: plain timeout
    assert time.time() - t0 >= 0.2


def test_flood_of_wakes_keeps_a_gap():
    w = wake.Waker("https://example.supabase.co", "k")
    w.wait(0)
    t0 = time.time()
    for _ in range(3):
        w.event.set()
        w.wait(5)
    assert time.time() - t0 >= 2 * wake.MIN_GAP_S


def test_no_remote_is_a_plain_sleep():
    t0 = time.time()
    assert wake.sleep(None, 0.1) is False
    assert time.time() - t0 >= 0.1
