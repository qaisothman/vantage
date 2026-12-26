"""Fast taps: wakes the server loops as soon as the owner acts in the app.

A trigger in the database (`wake`, supabase/migrations) sends a data-free Realtime broadcast `wake` on topic
`vantage-wake` whenever the owner decides / resizes / reprices an order in the app or the app inserts a request
(Sell now, pause, Ask Claude, a chain read…). This module keeps one websocket open per process and sets an
Event on every wake; `Waker.wait(timeout)` replaces the loops' plain sleep, so a tap is handled within ~1 s.

The broadcast carries no data and the server still reads everything through the secret-gated RPCs, so a fake
wake costs one extra poll and nothing else. Without a websocket (library missing, network down) the loops fall
back to plain polling at their timeout.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time as _time

TOPIC = "vantage-wake"
HEARTBEAT_S = 25
MIN_GAP_S = 0.5          # a flood of wakes never turns into a busy loop


class Waker:
    def __init__(self, url: str, key: str, topic: str = TOPIC, log=None):
        base = url.rstrip("/").replace("https://", "wss://").replace("http://", "ws://")
        self.ws_url = f"{base}/realtime/v1/websocket?apikey={key}&vsn=1.0.0"
        self.topic = f"realtime:{topic}"
        self.log = log or (lambda m: None)
        self.event = threading.Event()
        self.connected = False
        self.joined = False
        self.wakes = 0
        self.last_wake: float | None = None
        self.last_error: str | None = None
        self._last_return = 0.0
        self._thread: threading.Thread | None = None
        self._stop = False

    # ------------------------------------------------------------ public
    def start(self) -> "Waker":
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="vantage-wake", daemon=True)
            self._thread.start()
        return self

    def stop(self):
        self._stop = True

    def wait(self, timeout: float) -> bool:
        """Sleep up to `timeout` s; True when a wake arrived (the caller handles taps at once)."""
        gap = MIN_GAP_S - (_time.time() - self._last_return)
        if gap > 0:
            _time.sleep(gap)
            timeout = max(0.0, timeout - gap)
        woke = self.event.wait(timeout)
        self.event.clear()
        self._last_return = _time.time()
        return woke

    def status(self) -> dict:
        return dict(connected=self.connected, joined=self.joined, wakes=self.wakes,
                    lastWake=round(self.last_wake) if self.last_wake else None, error=self.last_error)

    # ------------------------------------------------------------ the socket
    def _run(self):
        backoff = 2.0
        while not self._stop:
            try:
                asyncio.run(self._session())
                backoff = 2.0
            except Exception as e:  # noqa: BLE001 — reconnect with backoff, polling still works meanwhile
                self.last_error = str(e)[:200]
            self.connected = self.joined = False
            if self._stop:
                return
            _time.sleep(backoff)
            backoff = min(backoff * 2, 120.0)

    async def _session(self):
        import websockets  # missing -> _run records the error, loops keep polling
        ref = 0

        def nxt():
            nonlocal ref
            ref += 1
            return str(ref)

        async with websockets.connect(self.ws_url, open_timeout=15, ping_interval=None, close_timeout=5,
                                      max_size=2 ** 20) as ws:
            self.connected = True
            join_ref = nxt()
            await ws.send(json.dumps(dict(
                topic=self.topic, event="phx_join", ref=join_ref, join_ref=join_ref,
                payload=dict(config=dict(broadcast=dict(ack=False, self=False), presence=dict(key=""),
                                         private=False)))))
            last_hb = _time.time()
            while not self._stop:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=5)
                except asyncio.TimeoutError:
                    raw = None
                if _time.time() - last_hb >= HEARTBEAT_S:
                    await ws.send(json.dumps(dict(topic="phoenix", event="heartbeat", payload={}, ref=nxt())))
                    last_hb = _time.time()
                if raw is None:
                    continue
                try:
                    m = json.loads(raw)
                except ValueError:
                    continue
                ev = m.get("event")
                if ev == "phx_reply" and m.get("ref") == join_ref:
                    ok = (m.get("payload") or {}).get("status") == "ok"
                    self.joined = ok
                    if not ok:
                        raise RuntimeError(f"join refused: {str(m.get('payload'))[:160]}")
                    self.last_error = None
                    self.log("wake: listening for app taps (Realtime)")
                elif ev == "broadcast":
                    self.wakes += 1
                    self.last_wake = _time.time()
                    self.event.set()
                elif ev in ("phx_error", "phx_close") and m.get("topic") == self.topic:
                    raise RuntimeError(f"channel {ev}")


_SHARED: Waker | None = None


def shared(remote, log=None) -> Waker | None:
    """One listener per process (None when there is no Supabase remote)."""
    global _SHARED
    if _SHARED is None and remote is not None and getattr(remote, "url", None) and getattr(remote, "key", None):
        _SHARED = Waker(remote.url, remote.key, log=log).start()
    return _SHARED


def sleep(remote, seconds: float, log=None) -> bool:
    """Drop-in for time.sleep in the loops: returns early (True) on an app tap."""
    try:
        w = shared(remote, log)
    except Exception:  # noqa: BLE001
        w = None
    if w is None:
        _time.sleep(seconds)
        return False
    return w.wait(seconds)
