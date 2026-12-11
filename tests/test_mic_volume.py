"""Microphone off and volume (ChangeVideoSettings audio.volume, off = 0) change the sound.

A live probe of Protect 7.3.74: micVolume 100 -> 95 sends 95, isMicEnabled -> false sends 0.
"""
import asyncio
import copy
import json
import logging

import pytest

from Unifi import frigate_config as FC
from Unifi.drivers import stream_driver as sd
from Unifi.drivers.source_audio import av_cmd, copy_cmd, mic_volume, opus_cmd
from Unifi.drivers.source_tap import SourceTap
from Unifi.drivers.stream_driver import StreamDriver
from Unifi.utils.settings_manager import SettingsManager
from Unifi.wss_manager import CameraMessage, ControllerMessage, SettingsHandlers

RTSP = "rtsp://127.0.0.1:8554/cam?video&audio"
FLV_URL = "http://127.0.0.1:1984/api/stream.flv?src=cam"
VIDS = ("video1", "video2", "video3")

# The commands as they were before the volume was applied.
AV_FULL = ["ffmpeg", "-loglevel", "error", "-rtsp_transport", "tcp", "-analyzeduration", "2000000", "-i", RTSP,
           "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy",
           "-c:a", "aac", "-ar", "48000", "-ac", "1", "-b:a", "64k", "-f", "flv", "-"]
OPUS_FULL = ["ffmpeg", "-loglevel", "error", "-rtsp_transport", "tcp", "-analyzeduration", "2000000", "-i", RTSP,
             "-map", "0:a:0", "-vn", "-c:a", "libopus", "-ar", "48000", "-ac", "1", "-b:a", "32k",
             "-frame_duration", "20", "-application", "lowdelay",
             "-page_duration", "20000", "-flush_packets", "1", "-f", "ogg", "-"]
COPY_FULL = ["ffmpeg", "-loglevel", "error", "-analyzeduration", "2000000",
             "-i", FLV_URL, "-c", "copy", "-f", "flv", "-"]


def _stored(volume):
    return {} if volume is None else {"lastReceived": {"ChangeVideoSettings": {"audio": {"volume": volume}}}}


def _without_filter(cmd):
    i = cmd.index("-af")
    return cmd[:i] + cmd[i + 2:], cmd[i + 1]


@pytest.mark.parametrize("volume", [None, 100])
def test_commands_unchanged_with_nothing_stored_or_full_volume(volume):
    v = mic_volume(_stored(volume))
    assert v == 100
    assert av_cmd(RTSP, v) == av_cmd(RTSP) == AV_FULL
    assert opus_cmd(RTSP, v) == opus_cmd(RTSP) == OPUS_FULL
    assert copy_cmd(FLV_URL, v) == COPY_FULL
    assert "-af" not in StreamDriver._build_upstream_compat_ffmpeg_cmd(None, FLV_URL, "s", v)


@pytest.mark.parametrize("volume,gain", [(50, "volume=0.50"), (95, "volume=0.95"), (0, "volume=0.00")])
def test_commands_apply_the_volume_and_keep_both_tracks(volume, gain):
    v = mic_volume(_stored(volume))
    for cmd, full in ((av_cmd(RTSP, v), AV_FULL), (opus_cmd(RTSP, v), OPUS_FULL)):
        rest, filt = _without_filter(cmd)
        assert filt == gain and rest == full  # same maps and codecs: the track stays, the video is copied
        assert "-an" not in cmd
    # The paths without the RTSP reader can carry the source's own sound too.
    copied = copy_cmd(FLV_URL, v)
    assert _without_filter(copied)[1] == gain and copied[copied.index("-c:a") + 1] == "aac"
    assert copied[copied.index("-c") + 1] == "copy"
    assert _without_filter(StreamDriver._build_upstream_compat_ffmpeg_cmd(None, FLV_URL, "s", v))[1] == gain


def test_mic_volume_reading():
    assert mic_volume(_stored(250)) == 100 and mic_volume(_stored(-3)) == 0
    assert mic_volume(_stored("x")) == 100 and mic_volume({"lastReceived": {"ChangeVideoSettings": {}}}) == 100


# --- the running streams -------------------------------------------------------------------------

class _Settings(SettingsManager):
    __setitem__ = SettingsManager.set  # like the camera's CameraSettings


class _Writer:
    def write(self, data):
        pass

    async def drain(self):
        pass

    def close(self):
        pass

    async def wait_closed(self):
        pass


class _Proc:
    stdout = None
    returncode = None

    def terminate(self):
        self.returncode = 0

    async def wait(self):
        return 0


