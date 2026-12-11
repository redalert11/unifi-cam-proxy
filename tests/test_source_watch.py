"""A camera whose video source is gone shows as disconnected in Protect (RED-178).

The real connection loop and close watcher of WssManager run against a SourceWatch with a fake
clock, a fake reader (no ffmpeg) and a fake controller socket."""
import asyncio
import json
import logging
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from Unifi.drivers import source_watch as sw
from Unifi.drivers.source_tap import SourceTap
from Unifi.drivers.stream_driver import StreamDriver
from Unifi.services import wss_service
from Unifi.wss_manager import WssManager
from Web import bridge_health as bh
from Web.bridge_api import build_router
from Web.camera_manager import CameraManager

URL = "http://127.0.0.1:1984/api/stream.flv?src=SIM_TestPattern"
WALL0 = 1_700_000_000.0


class Settings(dict):
    def get(self, key, default=None):
        node = self
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node


def settings(adopted=True):
    mgmt = {"connectionHost": "controller:7442"}
    if adopted:
        mgmt["token"] = "t"
    return Settings(management=mgmt)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def wall(self):
        return WALL0 + self.t - 1000.0


class FakeReader:
    def __init__(self):
        self.last_video_at = None
        self.error = None
        self.polled = []
        self.closes = 0

    async def poll(self, url):
        self.polled.append(url)

    async def close(self):
        self.closes += 1


class FakeDriver:
    def __init__(self, url=URL):
        self.url = url
        self.tap_at = None
        self.dropped = 0

    def get_stream_url(self, vid, quiet=False):
        return self.url

    def last_video_at(self, vid):
        return self.tap_at

    def drop_snapshot(self):
        self.dropped += 1


class FakeWs:
    def __init__(self):
        self.closed = asyncio.Event()
        self.close_args = None

    async def close(self, code=1000, reason=""):
        self.close_args = (code, reason)
        self.closed.set()


def fake_connect(manager, events, closes):
    """Stands in for _connect_and_serve: "connected" until the close watcher closes the socket."""

    async def connect(host, port, token):
        events.append("connect")
        ws = FakeWs()
        watcher = asyncio.ensure_future(manager._close_on_stop(ws, poll=0.002))
        await ws.closed.wait()
        await watcher
        closes.append(ws.close_args)
        events.append("close")

    return connect


def wait_until(condition, timeout=3.0):
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.002)


class Camera:
    def __init__(self, adopted=True, clock=None, name="cam"):
        self.clock = clock or Clock()
        self.settings = settings(adopted)
        self.driver = FakeDriver()
        self.reader = FakeReader()
        self.watch = sw.SourceWatch(self.settings, self.driver, logging.getLogger(name), reader=self.reader,
                                    clock=self.clock, wall=self.clock.wall)
        m = WssManager.__new__(WssManager)
        m.settings, m.log, m.source = self.settings, logging.getLogger(name), self.watch
        m.stop_event, m.token_event = threading.Event(), threading.Event()
        m.SOURCE_HOLD_POLL_S = 0.002
        self.events, self.closes = [], []
        m._connect_and_serve = fake_connect(m, self.events, self.closes)
        self.manager = m
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=m._run_connections, daemon=True)

    def start(self):
        self.step()  # the watch's thread starts before the first connection
        self.thread.start()
        return self

    def step(self):
        self.loop.run_until_complete(self.watch.safe_step())

    def run(self, seconds, video):
        """Pass `seconds` of fake time, one check every 0.5 s, with or without video."""
        for _ in range(int(seconds * 2)):
            self.clock.t += 0.5
            if video:
                self.reader.last_video_at = self.clock.t
            self.step()
        time.sleep(0.03)  # the connection thread reacts
        return self

    @property
    def connected(self):
        return bool(self.events) and self.events[-1] == "connect"

    def stop(self):
        self.manager.stop_event.set()
        if self.thread.is_alive():
            self.thread.join(2)
        assert not self.thread.is_alive()
        self.loop.close()


@pytest.fixture
def cameras():
    made = []

    def make(**kw):
        made.append(Camera(**kw))
        return made[-1]

    yield make
    for cam in made:
        if not cam.loop.is_closed():
            cam.stop()


