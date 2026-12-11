"""ChangeVideoSettings is answered at once; snapshot ingest and forwarder starts run after the reply.

2026-11-29 08:22 reconnect: Protect gives each request 5 s and sends several ChangeVideoSettings
back to back. The handler awaited ensure_ingest and the forwarder (re)start (behind the apply lock
held by the connect-time apply) before replying: 4.2 s on Driveway (its next request, with the
channel fps/bitrate, then timed out in Protect) and 14 s on the Front Door. Protect discarded those
replies, so the channel ranges in them never reached it.
"""
import asyncio
import copy
import json
import logging
import time
from types import SimpleNamespace

from Unifi.drivers import stream_driver as sd
from Unifi.drivers.stream_driver import StreamDriver
from Unifi.wss_manager import (
    CameraMessage,
    ControllerMessage,
    HandlerRegistry,
    SettingsHandlers,
    WssManager,
    WssProtocol,
)

SLOW = 3.0  # a slow camera / go2rtc
FAST = 0.5  # what a reply may take
DEST = "tcp://192.0.2.1:7550?retryInterval=1&connectTimeout=5"
DEST2 = "tcp://192.0.2.1:7551?retryInterval=1&connectTimeout=5"


class _Settings(dict):
    def get(self, key, default=None):
        node = self
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node


class _Proto:
    def __init__(self):
        self.sent = []
        self._n = 0

    def build_reply(self, in_msg, payload):
        self._n += 1
        return CameraMessage.reply_to(in_msg, self._n, payload)

    async def send(self, ws, msg):
        self.sent.append((time.monotonic(), json.loads(msg.to_json())))


class SlowDriver:
    """ensure_ingest and the forwarder start both take `delay` seconds."""

    def __init__(self, delay=SLOW, fail_on=None):
        self.delay, self.fail_on, self.events = delay, fail_on, []

    def get_stream_url(self, vid):
        return "rtsp://127.0.0.1:8554/x"

    def _get_push_mode(self):
        return "protect_native"

    async def ensure_ingest(self):
        self.events.append("ingest")
        await asyncio.sleep(self.delay)

    async def apply_video_settings(self, cfg, only=None, restart=False):
        tag = ("apply", tuple(sorted(only)) if only else None, restart)
        self.events.append(tag)
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.events.append("apply cancelled")
            raise
        if self.fail_on is not None and tag == self.fail_on:
            raise RuntimeError("forwarder failed")
        self.events.append("apply done")
        vids = only or [v for v in cfg.get("video", {}) if v.startswith("video")]
        dest = cfg["video"]["video1"]["avSerializer"]["destinations"][0]
        return {"video": {v: {"status": "started", "destination": dest, "pushMode": "protect_native"} for v in vids}}


def _channel(dest=DEST, name="abc"):
    return {"type": "h264", "avSerializer": {"type": "extendedFlv", "parameters": {"streamName": name},
                                             "destinations": [dest]}}


def _handler(driver, stored=None):
    s = _Settings(stored if stored is not None else {
        "streams": {"stream0": {"width": 2304, "height": 1296, "fps": 15.0},
                    "stream1": {"width": 1280, "height": 720, "fps": 15.0},
                    "stream2": {"width": 640, "height": 360, "fps": 15.0}},
        "lastReceived": {"ChangeVideoSettings": {"video": {"video1": _channel(), "video2": _channel(), "video3": _channel()}}},
    })
    h = SettingsHandlers.__new__(SettingsHandlers)
    h.settings, h.driver, h.protocol = s, driver, _Proto()
    h.log = logging.getLogger("test")
    h._device_id = lambda: "00:00:5E:00:53:02"

    def persist(fn, payload):  # nested, like the real settings' dotted update
        s.setdefault("lastReceived", {})[fn] = copy.deepcopy(payload)

    h._persist_incoming_payload = persist
    return h


def _msg(payload, mid):
    return ControllerMessage.from_json(json.dumps({
        "from": "UniFiVideo", "to": "ubnt_avclient", "functionName": "ChangeVideoSettings",
        "messageId": mid, "inResponseTo": 0, "responseExpected": True, "payload": payload,
    }))


