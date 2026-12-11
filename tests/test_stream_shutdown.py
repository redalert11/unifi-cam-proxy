"""Readers and forwarders end with the controller connection; the handshake never waits for streams.

2026-11-29: each reconnect left the previous connection's ffmpeg readers running (27 consumers on
one Tapo stream), and the connect sequence opened every stream before reading Protect's messages,
so a slow camera missed the 5 s paramAgreement deadline and Protect dropped it (AUTH_ERROR).
"""
import asyncio
import logging
from types import SimpleNamespace

from Unifi.drivers.stream_driver import StreamDriver
from Unifi.wss_manager import WssManager


class FakeProc:
    def __init__(self):
        self.returncode = None
        self.terminated = False

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.returncode = -9

    async def wait(self):
        return self.returncode


class FakeTap:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class FakeWriter:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


def test_shutdown_stops_forwarders_readers_and_warmups():
    async def go():
        d = StreamDriver({}, logging.getLogger("t"))
        proc, writer, taps = FakeProc(), FakeWriter(), {"video1": FakeTap(), "video2": FakeTap()}
        forever = asyncio.ensure_future(asyncio.sleep(3600))
        warm = asyncio.ensure_future(asyncio.sleep(3600))
        d._push_sessions["video1"] = {"task": forever, "proc": proc, "writer": writer}
        d._taps = dict(taps)
        d._warm_tasks.add(warm)
        await d.shutdown()
        return d, proc, writer, taps, forever, warm

    d, proc, writer, taps, forever, warm = asyncio.run(go())
    assert proc.terminated and writer.closed and forever.cancelled() and warm.cancelled()
    assert all(t.closed for t in taps.values())
    assert d._push_sessions == {} and d._taps == {} and d._tap_loop is None and not d._warm_tasks


def test_apply_video_settings_is_serialised_and_works_on_a_new_loop():
    d = StreamDriver({}, logging.getLogger("t"))
    calls = []

    async def fake_apply(cfg, only=None, restart=False):
        calls.append(("start", cfg))
        await asyncio.sleep(0.01)
        calls.append(("end", cfg))
        return {}

    d._apply_video_settings = fake_apply

    async def two():
        await asyncio.gather(d.apply_video_settings("a"), d.apply_video_settings("b"))

    asyncio.run(two())
    assert [c[0] for c in calls] == ["start", "end", "start", "end"]  # never interleaved
    asyncio.run(d.apply_video_settings("c"))  # next connection = new event loop: no "bound to a different loop"


class FakeWs:
    def __init__(self, messages):
        self.messages = list(messages)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.messages:
            raise StopAsyncIteration
        await asyncio.sleep(0)
        return self.messages.pop(0)

    async def close(self, code=1000, reason=""):
        return None


def test_handshake_is_answered_while_streams_are_still_opening():
    events = []

    async def slow_apply(payload, only=None, restart=False):
        events.append("apply started")
        await asyncio.sleep(0.2)  # a slow camera
        events.append("apply finished")

    async def handle_rx(ws, incoming):
        events.append(f"rx {incoming}")

    m = WssManager.__new__(WssManager)
    m.settings = {"wss.skipHello": True, "videoSettings.raw": {"video": {"video1": {}}}}
    m.log = logging.getLogger("t")
    m.stop_event = SimpleNamespace(is_set=lambda: False)
    m.driver = SimpleNamespace(apply_video_settings=slow_apply)
    m.protocol = SimpleNamespace(handle_rx=handle_rx)
    m.motion = SimpleNamespace(reset=lambda: None)

    async def go():
        await m._serve_loop(FakeWs(["ubnt_avclient_paramAgreement"]))

    asyncio.run(go())
    assert events.index("rx ubnt_avclient_paramAgreement") < events.index("apply started") + 2
    assert "apply finished" not in events  # the connection ended first: the background apply was cancelled


def test_driver_shutdown_runs_when_the_connection_ends():
    calls = []

    async def shutdown():
        calls.append("shutdown")

    m = WssManager.__new__(WssManager)
    m.log = logging.getLogger("t")
    m.driver = SimpleNamespace(shutdown=shutdown)
    asyncio.run(m._shutdown_driver())
    assert calls == ["shutdown"]
    m.driver = SimpleNamespace()  # drivers without shutdown are fine
    asyncio.run(m._shutdown_driver())


def test_stop_ends_the_opus_encoder_of_a_forwarder_that_never_ran():
    """A push task cancelled before its first step never reaches its finally; the Opus encoder
    (an ffmpeg RTSP reader) leaked once per quick restart (Driveway, 2026-11-29)."""

    async def pump():  # stands in for _pump_stream: would end the encoder itself, if it ran
        raise AssertionError("never runs")

    async def go():
        d = StreamDriver({}, logging.getLogger("t"))
        opus, writer = FakeProc(), FakeWriter()
        task = asyncio.ensure_future(pump())
        d._push_sessions["video3"] = {"task": task, "proc": None, "opus_proc": opus, "writer": writer}
        await d._stop_push("video3")  # cancels the task before it was ever scheduled
        return d, opus, writer, task

    d, opus, writer, task = asyncio.run(go())
    assert task.cancelled()
    assert opus.terminated and writer.closed
    assert "video3" not in d._push_sessions
