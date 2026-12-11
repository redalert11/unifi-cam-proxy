"""Health tab (Web/bridge_health.py): raw state -> ok / warn / bad with reasons, the stream driver's
thread-safe snapshot, and the endpoint (no secrets, works when go2rtc/Frigate are down)."""
import asyncio
import json
import logging
import time
from types import SimpleNamespace

from Unifi.drivers.source_tap import SourceTap
from Unifi.drivers.stream_driver import StreamDriver
from Web import bridge_health as bh
from Web.camera_manager import CameraManager

CTX = {"running": True, "connected": True, "connectedFor": 3600.0, "pushMode": "protect_native"}


def _src(age=0.2, running=True, audio=True):
    return {"running": running, "warm": True, "lastDataAgo": age, "hasAudio": audio, "restarts": 0}


def _fwd(last=0.1, running=True, real=500):
    return {"running": running, "startedAgo": 100.0, "lastWriteAgo": last, "opusEncoder": True,
            "opusReal": real, "opusSilent": 3}


def _g(stalled=0.0, active=1, found=True):
    return {"name": "PTZ", "found": found, "producers": 1, "active": active, "bytesRecv": 10, "consumers": 2,
            "stalledFor": stalled}


def _ch(**kw):
    base = {"forwarder": _fwd(), "source": _src(), "opens": [], "lastEnd": None, "go2rtc": _g()}
    base.update(kw)
    return base


# --- channels ----------------------------------------------------------------
def test_healthy_channel_is_ok_with_real_audio():
    row = bh.evaluate_channel("High", "video1", _ch(), CTX)
    assert row["level"] == "ok" and row["reasons"] == [] and row["audio"] == "real"


def test_source_silent_for_40s_is_a_problem_in_words():
    row = bh.evaluate_channel("High", "video1", _ch(source=_src(age=40)), CTX)
    assert row["level"] == "bad"
    assert "High: no data from source for 40 s" in row["reasons"]


def test_source_slow_is_a_warning():
    assert bh.evaluate_channel("High", "video1", _ch(source=_src(age=7)), CTX)["level"] == "warn"


def test_forwarder_stalled_and_reader_dead():
    row = bh.evaluate_channel("Low", "video3", _ch(forwarder=_fwd(last=20), source=_src(running=False)), CTX)
    assert row["level"] == "bad"
    assert "Low: nothing sent to Protect for 20 s" in row["reasons"]
    assert "Low: source reader not running" in row["reasons"]


def test_recorded_channel_not_sending_is_bad_medium_idle_is_fine():
    end = {"ago": 12.0, "reason": "send error: reset"}
    high = bh.evaluate_channel("High", "video1", _ch(forwarder=None, lastEnd=end), CTX)
    assert high["level"] == "bad" and "stopped 12 s ago: send error: reset" in high["reasons"][0]
    medium = bh.evaluate_channel("Medium", "video2", _ch(forwarder=None), CTX)
    assert medium["level"] == "ok" and "live view" in medium["text"]


def test_recorded_channel_waits_just_after_connect():
    row = bh.evaluate_channel("High", "video1", _ch(forwarder=None), {**CTX, "connectedFor": 10.0})
    assert row["level"] == "warn"


def test_audio_states():
    no_src_audio = bh.evaluate_channel("High", "video1", _ch(source=_src(audio=False)), CTX)
    assert no_src_audio["audio"] == "silent" and no_src_audio["level"] == "ok"
    stalled = bh.evaluate_channel("High", "video1", _ch(opusStalledFor=30.0), CTX)
    assert stalled["audio"] == "silent" and stalled["level"] == "warn"
    assert "High: no real audio for 30 s, sending silent Opus" in stalled["reasons"]
    no_enc = bh.evaluate_channel("High", "video1", _ch(forwarder={**_fwd(), "opusEncoder": False}), CTX)
    assert no_enc["audio"] == "silent" and no_enc["level"] == "warn"


def test_go2rtc_source_states():
    assert bh.evaluate_channel("High", "video1", _ch(go2rtc=_g(stalled=25)), CTX)["level"] == "bad"
    assert bh.evaluate_channel("High", "video1", _ch(go2rtc=_g(stalled=12)), CTX)["level"] == "warn"
    no_prod = bh.evaluate_channel("High", "video1", _ch(go2rtc=_g(active=0)), CTX)
    assert no_prod["level"] == "bad" and "no active producer" in no_prod["reasons"][0]
    assert bh.evaluate_channel("High", "video1", _ch(go2rtc=None), CTX)["level"] == "ok"  # go2rtc not asked