def running(cameras, **kw):
    cam = cameras(**kw).start()
    cam.run(2, video=True)
    wait_until(lambda: cam.connected)
    return cam


# --- drops and returns -----------------------------------------------------------
def test_a_20_s_drop_changes_nothing(cameras):
    cam = running(cameras)
    cam.run(20, video=False).run(5, video=True).run(20, video=False)
    assert cam.events == ["connect"]
    assert cam.watch.status() == {"online": True, "since": None}
    assert cam.driver.dropped == 0


def test_a_31_s_drop_closes_the_connection_once_and_stays_away(cameras, caplog):
    cam = running(cameras)
    stopped_at = int(cam.clock.wall())
    with caplog.at_level(logging.INFO):
        cam.run(31, video=False)
        wait_until(lambda: not cam.connected)
        cam.run(300, video=False)
    assert cam.events == ["connect", "close"]
    assert cam.closes == [(1000, "camera stopped")]  # what Protect sees for a stopped camera
    assert cam.watch.status() == {"online": False, "since": stopped_at}
    assert cam.driver.dropped == 1
    assert len([r for r in caplog.records if "not answering (no video" in r.getMessage()]) == 1


def test_the_return_reconnects_and_the_30_s_start_again(cameras, caplog):
    cam = running(cameras)
    cam.run(60, video=False)
    wait_until(lambda: cam.events == ["connect", "close"])
    with caplog.at_level(logging.INFO):
        cam.run(0.5, video=True)
        wait_until(lambda: cam.connected)
        cam.run(29, video=False)
    assert cam.events == ["connect", "close", "connect"]
    assert cam.watch.status()["online"] is True
    assert len([r for r in caplog.records if "video is back after" in r.getMessage()]) == 1
    cam.run(2, video=False)
    wait_until(lambda: not cam.connected)


def test_a_flickering_source_does_not_flap(cameras):
    cam = running(cameras)
    for _ in range(20):
        cam.run(8, video=False).run(1, video=True)
    assert cam.events == ["connect"]
    # Gone for good, then a blip: connected again for at least the 30 s, not a few seconds.
    cam.run(40, video=False)
    wait_until(lambda: not cam.connected)
    cam.run(0.5, video=True)
    wait_until(lambda: cam.connected)
    cam.run(28, video=False)
    assert cam.events == ["connect", "close", "connect"]


# --- who reads ---------------------------------------------------------------------
def test_without_a_stream_open_in_protect_the_watch_reads_itself(cameras):
    cam = running(cameras)  # driver.tap_at is None: Protect has opened nothing
    assert cam.reader.polled and set(cam.reader.polled) == {URL}
    cam.run(31, video=False)
    wait_until(lambda: not cam.connected)


def test_the_connections_own_reader_is_enough(cameras):
    cam = running(cameras)
    polls = len(cam.reader.polled)
    for _ in range(120):
        cam.clock.t += 0.5
        cam.driver.tap_at = cam.clock.t
        cam.step()
    assert len(cam.reader.polled) == polls and cam.connected  # no second reader on the camera
    cam.driver.tap_at = None  # that reader ends: the watch reads again
    cam.run(10, video=False)
    assert len(cam.reader.polled) > polls and cam.connected


# --- start ----------------------------------------------------------------------------
def test_bridge_start_with_a_source_connects(cameras):
    cam = cameras().start()
    time.sleep(0.03)
    assert cam.events == [] and cam.watch.waiting
    cam.run(0.5, video=True)
    wait_until(lambda: cam.connected)


def test_bridge_start_without_a_source_connects_only_when_it_is_there(cameras):
    cam = cameras().start()
    cam.run(20, video=False)
    assert cam.events == [] and cam.watch.status()["online"] is True  # not declared gone yet
    cam.run(120, video=False)
    assert cam.events == [] and cam.watch.status()["online"] is False
    cam.run(0.5, video=True)
    wait_until(lambda: cam.connected)


