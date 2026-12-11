"""ChangeVideoSettings must not restart healthy forwarders.

Protect re-sends ChangeVideoSettings per channel. Restarting every channel on each one
dropped the other channels' video, Protect re-sent for those, and the camera looped
(thousands of reconnects to 7550; live view never started).
"""
import asyncio
import logging
import time

from Unifi.drivers import stream_driver as sd
from Unifi.drivers.stream_driver import StreamDriver


class _Settings(dict):
    def get(self, key, default=None):
        return super().get(key, default)


DEST = "tcp://192.0.2.1:7550?retryInterval=1&connectTimeout=5"


def _vcfg(stream_name):
    return {
        "type": "h264",
        "avSerializer": {
            "type": "extendedFlv",
            "parameters": {"streamName": stream_name},
            "destinations": [DEST],
        },
    }


def _cfg(**names):
    return {"video": {vid: _vcfg(name) for vid, name in names.items()}}


def _driver(monkeypatch):
    d = StreamDriver.__new__(StreamDriver)  # skip __init__ (needs full settings/logger)
    d.settings = _Settings({})
    d.log = logging.getLogger("test")
    d._push_sessions = {}
    d.started = []
    monkeypatch.setattr(sd.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    d._get_stream_url = lambda vid: f"http://127.0.0.1:1984/api/stream.flv?src={vid}"

    async def fake_start(vid, source_url, host, port, encrypted, dest_display):
        await d._stop_push(vid)
        task = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
        d._push_sessions[vid] = {"task": task, "writer": object(), "started": time.monotonic()}
        d.started.append(vid)
        return True

    d._start_push = fake_start
    return d


def _run(coro_fn):
    async def wrapper():
        try:
            return await coro_fn()
        finally:
            for t in asyncio.all_tasks() - {asyncio.current_task()}:
                t.cancel()

    return asyncio.run(wrapper())


def test_only_requested_channel_is_started(monkeypatch):
    d = _driver(monkeypatch)

    async def go():
        await d.apply_video_settings(_cfg(video1="a", video2="b", video3="c"))
        d.started.clear()
        await d.apply_video_settings(_cfg(video1="a", video2="b", video3="c2"), only={"video3"})
        return list(d.started)

    assert _run(go) == ["video3"]


def test_repeat_of_same_config_keeps_healthy_forwarder(monkeypatch):
    d = _driver(monkeypatch)

    async def go():
        await d.apply_video_settings(_cfg(video1="a"))
        d._push_sessions["video1"]["last_write"] = time.monotonic()
        d.started.clear()
        out = await d.apply_video_settings(_cfg(video1="a"), only={"video1"})
        return list(d.started), out["video"]["video1"]["status"]

    assert _run(go) == ([], "started")


def test_stalled_forwarder_is_restarted(monkeypatch):
    d = _driver(monkeypatch)

    async def go():
        await d.apply_video_settings(_cfg(video1="a"))
        d._push_sessions["video1"]["last_write"] = time.monotonic() - 60
        d.started.clear()
        await d.apply_video_settings(_cfg(video1="a"))
        return list(d.started)

    assert _run(go) == ["video1"]


def test_new_stream_name_restarts(monkeypatch):
    d = _driver(monkeypatch)

    async def go():
        await d.apply_video_settings(_cfg(video1="a"))
        d._push_sessions["video1"]["last_write"] = time.monotonic()
        d.started.clear()
        await d.apply_video_settings(_cfg(video1="b"))
        return list(d.started)

    assert _run(go) == ["video1"]


def test_protect_request_reconnects_even_a_healthy_forwarder(monkeypatch):
    """Protect's ChangeVideoSettings means "(re)open this stream": it waits for a new push
    connection and deletes/retries the stream every ~40 s if none arrives."""
    d = _driver(monkeypatch)

    async def go():
        await d.apply_video_settings(_cfg(video1="a", video3="c"))
        for vid in ("video1", "video3"):
            d._push_sessions[vid]["last_write"] = time.monotonic()
        d.started.clear()
        await d.apply_video_settings(_cfg(video1="a", video3="c"), only={"video3"}, restart=True)
        return list(d.started)

    assert _run(go) == ["video3"]