def test_protect_reopens_outside_connect_are_flagged():
    # connected 1 h; opens 30 s after connect (setup, ignored) and 3 recent ones
    opens = [(3570.0, True), (500.0, True), (300.0, True), (100.0, True), (50.0, False)]
    row = bh.evaluate_channel("Low", "video3", _ch(opens=opens), CTX)
    assert row["reopens10m"] == 3 and row["level"] == "warn"
    assert "Low: Protect re-opened it 3× in 10 min" in row["reasons"]
    many = [(float(i * 60), True) for i in range(1, 7)]
    assert bh.evaluate_channel("High", "video1", _ch(opens=many), CTX)["level"] == "bad"
    # Medium is opened on demand for live view: re-opens are not a problem
    assert bh.evaluate_channel("Medium", "video2", _ch(opens=many), CTX)["level"] == "ok"


def test_stopped_camera_channel_is_off():
    assert bh.evaluate_channel("High", "video1", _ch(), {**CTX, "running": False})["level"] == "off"


# --- protect / recording / frigate --------------------------------------------
def test_protect_states():
    base = {"running": True, "adopted": True, "connected": True, "connectedFor": 7200.0,
            "lastMessageAgo": 3.0, "connects": 1}
    ok = bh.evaluate_protect(base)
    assert ok["level"] == "ok" and "last message 3 s ago" in ok["text"]
    assert bh.evaluate_protect({**base, "connected": False})["level"] == "bad"
    assert bh.evaluate_protect({**base, "adopted": False})["level"] == "warn"
    assert bh.evaluate_protect({**base, "running": False})["level"] == "off"
    recon = bh.evaluate_protect({**base, "connectedFor": 120.0, "connects": 4})
    assert recon["level"] == "warn" and "reconnected 2 min ago" in recon["reasons"][0]


def test_recording_is_marked_not_visible():
    chans = {"video1": {"level": "ok", "reopens10m": 0}, "video3": {"level": "ok", "reopens10m": 0}}
    row = bh.evaluate_recording(chans, CTX)
    assert row["visible"] is False and row["level"] == "unknown" and "Not visible from the Bridge" in row["text"]
    chans["video3"]["reopens10m"] = 4
    warn = bh.evaluate_recording(chans, CTX)
    assert warn["level"] == "warn" and "Low 4×" in warn["text"]
    broken = bh.evaluate_recording({"video1": {"level": "bad", "reopens10m": 0}}, CTX)
    assert broken["level"] == "warn" and "High not reaching Protect" in broken["text"]


FRIGATE_CAM = {"frigateCamera": "ucp_x", "detectStream": "PTZ_sub", "detection": {"sent": 7},
               "audio": {"sent": 2}}
FRIGATE_STATS = {"camera_fps": 5.1, "detection_fps": 5.1, "expected_fps": 5, "audio_rms": 7.9,
                 "audio_dBFS": -72.2, "connection_quality": "excellent", "stalls_last_hour": 1,
                 "reconnects_last_hour": 0}


def test_frigate_states():
    ok = bh.evaluate_frigate(True, FRIGATE_CAM, FRIGATE_STATS, True, True)
    assert ok["level"] == "ok" and ok["detectionsSent"] == 7 and ok["audioDbfs"] == -72.2
    assert bh.evaluate_frigate(False, None, None, True, True)["level"] == "off"
    assert bh.evaluate_frigate(True, FRIGATE_CAM, FRIGATE_STATS, False, True)["level"] == "bad"
    zero = bh.evaluate_frigate(True, FRIGATE_CAM, {**FRIGATE_STATS, "camera_fps": 0.0}, True, True)
    assert zero["level"] == "bad" and "Frigate: gets no frames (0 fps)" in zero["reasons"]
    slow = bh.evaluate_frigate(True, FRIGATE_CAM, {**FRIGATE_STATS, "camera_fps": 1.0}, True, True)
    assert slow["level"] == "warn"
    ws = bh.evaluate_frigate(True, FRIGATE_CAM, FRIGATE_STATS, True, False)
    assert ws["level"] == "warn" and "websocket down" in ws["reasons"][0]