# The three requests of the 08:22 reconnect (Driveway): audio only, the channels, the empty query.
AUDIO_ONLY = {"audio": {"bitRate": 64000, "volume": 100}}
CHANNELS = {"video": {
    "video1": {"fps": 15, "bitRateVbrMax": 4000000, "nMultiplier": 5, "autoFps": True, "autoBitrate": True},
    "video2": {"fps": 15, "nMultiplier": 2, "autoFps": True, "autoBitrate": True},
    "video3": {"fps": 15, "nMultiplier": 1, "autoFps": True, "autoBitrate": True},
}}
QUERY = {}


def test_reply_does_not_wait_for_a_slow_ingest_or_forwarder():
    d = SlowDriver()
    h = _handler(d)

    async def go():
        t0 = time.monotonic()
        await h.on_change_video_settings(None, _msg(CHANNELS, 13173))
        took = h.protocol.sent[0][0] - t0
        await asyncio.sleep(0.05)
        await h.stop_background()  # the connection ends while the stream work still runs
        return took

    took = asyncio.run(go())
    assert took < FAST
    reply = h.protocol.sent[0][1]
    assert reply["inResponseTo"] == 13173
    p = reply["payload"]
    assert p["statusCode"] == 0 and p["status"] == "ok" and p["video"]["videoMode"] == "default"
    for vid in ("video1", "video2", "video3"):
        ch = p["video"][vid]
        # What Protect reads from the reply is all there without the stream start.
        assert ch["fps"] == 15 and ch["validFpsValues"] and ch["width"] and ch["height"]
        assert ch["validBitrateRangeMin"] <= ch["bitRateVbrMax"] <= ch["validBitrateRangeMax"]
        assert ch["avSerializer"]["destinations"] == [DEST]
        # The Bridge's own fields: known/requested values, the outcome follows in videoSettings.
        assert ch["status"] == "queued" and ch["destination"] == DEST and ch["pushMode"] == "protect_native"
    assert d.events[:1] == ["ingest"]  # started in the background, then cancelled
    assert "apply done" not in d.events


def test_back_to_back_requests_are_each_answered_fast():
    d = SlowDriver()
    h = _handler(d)

    async def go():
        took = []
        for mid, payload in ((13170, AUDIO_ONLY), (13173, CHANNELS), (13178, QUERY)):
            t0 = time.monotonic()
            await h.on_change_video_settings(None, _msg(payload, mid))  # one at a time, like handle_rx
            took.append(h.protocol.sent[-1][0] - t0)
        await h.stop_background()
        return took

    t_start = time.monotonic()
    took = asyncio.run(go())
    assert all(t < FAST for t in took), took
    assert time.monotonic() - t_start < FAST * 3
    assert [s[1]["inResponseTo"] for s in h.protocol.sent] == [13170, 13173, 13178]
    assert all(s[1]["payload"]["statusCode"] == 0 for s in h.protocol.sent)


def test_background_work_runs_in_request_order_and_records_the_outcome():
    d = SlowDriver(delay=0.05)
    h = _handler(d)

    async def go():
        for mid, payload in ((13170, AUDIO_ONLY), (13173, CHANNELS), (13178, QUERY)):
            await h.on_change_video_settings(None, _msg(payload, mid))
        assert "apply done" not in d.events  # all three replies went out first
        await h.wait_video_work()
        await h.stop_background()

    asyncio.run(go())
    applies = [e for e in d.events if isinstance(e, tuple)]
    assert applies == [  # audio only: no channel is opened or closed (test_mic_volume.py)
        ("apply", ("video1", "video2", "video3"), True),  # Protect asks for the channels: reopen them
        ("apply", None, False),  # the query
    ]
    # Never interleaved: each job's ingest + apply ends before the next starts.
    assert d.events == ["ingest", "ingest", applies[0], "apply done", "ingest", applies[1], "apply done"]
    stored = h.settings["videoSettings"]["video"]["video1"]
    assert stored["status"] == "started" and stored["destination"] == DEST


