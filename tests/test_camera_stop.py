"""Stopping a camera closes its live controller connection (it used to stay online in Protect)."""
import asyncio
import logging
import threading

from Unifi.wss_manager import WssManager


class FakeWs:
    def __init__(self):
        self.closed = asyncio.Event()
        self.close_args = None

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self.closed.wait()
        raise StopAsyncIteration

    async def close(self, code=1000, reason=""):
        self.close_args = (code, reason)
        self.closed.set()


def test_close_on_stop_closes_the_connection_when_stopped():
    m = WssManager.__new__(WssManager)
    m.stop_event = threading.Event()
    m.log = logging.getLogger("t")
    ws = FakeWs()

    async def go():
        watcher = asyncio.ensure_future(m._close_on_stop(ws, poll=0.01))
        await asyncio.sleep(0.05)
        assert ws.close_args is None  # still connected while running
        m.stop_event.set()
        async for _ in ws:  # the receive loop ends once the watcher closes the socket
            pass
        await watcher
        return ws.close_args

    assert asyncio.run(go()) == (1000, "camera stopped")