def test_container_rows_and_gpu():
    stats = {"service": {"uptime": 2465, "version": "0.18.3-a19e23a"}, "detectors": {"ov": {"inference_speed": 17.8}},
             "detection_fps": 5.1,
             "gpu_usages": {"Intel iGPU": {"gpu": "9.0%", "compute": "8.07%", "dec": "0.93%"}}}
    rows = bh.evaluate_container(3700, {"a": {}, "b": {}}, stats)
    by = {r["key"]: r for r in rows}
    assert by["bridge"]["text"] == "Up 1 h 1 min"
    assert by["go2rtc"]["level"] == "ok" and "2 streams" in by["go2rtc"]["text"]
    assert "0.18.3" in by["frigate"]["text"] and "ov 17.8 ms" in by["frigate"]["text"]
    assert by["gpu"]["label"] == "Intel iGPU" and "9.0% busy" in by["gpu"]["text"]
    down = {r["key"]: r for r in bh.evaluate_container(5, None, None)}
    assert down["go2rtc"]["level"] == "bad" and down["frigate"]["level"] == "bad" and down["gpu"]["level"] == "unknown"


def test_change_tracker():
    t = bh.ChangeTracker()
    assert t.observe("k", 100, 0.0) == (None, None)
    stalled, rate = t.observe("k", 200, 5.0)
    assert stalled == 0.0 and rate == 20.0
    stalled, rate = t.observe("k", 200, 15.0)
    assert stalled == 10.0 and rate == 0.0


def test_go2rtc_info_never_copies_urls():
    streams = {"PTZ": {"producers": [{"url": "tapo://admin:SECRET@cam", "bytes_recv": 1234,
                                      "receivers": [{"bytes": 1}]}],
                       "consumers": [{"id": 1}, {"id": 2}]},
               "idle": {"producers": [{"url": "rtsp://u:SECRET@x"}], "consumers": None}}
    info = bh.go2rtc_stream_info(streams, "PTZ")
    assert info == {"name": "PTZ", "found": True, "producers": 1, "active": 1, "bytesRecv": 1234, "consumers": 2}
    assert bh.go2rtc_stream_info(streams, "idle")["active"] == 0
    assert bh.go2rtc_stream_info(streams, "nope")["found"] is False
    assert bh.go2rtc_stream_info(None, "PTZ") is None
    assert "SECRET" not in json.dumps(info)
    assert bh.source_name({"streamUrl": "http://127.0.0.1:1984/api/stream.flv?src=PTZ_sub"}) == "PTZ_sub"
    assert bh.source_name({"streamUrl": "rtsp://u:pw@cam/1"}) is None


def test_worst():
    assert bh.worst(["ok", "unknown", "off"]) == "ok"
    assert bh.worst(["ok", "warn", "bad"]) == "bad"
    assert bh.worst([]) == "ok"


# --- driver snapshot ------------------------------------------------------------
def test_driver_snapshot_without_init_and_with_state():
    d = StreamDriver.__new__(StreamDriver)  # like other tests: attributes may be missing
    assert d.health_snapshot() == {}
    d._push_sessions = {"video1": {"task": SimpleNamespace(done=lambda: False), "started": time.monotonic() - 30,
                                   "last_write": time.monotonic() - 1,
                                   "rewriter": SimpleNamespace(opus_real_out=10, opus_silent_out=2),
                                   "opus_proc": object()}}
    d._note_open("video1", by_protect=True)
    d._note_open("video1", by_protect=False)
    d._note_end("video3", "source reader ended")
    snap = d.health_snapshot()
    f = snap["video1"]["forwarder"]
    assert f["running"] and 0.5 < f["lastWriteAgo"] < 5 and f["opusReal"] == 10 and f["opusEncoder"]
    assert [by for _, by in snap["video1"]["opens"]] == [True, False]
    assert snap["video3"]["lastEnd"]["reason"] == "source reader ended"


def test_source_tap_health_from_another_thread():
    tap = SourceTap([], logging.getLogger("test"), "video1", has_audio=True)
    h = tap.health()
    assert h == {"running": False, "warm": False, "lastDataAgo": None, "hasAudio": True, "restarts": 0,
                 "clockRestarts": 0}
    tap._on_tag(b"\x09" + b"\x00" * 3 + b"\x00" * 7 + b"\x17\x01" + b"\x00" * 7)  # keyframe tag
    h = tap.health()
    assert h["warm"] is True and h["lastDataAgo"] is not None and h["lastDataAgo"] < 1


# --- endpoint -------------------------------------------------------------------
SETTINGS = {
    "name": "Driveway",
    "device": {"mac": "00:00:5E:00:53:02", "marketName": "G4 PTZ"},
    "management": {"token": "SECRET-TOKEN", "connectionHost": "192.0.2.1:7442"},
    "streams": {"stream0": {"go2rtcChannel": "PTZ", "streamUrl": "rtsp://admin:pw@cam/stream1"},
                "stream1": {"go2rtcChannel": "PTZ_sub"}, "stream2": {"go2rtcChannel": "PTZ_sub"}},
    "frigate": {"enabled": True},
}