@pytest.mark.parametrize("video", [True, False])
def test_a_camera_that_is_not_adopted_does_not_depend_on_the_source(cameras, video):
    cam = cameras(adopted=False).start()
    cam.run(60, video=video)
    assert cam.events == []  # no token yet, as before
    assert cam.watch.may_connect() and not cam.watch.must_disconnect()
    cam.settings["management"]["token"] = "new"  # Protect adopts it
    cam.manager.token_event.set()
    wait_until(lambda: cam.connected)
    cam.run(sw.ADOPTION_GRACE_S - 5, video=False)
    assert cam.events == ["connect"]  # adoption finishes whatever the source does
    cam.run(40, video=False)
    wait_until(lambda: not cam.connected)  # after that it is an adopted camera like any other


def test_stop_and_start_by_the_owner_while_the_source_is_gone(cameras):
    cam = running(cameras)
    cam.run(40, video=False)
    wait_until(lambda: not cam.connected)
    cam.stop()  # Stop: the held-back connection loop ends at once
    assert cam.events == ["connect", "close"]
    again = cameras().start()  # Start: a new runtime, as CameraManager.start makes one
    again.run(60, video=False)
    assert again.events == []
    again.run(0.5, video=True)
    wait_until(lambda: again.connected)


def test_two_cameras_one_gone_the_other_notices_nothing(cameras):
    clock = Clock()
    one, two = running(cameras, clock=clock, name="one"), running(cameras, clock=clock, name="two")
    for _ in range(120):
        clock.t += 0.5
        two.reader.last_video_at = clock.t
        one.step()
        two.step()
    wait_until(lambda: not one.connected)
    assert two.events == ["connect"] and two.watch.status()["online"] is True
    assert two.driver.dropped == 0


# --- when the check can't tell ---------------------------------------------------
def boom(*_, **__):
    raise RuntimeError("boom")


@pytest.mark.parametrize("broken", ["driver", "reader raises", "reader cannot start", "no url"])
def test_a_check_that_fails_keeps_the_camera_connected(cameras, broken):
    cam = running(cameras)
    if broken == "driver":
        cam.driver.last_video_at = boom
    elif broken == "reader raises":
        cam.reader.poll = boom
    elif broken == "reader cannot start":
        cam.reader.error = "could not start ffmpeg: OSError"
    else:
        cam.driver.url = None
    cam.run(120, video=False)
    assert cam.events == ["connect"] and cam.watch.status()["online"] is True


def test_a_check_that_starts_failing_while_gone_reconnects(cameras):
    cam = running(cameras)
    cam.run(40, video=False)
    wait_until(lambda: not cam.connected)
    cam.driver.get_stream_url = boom
    cam.run(1, video=False)
    wait_until(lambda: cam.connected)


def test_a_check_that_raises_at_start_does_not_hold_the_camera(cameras):
    cam = cameras()
    cam.driver.get_stream_url = boom
    cam.start()
    wait_until(lambda: cam.connected)


def test_a_check_that_stopped_running_holds_nothing_back():
    clock = Clock()
    watch = sw.SourceWatch(settings(), FakeDriver(), logging.getLogger("t"), reader=FakeReader(), clock=clock)
    assert not watch.may_connect()
    clock.t += sw.STEP_STALE_S + 1  # the watch never ran
    assert watch.may_connect() and not watch.must_disconnect()


def test_a_pause_of_the_check_starts_the_30_s_again(cameras):
    cam = running(cameras)
    cam.run(25, video=False)
    cam.clock.t += 60  # the process stood still; nobody was reading
    cam.step()
    cam.run(20, video=False)
    assert cam.events == ["connect"]


def test_without_a_watch_the_connection_does_not_depend_on_the_source():
    m = WssManager.__new__(WssManager)
    assert m._source_allows_connect() and not m._source_gone()


# --- the real service: thread, start, stop -----------------------------------------
def test_wss_service_runs_the_watch_with_the_connection(monkeypatch):
    class Reader(FakeReader):
        video = False

        async def poll(self, url):
            if Reader.video:
                self.last_video_at = time.monotonic()

    events, closes = [], []

    async def connect(self, host, port, token):
        await fake_connect(self, events, closes)(host, port, token)

    monkeypatch.setattr(sw, "SourceReader", lambda clock: Reader())
    monkeypatch.setattr(sw, "STEP_S", 0.005)
    monkeypatch.setattr(WssManager, "SOURCE_HOLD_POLL_S", 0.005)
    monkeypatch.setattr(WssManager, "_connect_and_serve", connect)
    cfg = settings()
    cfg["streamUrl"] = URL
    service = wss_service.WssService(cfg, threading.Event(), threading.Event(), logging.getLogger("t"))
    for _ in range(2):  # Start, Stop, Start with the source gone
        Reader.video = False
        service.start()
        watch = service._manager.source
        time.sleep(0.05)
        assert events.count("connect") == events.count("close") and service.source_waiting()
        Reader.video = True
        wait_until(lambda: events and events[-1] == "connect")
        assert service.source_status() == {"online": True, "since": None}
        service.stop()
        assert not service._manager.is_alive() and not watch._thread.is_alive()
    assert events == ["connect", "close"] * 2