class _World:
    """A real StreamDriver with ffmpeg and the 7550 connection faked; records what starts and stops."""

    def __init__(self, monkeypatch, settings, audio=True):
        self.readers, self.encoders, self.pushes, self.closed = [], [], [], []
        world = self

        async def has_audio(url):
            return audio

        def start(tap):
            tap.loop = asyncio.get_running_loop()
            tap._task = tap.loop.create_task(asyncio.sleep(3600))
            world.readers.append((tap.name, tap.cmd))

        close = SourceTap.close

        async def closing(tap):
            world.closed.append(tap.name)
            await close(tap)

        async def open_connection(host, port, ssl=None):
            world.pushes.append(port)
            return None, _Writer()

        async def exec_(*cmd, **kw):
            world.encoders.append(list(cmd))
            return _Proc()

        monkeypatch.setattr(sd, "has_audio", has_audio)
        monkeypatch.setattr(SourceTap, "start", start)
        monkeypatch.setattr(SourceTap, "close", closing)
        monkeypatch.setattr(sd.asyncio, "open_connection", open_connection)
        monkeypatch.setattr(sd.asyncio, "create_subprocess_exec", exec_)
        monkeypatch.setattr(sd.shutil, "which", lambda _: "/usr/bin/ffmpeg")

        self.driver = StreamDriver(settings, logging.getLogger("test"))
        self.driver._get_stream_url = lambda vid: f"{FLV_URL}_{vid}"

        async def no_ingest(force=False):
            return True

        self.driver.ensure_ingest = no_ingest

    def clear(self):
        for log in (self.readers, self.encoders, self.pushes, self.closed):
            log.clear()


def _channel(port):
    return {"type": "h264", "avSerializer": {"type": "extendedFlv", "parameters": {"streamName": "s"},
                                             "destinations": [f"tcp://192.0.2.1:{port}"]}}


CHANNELS = {vid: _channel(7550 + n) for n, vid in enumerate(VIDS)}


def _handler(driver, settings):
    class Proto:
        sent = []

        def build_reply(self, in_msg, payload):
            return CameraMessage.reply_to(in_msg, 1, payload)

        async def send(self, ws, msg):
            self.sent.append(json.loads(msg.to_json()))

    h = SettingsHandlers.__new__(SettingsHandlers)
    h.settings, h.driver, h.protocol = settings, driver, Proto()
    h.log = logging.getLogger("test")
    h._device_id = lambda: "00:00:5E:00:53:C1"
    return h  # _persist_incoming_payload is the real one


async def _send(handler, payload):
    await handler.on_change_video_settings(None, ControllerMessage.from_json(json.dumps({
        "from": "UniFiVideo", "to": "ubnt_avclient", "functionName": "ChangeVideoSettings",
        "messageId": 1, "inResponseTo": 0, "responseExpected": True, "payload": payload})))
    await handler.wait_video_work()


def _gain(cmd):
    return cmd[cmd.index("-af") + 1] if "-af" in cmd else None


async def _finish(world, handler=None):
    if handler is not None:
        await handler.stop_background()
    await world.driver.shutdown()


def test_audio_only_message_changes_the_sound_of_the_open_channels_only(monkeypatch, tmp_path):
    settings = _Settings(tmp_path / "cam.json")

    async def go():
        w = _World(monkeypatch, settings)
        h = _handler(w.driver, settings)
        # Protect has High and Low open; Medium has no destination (live view closed).
        await _send(h, {"video": {"video1": _channel(7550), "video3": _channel(7552)}})
        await w.driver._get_tap("video2", w.driver._get_stream_url("video2"))  # warm reader only
        assert sorted(w.driver._push_sessions) == ["video1", "video3"]
        for volume, gain in ((0, "volume=0.00"), (50, "volume=0.50"), (100, None)):
            w.clear()
            await _send(h, {"audio": {"volume": volume}})
            assert sorted(w.pushes) == [7550, 7552]  # the open channels; Medium gets no push
            assert sorted(w.driver._push_sessions) == ["video1", "video3"]
            assert sorted(name for name, _ in w.readers) == list(VIDS)
            assert {_gain(cmd) for _, cmd in w.readers} == {gain}
            assert len(w.encoders) == 2 and {_gain(cmd) for cmd in w.encoders} == {gain}
            assert all(w.driver._push_sessions[v]["key"] for v in ("video1", "video3"))
            stored = settings.get("videoSettings")["video"]
            assert stored["video1"]["status"] == "started"  # not left at "queued"
            # The same volume again: nothing restarts.
            w.clear()
            await _send(h, {"audio": {"volume": volume}})
            assert (w.readers, w.encoders, w.pushes, w.closed) == ([], [], [], [])
        await _finish(w, h)

    asyncio.run(go())


def test_audio_only_message_does_not_open_a_stored_channel_that_is_not_pushing(monkeypatch, tmp_path):
    settings = _Settings(tmp_path / "cam.json")
    settings.update({"lastReceived.ChangeVideoSettings": {"video": copy.deepcopy(CHANNELS)}})

    async def go():
        w = _World(monkeypatch, settings)
        h = _handler(w.driver, settings)
        await _send(h, {"audio": {"volume": 0}})
        assert (w.pushes, w.readers, w.encoders) == ([], [], [])
        await _finish(w, h)

    asyncio.run(go())
    assert mic_volume(settings) == 0