def _endpoint(router):
    for r in router.routes:
        if r.path == "/api/bridge/health":
            return r.endpoint
    raise AssertionError("route missing")


def test_endpoint_stopped_camera_and_services_down(tmp_path):
    (tmp_path / "00005E005302_Settings.json").write_text(json.dumps(SETTINGS))
    m = CameraManager(tmp_path, lambda p: None, None, host_ip_resolver=None)

    def http_get(url, **kw):
        raise ConnectionError("down")

    out = _endpoint(bh.build_health_router(m, http_get=http_get, started_at=time.time() - 10))()
    cam = out["cameras"][0]
    assert cam["name"] == "Driveway" and cam["level"] == "off" and not cam["running"]
    assert [c["label"] for c in cam["channels"]] == ["High", "Medium", "Low"]
    assert out["counts"]["off"] == 1
    assert {r["key"]: r["level"] for r in out["container"]}["go2rtc"] == "bad"
    text = json.dumps(out)
    for secret in ("SECRET-TOKEN", "admin:pw"):
        assert secret not in text


def test_endpoint_running_camera(tmp_path):
    (tmp_path / "00005E005302_Settings.json").write_text(json.dumps(SETTINGS))

    class Settings(dict):
        def get(self, key, default=None):
            node = self
            for part in key.split("."):
                if not isinstance(node, dict) or part not in node:
                    return default
                node = node[part]
            return node

    driver = StreamDriver.__new__(StreamDriver)
    driver._push_sessions = {"video1": {"task": SimpleNamespace(done=lambda: False), "started": time.monotonic() - 60,
                                        "last_write": time.monotonic()}}
    driver._taps = {}
    manager = SimpleNamespace(is_connected=lambda: True, connected_at=time.time() - 3600, connects=1,
                              protocol=SimpleNamespace(last_rx=time.time() - 2))
    runtime = SimpleNamespace(settings=Settings(SETTINGS), driver=driver, wss_service=SimpleNamespace(_manager=manager),
                              status=lambda: SimpleNamespace())
    m = CameraManager(tmp_path, lambda p: runtime, None, host_ip_resolver=None)
    m.runtimes["00005E005302_Settings.json"] = runtime

    samples = iter([1000, 1000])
    sub = iter([5, 9])

    def http_get(url, **kw):
        if url.endswith("/api/streams"):
            body = {"PTZ": {"producers": [{"url": "tapo://admin:SECRET@x", "bytes_recv": next(samples)}],
                            "consumers": [{}]},
                    "PTZ_sub": {"producers": [{"url": "tapo://admin:SECRET@x", "bytes_recv": next(sub)}], "consumers": [{}]}}
        else:
            body = {"cameras": {"ucp_x": FRIGATE_STATS}, "service": {"uptime": 10}, "detectors": {}}
        return SimpleNamespace(json=lambda: body, raise_for_status=lambda: None)

    frigate = SimpleNamespace(status=lambda: {"websocket": True, "model": "yolov9", "eventsIn": 1,
                                              "cameras": {"00005E005302_Settings.json": FRIGATE_CAM}})
    clock = iter([1000.0, 1030.0])
    mono = iter([50.0, 80.0])
    ep = _endpoint(bh.build_health_router(m, frigate=frigate, http_get=http_get, started_at=0.0,
                                          clock=lambda: next(clock), monotonic=lambda: next(mono)))
    first = ep()
    cam = first["cameras"][0]
    assert cam["protect"]["level"] == "ok" and cam["protect"]["lastMessageAgo"] is not None
    assert cam["frigate"]["level"] == "ok" and cam["frigate"]["cameraFps"] == 5.1
    assert cam["recording"]["visible"] is False
    high = cam["channels"][0]
    assert high["label"] == "High" and high["sourceName"] == "PTZ"
    second = ep()  # go2rtc PTZ bytes_recv did not move for 30 s
    high = second["cameras"][0]["channels"][0]
    assert high["level"] == "bad" and any("no data from the camera for 30 s" in r for r in high["reasons"])
    assert "SECRET" not in json.dumps(second)
    # Medium and Low share PTZ_sub: sampled once per request, so both see it advancing
    medium, low = second["cameras"][0]["channels"][1:]
    assert medium["go2rtc"]["stalledFor"] == 0.0 and low["go2rtc"]["stalledFor"] == 0.0
    assert low["go2rtc"]["kbps"] == medium["go2rtc"]["kbps"] is not None
