"""ChangeVideoSettings replies must carry video.videoMode as a plain string.

Protect 7.3.74 takes the video mode from the reply's video.videoMode and re-sends
{video: {videoMode}} until it matches. The proxy replied with an
object there (or nothing), so Protect looped on ChangeVideoSettings (~1000/min on Driveway).
"""
import asyncio
import json
import logging

from Unifi.wss_manager import ControllerMessage, SettingsHandlers, _normalize_video_mode_keys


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
        from Unifi.wss_manager import CameraMessage

        self._n += 1
        return CameraMessage.reply_to(in_msg, self._n, payload)

    async def send(self, ws, msg):
        self.sent.append(json.loads(msg.to_json()))


class _Driver:
    def __init__(self):
        self.calls = []

    async def ensure_ingest(self):
        return True

    def get_stream_url(self, vid):
        return "http://127.0.0.1:1984/api/stream.flv?src=x"

    async def apply_video_settings(self, cfg, only=None, restart=False):
        self.calls.append(only)
        return {"video": {}}


def _handler(stored=None):
    h = SettingsHandlers.__new__(SettingsHandlers)
    h.settings = _Settings(stored or {})
    h.driver = _Driver()
    h.log = logging.getLogger("test")
    h.protocol = _Proto()
    h._persist_incoming_payload = lambda fn, p: None
    h._device_id = lambda: "00:00:5E:00:53:02"
    return h


def _msg(payload):
    return ControllerMessage.from_json(json.dumps({
        "from": "UniFiVideo", "to": "ubnt_avclient", "functionName": "ChangeVideoSettings",
        "messageId": 41411, "inResponseTo": 0, "responseExpected": True, "payload": payload,
    }))


CHANNEL = {
    "type": "h264",
    "avSerializer": {
        "type": "extendedFlv",
        "parameters": {"streamName": "abc"},
        "destinations": ["tcp://192.0.2.1:7550?retryInterval=1&connectTimeout=5"],
    },
}


def test_query_reply_has_string_video_mode():
    h = _handler()
    asyncio.run(h.on_change_video_settings(None, _msg({})))
    video = h.protocol.sent[-1]["payload"]["video"]
    assert video["videoMode"] == "default"
    assert isinstance(video["video1"], dict)


def test_wrapped_video_mode_from_protect_is_unwrapped_and_channels_untouched():
    stored = {"lastReceived": {"ChangeVideoSettings": {"video": {"video1": CHANNEL, "downScaleMode": {"x": 1}}}}}
    h = _handler(stored)
    wrapped = {"videoMode": "default", "hdrMode": "off", "downScaleMode": "original", "type": "h264", "enabled": True}

    async def go():
        await h.on_change_video_settings(None, _msg({"video": {"videoMode": wrapped}}))
        await h.wait_video_work()  # the forwarder work runs after the reply

    asyncio.run(go())
    video = h.protocol.sent[-1]["payload"]["video"]
    assert video["videoMode"] == "default"
    assert "downScaleMode" not in video  # object without an inner value is dropped
    assert h.driver.calls == [{"videoMode"}]  # no channel forwarder touched


def test_normalize_helper():
    v = {"videoMode": {"videoMode": "highFps"}, "hdrMode": "off", "downScaleMode": {"downScaleMode": 0}}
    _normalize_video_mode_keys(v)
    assert v == {"videoMode": "highFps", "hdrMode": "off", "downScaleMode": 0}


def test_reply_channels_keep_dimensions_when_stored_entry_lacks_them():
    """Regression: stored channel entries replaced the defaults, so replies had no width/height."""
    stored = {
        "streams": {"stream0": {"width": 1920, "height": 1080}},
        "lastReceived": {"ChangeVideoSettings": {"video": {"video1": CHANNEL, "video2": CHANNEL, "video3": CHANNEL}}},
    }
    h = _handler(stored)
    asyncio.run(h.on_change_video_settings(None, _msg({})))
    video = h.protocol.sent[-1]["payload"]["video"]
    for vid in ("video1", "video2", "video3"):
        assert video[vid]["width"] == 1920 and video[vid]["height"] == 1080
        assert video[vid]["avSerializer"]["type"] == "extendedFlv"
        assert isinstance(video[vid]["streamId"], int)