def test_wss_service_starts_without_the_check_when_it_cannot_be_made(monkeypatch):
    monkeypatch.setattr(wss_service, "SourceWatch", boom)
    service = wss_service.WssService(settings(), threading.Event(), threading.Event(), logging.getLogger("t"))
    manager = SimpleNamespace(source=None, driver=SimpleNamespace())
    service._watch_source(manager)
    assert manager.source is None and service.source_status() == {"online": True, "since": None}


# --- the own reader ------------------------------------------------------------------
def script(code):
    return lambda url, attempt: [sys.executable, "-c", code]


PACKETS = "import time\nprint('#tb 0: 1/90000', flush=True)\nwhile True:\n    print('0, 0, 0, 1, 10, 0x0', flush=True); time.sleep(0.02)"
HEADER_ONLY = "import time\nprint('#tb 0: 1/90000', flush=True)\ntime.sleep(60)"


def drive(reader, seconds, url=URL):
    async def go():
        most = 0
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            await reader.poll(url)
            most = max(most, len([t for t in reader._attempts if not t.done()]))
            await asyncio.sleep(0.02)
        await reader.close()
        return most

    return asyncio.run(go())


def test_reader_counts_video_packets_with_one_process():
    reader = sw.SourceReader(command=script(PACKETS))
    assert drive(reader, 0.8) == 1
    assert reader.last_video_at is not None and reader.error is None


def test_reader_header_lines_are_not_video_and_a_silent_attempt_is_joined_by_another(monkeypatch):
    monkeypatch.setattr(sw, "RETRY_S", 0.2)
    monkeypatch.setattr(sw, "ATTEMPT_S", 0.5)
    reader = sw.SourceReader(command=script(HEADER_ONLY))
    assert drive(reader, 1.2) >= 2
    assert reader.last_video_at is None and reader.error is None
    assert reader._count >= 4


def test_reader_that_cannot_start_says_so():
    reader = sw.SourceReader(command=lambda url, n: ["/nonexistent/ffmpeg"])
    drive(reader, 0.2)
    assert reader.error.startswith("could not start ffmpeg")


def test_probe_command_alternates_the_two_ways_of_reading():
    assert sw.probe_cmd(URL, 0)[sw.probe_cmd(URL, 0).index("-i") + 1] == URL
    rtsp = sw.probe_cmd(URL, 1)
    assert rtsp[rtsp.index("-i") + 1] == "rtsp://127.0.0.1:8554/SIM_TestPattern?video"
    assert "-rtsp_transport" in rtsp and "-rtsp_transport" not in sw.probe_cmd(URL, 0)
    assert "-rtsp_transport" in sw.probe_cmd("rtsp://camera.example/s", 1)
    assert sw.probe_cmd("http://camera.example/s.flv", 1)[-2:] == ["framecrc", "-"]


# --- driver: video times and no old picture -----------------------------------------------
def flv_tag(kind, body):
    head = bytes([kind]) + len(body).to_bytes(3, "big") + bytes(7)
    return head + body + (len(head) + len(body)).to_bytes(4, "big")


def test_source_tap_notes_video_frames_only():
    tap = SourceTap(["x"], logging.getLogger("t"), "video1")
    tap._on_tag(flv_tag(9, b"\x17\x00\x00\x00\x00cfg"))  # codec header
    tap._on_tag(flv_tag(8, b"\xaf\x01audio"))
    assert tap.last_video_at is None and tap.last_data_at is not None
    tap._on_tag(flv_tag(9, b"\x17\x01\x00\x00\x00frame"))
    assert tap.last_video_at is not None