def test_volume_with_one_channel_in_the_message_reaches_the_others_without_a_second_restart(monkeypatch, tmp_path):
    settings = _Settings(tmp_path / "cam.json")

    async def go():
        w = _World(monkeypatch, settings)
        h = _handler(w.driver, settings)
        await _send(h, {"video": copy.deepcopy(CHANNELS)})
        w.clear()
        await _send(h, {"audio": {"volume": 0}, "video": {"video1": _channel(7550)}})
        assert sorted(w.pushes) == [7550, 7551, 7552]  # each once
        assert {_gain(cmd) for cmd in w.encoders} == {"volume=0.00"}
        assert {t.volume for t in w.driver._taps.values()} == {0}
        await _finish(w, h)

    asyncio.run(go())


def test_a_muted_camera_starts_muted_after_a_restart_of_the_bridge(monkeypatch, tmp_path):
    path = tmp_path / "cam.json"

    async def before():
        settings = _Settings(path)
        w = _World(monkeypatch, settings)
        h = _handler(w.driver, settings)
        await _send(h, {"video": copy.deepcopy(CHANNELS)})
        await _send(h, {"audio": {"volume": 0}})
        await _send(h, {"video": {"video2": _channel(7551)}})  # a later message without audio
        await _finish(w, h)

    async def after():
        settings = _Settings(path)  # new process, same file
        w = _World(monkeypatch, settings)
        await w.driver.apply_video_settings({"video": copy.deepcopy(CHANNELS)})  # the connect-time apply
        await asyncio.sleep(0)
        assert len(w.readers) == 3 and len(w.encoders) == 3
        assert {_gain(cmd) for _, cmd in w.readers} == {"volume=0.00"}
        assert {_gain(cmd) for cmd in w.encoders} == {"volume=0.00"}
        await _finish(w)

    asyncio.run(before())
    asyncio.run(after())


def _tag(kind, payload):
    return bytes([kind]) + len(payload).to_bytes(3, "big") + bytes(7) + payload + bytes(4)


KEYFRAME = _tag(9, b"\x17\x01\x00\x00\x00x")


@pytest.mark.parametrize("copied_sound", [False, True])
def test_stream_without_the_audio_reader(monkeypatch, tmp_path, copied_sound):
    """Video only: not restarted (its next start still gets the volume). With the source's sound
    copied into the stream: restarted, re-encoded at the volume."""
    settings = _Settings(tmp_path / "cam.json")

    async def go():
        w = _World(monkeypatch, settings, audio=False)
        h = _handler(w.driver, settings)
        await _send(h, {"video": {"video1": _channel(7550)}})
        tap = w.driver._taps["video1"]
        tap._on_tag(KEYFRAME)
        if copied_sound:
            tap._on_tag(_tag(8, b"\xaf\x01x"))
        w.clear()
        await _send(h, {"audio": {"volume": 0}})
        if copied_sound:
            assert w.pushes == [7550] and w.closed == ["video1"]
            assert [_gain(cmd) for _, cmd in w.readers] == ["volume=0.00"]
        else:
            assert (w.readers, w.pushes, w.closed) == ([], [], [])
            assert _gain(tap.cmd) == "volume=0.00"
        await _finish(w, h)

    asyncio.run(go())


def test_upstream_compat_restarts_with_the_volume(monkeypatch, tmp_path):
    settings = _Settings(tmp_path / "cam.json")
    settings.update({"stream.pushMode": "upstream_compat"})

    async def go():
        w = _World(monkeypatch, settings)
        h = _handler(w.driver, settings)

        async def idle(*args):
            await asyncio.sleep(3600)

        w.driver._pump_stream_upstream_compat = idle
        await _send(h, {"video": {"video1": _channel(7550)}})
        w.clear()
        await _send(h, {"audio": {"volume": 50}})
        assert w.pushes == [7550]
        assert [_gain(cmd) for cmd in w.encoders if cmd[0] == "ffmpeg"] == ["volume=0.50"]
        await _finish(w, h)

    asyncio.run(go())


# --- Frigate -------------------------------------------------------------------------------------

def test_frigate_audio_detection_is_off_at_volume_0_and_on_again_at_100():
    settings = {
        "frigate": {"enabled": True},
        "device": {"mac": "00:00:5E:00:53:C1"},
        "streams": {"stream0": {"go2rtcChannel": "cam", "width": 1280, "height": 720}},
        "lastReceived": {"ChangeVideoSettings": {"audio": {"volume": 0}},
                         "ChangeAudioEventsSettings": {"enableAlrmSpeak": 1}},
    }
    off = FC.camera_config(settings, audio_source=True)[1]["audio"]
    assert off["enabled"] is False
    settings["lastReceived"]["ChangeVideoSettings"]["audio"]["volume"] = 100
    on = FC.camera_config(settings, audio_source=True)[1]["audio"]
    assert on["enabled"] is True and on["listen"] == off["listen"] != [] and on["min_volume"] == 25