def test_reply_sizes_follow_the_streams_sent_on_each_channel():
    """video2 carries settings stream1 (Medium), video3 stream2 (Low): sizes must match."""
    stored = {"streams": {
        "stream0": {"width": 1920, "height": 1080},
        "stream1": {"width": 1280, "height": 720},
        "stream2": {"width": 640, "height": 360},
    }}
    h = _handler(stored)
    asyncio.run(h.on_change_video_settings(None, _msg({})))
    video = h.protocol.sent[-1]["payload"]["video"]
    assert (video["video1"]["width"], video["video2"]["width"], video["video3"]["width"]) == (1920, 1280, 640)


def test_reply_reports_bitrate_and_fps_per_channel_like_a_g4():
    """Protect's "Auto" quality chooses channels by bitrate (channel.bitrate <- bitRateVbrMax)."""
    stored = {
        "streams": {
            "stream0": {"width": 1920, "height": 1080, "fps": 15.0, "bitrate": 2_000_000},
            "stream1": {"width": 1280, "height": 720, "fps": 15.0},
            "stream2": {"width": 640, "height": 360, "fps": 15.0},
        },
        "lastReceived": {"ChangeVideoSettings": {"video": {
            "video1": {**CHANNEL, "fps": None, "bitRateVbrMax": None},
            "video2": CHANNEL, "video3": CHANNEL,
        }}},
    }
    h = _handler(stored)
    asyncio.run(h.on_change_video_settings(None, _msg({})))
    video = h.protocol.sent[-1]["payload"]["video"]
    assert [video[v]["bitRateVbrMax"] for v in ("video1", "video2", "video3")] == [2_000_000, 2_000_000, 300_000]
    assert all(video[v]["fps"] == 15 and 15 in video[v]["validFpsValues"] for v in ("video1", "video2", "video3"))
    assert video["video1"]["validBitrateRangeMin"] <= video["video1"]["bitRateVbrMax"] <= video["video1"]["validBitrateRangeMax"]


def test_requested_mode_wins_over_a_stale_stored_mode():
    """Regression 2026-11-28: a stored top-level videoMode outranked the mode Protect asked for, so
    the reply never matched and Protect re-sent ChangeVideoSettings ~25 times a second."""
    for stored_mode, asked in (("default", "highFps"), ("highFps", "default")):
        stored = {"lastReceived": {"ChangeVideoSettings": {"videoMode": stored_mode,
                                                           "video": {"videoMode": stored_mode, "video1": CHANNEL}}}}
        h = _handler(stored)
        asyncio.run(h.on_change_video_settings(None, _msg({"video": {"videoMode": asked}})))
        reply = h.protocol.sent[-1]["payload"]
        assert reply["video"]["videoMode"] == asked
        assert reply["videoMode"] == asked


def test_requested_hdr_and_downscale_modes_win_too():
    stored = {"lastReceived": {"ChangeVideoSettings": {"hdrMode": "off", "downScaleMode": "original", "video": {}}}}
    h = _handler(stored)
    asyncio.run(h.on_change_video_settings(None, _msg({"video": {"hdrMode": "superHdr", "downScaleMode": "level1"}})))
    reply = h.protocol.sent[-1]["payload"]
    assert reply["hdrMode"] == "superHdr" and reply["downScaleMode"] == "level1"


def test_query_after_a_mode_change_reports_the_new_mode():
    """Protect sends {video: {videoMode: X}}, then an empty ChangeVideoSettings as a query; the
    query reply must say X too, or Protect starts over (the loop seen live on Driveway)."""
    stored = {"lastReceived": {"ChangeVideoSettings": {"videoMode": "default", "video": {"videoMode": "default"}}}}
    h = _handler(stored)
    asyncio.run(h.on_change_video_settings(None, _msg({"video": {"videoMode": "highFps"}})))
    asyncio.run(h.on_change_video_settings(None, _msg({"video": {}})))
    asyncio.run(h.on_change_video_settings(None, _msg({})))
    for sent in h.protocol.sent[-3:]:
        assert sent["payload"]["video"]["videoMode"] == "highFps"