def test_driver_reports_the_high_readers_video_only_for_the_current_source():
    driver = StreamDriver(Settings(streamUrl=URL), logging.getLogger("t"))
    assert driver.last_video_at() is None
    driver._taps["video1"] = SimpleNamespace(source_url=URL, last_video_at=5.0)
    assert driver.last_video_at() == 5.0
    driver._taps["video1"].source_url = "http://other"
    assert driver.last_video_at() is None


def test_asking_for_the_source_every_half_second_logs_nothing(caplog):
    driver = StreamDriver(Settings(streams={"stream0": {"streamUrl": URL}}), logging.getLogger("t"))
    driver._taps["video1"] = SimpleNamespace(source_url=URL, last_video_at=5.0)
    with caplog.at_level(logging.DEBUG):
        assert driver.get_stream_url("video1", quiet=True) == URL and driver.last_video_at() == 5.0
    assert not caplog.records


def test_a_gone_source_gives_no_cached_snapshot():
    driver = StreamDriver(Settings(), logging.getLogger("t"))
    driver._snapshot_latest = b"old"
    assert asyncio.run(driver.get_snapshot_jpeg()) == b"old"
    driver.source_watch = SimpleNamespace(gone=True)
    with pytest.raises(RuntimeError, match="not answering"):
        asyncio.run(driver.get_snapshot_jpeg())
    assert driver._snapshot_latest is None


def test_a_disconnect_drops_the_cached_snapshot():
    driver = StreamDriver(Settings(), logging.getLogger("t"))
    driver._snapshot_latest = b"old"
    asyncio.run(driver.shutdown())
    assert driver._snapshot_latest is None


# --- what the web app answers -----------------------------------------------------------
NAME = "AA_Settings.json"


def web(tmp_path, source, waiting=False, connected=False):
    data = {"device": {"mac": "AA"}, "management": {"token": "t"}, "streams": {"stream0": {"go2rtcChannel": "A"}}}
    (tmp_path / NAME).write_text(json.dumps(data))
    manager = SimpleNamespace(is_connected=lambda: connected)
    wss = SimpleNamespace(_manager=manager, source_status=lambda: source, source_waiting=lambda: waiting)
    runtime = SimpleNamespace(settings=Settings(data), wss_service=wss, status=lambda: SimpleNamespace())
    cameras = CameraManager(tmp_path, lambda p: runtime, None, host_ip_resolver=None)
    cameras.runtimes[NAME] = runtime
    return cameras


def endpoint(router, path):
    return next(r.endpoint for r in router.routes if r.path == path)


def test_status_and_detail_report_the_source(tmp_path):
    gone = {"online": False, "since": 1700000000}
    cameras = web(tmp_path, gone)
    router = build_router(cameras, go2rtc=None, http_get=boom)
    assert cameras.status(NAME)["source"] == gone
    assert endpoint(router, "/api/cameras/{filename}/detail")(NAME)["source"] == gone
    with pytest.raises(Exception) as err:
        endpoint(router, "/api/cameras/{filename}/frame")(NAME)
    assert err.value.status_code == 503 and "not answering" in err.value.detail


@pytest.mark.parametrize("connected", [False, True])
def test_health_says_the_camera_is_not_answering_and_since_when(tmp_path, connected):
    cameras = web(tmp_path, {"online": False, "since": 1700000000}, connected=connected)
    health = endpoint(bh.build_health_router(cameras, http_get=boom, clock=lambda: 1700000300.0), "/api/bridge/health")()
    protect = health["cameras"][0]["protect"]
    assert protect["level"] == "bad" and protect["text"] == "Camera not answering since 2023-11-14 22:13 UTC"
    assert "the camera itself is not answering, no video for 5 min" in protect["reasons"][0]
    assert ("disconnected" in protect["reasons"][0]) is not connected


def test_health_while_waiting_for_the_first_video(tmp_path):
    cameras = web(tmp_path, {"online": True, "since": None}, waiting=True)
    health = endpoint(bh.build_health_router(cameras, http_get=boom), "/api/bridge/health")()
    protect = health["cameras"][0]["protect"]
    assert protect["level"] == "warn" and protect["text"] == "Waiting for the camera's video"