def test_a_failed_forwarder_start_is_logged_and_later_work_still_runs(caplog):
    d = SlowDriver(delay=0.01, fail_on=("apply", ("video1", "video2", "video3"), True))
    h = _handler(d)

    async def go():
        await h.on_change_video_settings(None, _msg(CHANNELS, 1))
        await h.on_change_video_settings(None, _msg(QUERY, 2))
        await h.wait_video_work()
        await h.stop_background()

    with caplog.at_level(logging.ERROR):
        asyncio.run(go())
    assert all(s[1]["payload"]["statusCode"] == 0 for s in h.protocol.sent)
    assert "apply_video_settings failed: forwarder failed" in caplog.text
    assert d.events[-1] == "apply done"  # the query's work ran after the failure


def test_connection_end_cancels_the_background_work():
    """_serve_loop's end (WssProtocol.stop_background) cancels the queued stream work before the
    driver shutdown, so nothing is started on a connection that is gone."""
    d = SlowDriver()
    h = _handler(d)
    proto = WssProtocol.__new__(WssProtocol)
    proto.log = logging.getLogger("test")
    proto.handlers = HandlerRegistry()
    proto.handlers.background.append(h)
    msgs = [(13170, AUDIO_ONLY), (13173, CHANNELS), (13178, QUERY)]

    async def handle_rx(ws, incoming):
        mid, payload = incoming
        await h.on_change_video_settings(ws, _msg(payload, mid))

    proto.handle_rx = handle_rx

    class Ws:
        def __init__(self):
            self.items = list(msgs)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self.items:
                await asyncio.sleep(0.1)  # Protect closes the connection a moment later
                raise StopAsyncIteration
            await asyncio.sleep(0)
            return self.items.pop(0)

        async def close(self, code=1000, reason=""):
            return None

    m = WssManager.__new__(WssManager)
    m.settings = {"wss.skipHello": True}
    m.log = logging.getLogger("test")
    m.stop_event = SimpleNamespace(is_set=lambda: False)
    m.driver = d
    m.protocol = proto
    m.motion = SimpleNamespace(reset=lambda: None)

    t0 = time.monotonic()
    asyncio.run(m._serve_loop(Ws()))
    assert time.monotonic() - t0 < 2  # did not wait for the 3 s stream work
    assert len(h.protocol.sent) == 3
    assert "apply done" not in d.events
    assert h._video_worker is None


def test_a_new_destination_still_restarts_the_forwarder(monkeypatch):
    """Through the real driver: Protect moving a channel to another 7550 destination reopens it."""
    d = StreamDriver.__new__(StreamDriver)
    d.settings, d.log, d._push_sessions, started = _Settings({}), logging.getLogger("test"), {}, []
    monkeypatch.setattr(sd.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    d._get_stream_url = lambda vid: f"rtsp://127.0.0.1:8554/{vid}"

    async def no_ingest():
        return True

    async def fake_start(vid, source_url, host, port, encrypted, dest_display):
        await d._stop_push(vid)
        d._push_sessions[vid] = {"task": asyncio.get_running_loop().create_task(asyncio.sleep(3600)),
                                 "writer": object(), "started": time.monotonic(), "last_write": time.monotonic()}
        started.append((vid, port))
        return True

    d.ensure_ingest, d._start_push = no_ingest, fake_start
    h = _handler(d, {"lastReceived": {"ChangeVideoSettings": {"video": {"video1": _channel()}}}})

    async def go():
        await h.on_change_video_settings(None, _msg({"video": {"video1": _channel(DEST)}}, 1))
        await h.wait_video_work()
        await h.on_change_video_settings(None, _msg({"video": {"video1": _channel(DEST2)}}, 2))
        await h.wait_video_work()
        await h.stop_background()
        for session in d._push_sessions.values():
            session["task"].cancel()

    asyncio.run(go())
    assert started == [("video1", 7550), ("video1", 7551)]
    assert h.protocol.sent[-1][1]["payload"]["video"]["video1"]["destination"] == DEST2
    assert h.settings["videoSettings"]["video"]["video1"]["status"] == "started"
    assert h.settings["videoSettings"]["video"]["video1"]["destination"] == DEST2
