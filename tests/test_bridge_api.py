"""Bridge GUI API (Web/bridge_api.py): detail is browser-safe, streams are added without clobbering,
remove keeps the settings file, snapshots are proxied."""
import json
from types import SimpleNamespace

import pytest
import yaml
from fastapi import HTTPException

from Web.bridge_api import build_router, camera_detail
from Web.camera_manager import CameraManager
from Web.version import BRIDGE_VERSION, TESTED_PROTECT

SETTINGS = {
    "name": "Driveway",
    "device": {"mac": "00:00:5E:00:53:02", "host": "192.0.2.3", "marketName": "G4 PTZ",
               "firmwareVersion": "v5", "features": {"mic": True, "speaker": False}},
    "management": {"token": "SECRET-TOKEN", "connectionHost": "192.0.2.1:7442"},
    "streams": {"stream0": {"go2rtcChannel": "PTZ", "width": 2304, "height": 1296, "fps": 15.0, "codec": "h264",
                            "streamUrl": "rtsp://admin:pw@cam/stream1"}},
    "videoSettings": {"video": {"video1": {"width": 2304, "height": 1296, "fps": 15, "bitRateVbrMax": 4000000}}},
    "ptz": {"backend": "onvif", "host": "192.0.2.50", "profile": "profile_1", "username": "u", "password": "PW"},
}


class FakeGo2rtc:
    def __init__(self, content="streams:\n  existing: rtsp://x\n"):
        self.content, self.reloaded = content, 0

    def read_config(self):
        return self.content

    def write_config(self, content):
        self.content = content

    def reload(self):
        self.reloaded += 1

    def status(self):
        return SimpleNamespace(running=True, streams_total=3, streams_online=2)


def _endpoint(router, path, method):
    for r in router.routes:
        if r.path == path and method in r.methods:
            return r.endpoint
    raise AssertionError(f"{method} {path} not found")


@pytest.fixture
def env(tmp_path):
    (tmp_path / "00005E005302_Settings.json").write_text(json.dumps(SETTINGS))
    m = CameraManager(tmp_path, lambda p: None, None, host_ip_resolver=None)
    g = FakeGo2rtc()
    calls = []

    def http_get(url, **kw):
        calls.append((url, kw))
        if url.endswith("/api/frame.jpeg"):
            return SimpleNamespace(content=b"JPEG", raise_for_status=lambda: None)
        if url.endswith("/api/version"):
            return SimpleNamespace(text="0.18.3\n")
        return SimpleNamespace(json=lambda: {"detectors": {"cpu": {}}})

    return SimpleNamespace(dir=tmp_path, manager=m, go2rtc=g, calls=calls,
                           router=build_router(m, g, http_get=http_get))


def test_detail_has_no_secrets(env):
    d = _endpoint(env.router, "/api/cameras/{filename}/detail", "GET")("00005E005302_Settings.json")
    text = json.dumps(d)
    for secret in ("SECRET-TOKEN", "PW", "admin:pw", '"u"'):
        assert secret not in text
    assert d["name"] == "Driveway" and d["model"] == "G4 PTZ" and d["adopted"] is True
    assert d["channels"][0] == {"channel": 0, "label": "High", "source": "PTZ", "width": 2304, "height": 1296,
                                "fps": 15, "bitrate": 4000000, "codec": "h264"}
    assert d["ptz"] == {"enabled": True, "backend": "onvif", "host": "192.0.2.50", "profile": "profile_1"}
    assert d["audio"] == {"mic": True, "speaker": False, "talkback": "unknown"}


def test_camera_detail_without_ptz_or_video_settings():
    d = camera_detail({"device": {"mac": "M"}, "streams": {"stream0": {"go2rtcChannel": "A", "width": 640}}}, {})
    assert d["ptz"]["enabled"] is False and d["channels"][0]["width"] == 640


def test_camera_detail_says_whether_talk_back_works():
    """The talk-back state is the Bridge's own decision (docs/talkback.md), not the speaker flag stored at
    onboarding, which stays False after the go2rtc probe found a talk-back track."""
    def audio(talkback=None, speaker=False):
        data = {"device": {"mac": "M", "features": {"mic": True, "speaker": speaker}}}
        if talkback is not None:
            data["talkback"] = talkback
        return camera_detail(data, {})["audio"]

    assert audio({"sendCodec": "PCMA/8000"}) == {"mic": True, "speaker": True, "talkback": "available"}
    assert audio({"sendCodec": ""}, speaker=True) == {"mic": True, "speaker": False, "talkback": "none"}
    assert audio({"sendCodec": "PCMA/8000", "enabled": False}, speaker=True)["talkback"] == "off"
    assert audio({"sendCodec": "G722/8000"})["talkback"] == "none"          # a track the Bridge can't feed
    assert audio()["talkback"] == "unknown"                                 # not checked yet
    assert audio(speaker=True) == {"mic": True, "speaker": True, "talkback": "available"}  # kept until checked


def test_frame_is_fetched_from_the_channel_stream(env):
    resp = _endpoint(env.router, "/api/cameras/{filename}/frame", "GET")("00005E005302_Settings.json", channel=0)
    assert resp.body == b"JPEG" and resp.media_type == "image/jpeg"
    assert env.calls[-1][1]["params"] == {"src": "PTZ"}
    with pytest.raises(HTTPException):
        _endpoint(env.router, "/api/cameras/{filename}/frame", "GET")("00005E005302_Settings.json", channel=2)


def test_add_streams_keeps_existing_and_refuses_clashes(env):
    add = _endpoint(env.router, "/api/bridge/streams", "POST")
    assert add(streams={"Driveway": "onvif://cam?subtype=0", "Driveway_sub": "onvif://cam?subtype=1"}) == {"added": ["Driveway", "Driveway_sub"]}
    data = yaml.safe_load(env.go2rtc.content)
    assert set(data["streams"]) == {"existing", "Driveway", "Driveway_sub"} and env.go2rtc.reloaded == 1
    with pytest.raises(HTTPException) as exc:
        add(streams={"existing": "rtsp://other"})
    assert exc.value.status_code == 409
    assert yaml.safe_load(env.go2rtc.content)["streams"]["existing"] == "rtsp://x"


def test_add_streams_on_a_fresh_flow_style_config(env):
    env.go2rtc.content = "streams: {}\n"
    _endpoint(env.router, "/api/bridge/streams", "POST")(streams={"A": "rtsp://a"})
    assert yaml.safe_load(env.go2rtc.content) == {"streams": {"A": "rtsp://a"}}


def test_remove_moves_the_settings_file_aside(env):
    out = _endpoint(env.router, "/api/cameras/{filename}", "DELETE")("00005E005302_Settings.json")
    assert out["removed"] is True
    assert not (env.dir / "00005E005302_Settings.json").exists()
    kept = list((env.dir / "removed").iterdir())
    assert len(kept) == 1 and json.loads(kept[0].read_text())["name"] == "Driveway"


def test_system_status(env):
    sys_ = _endpoint(env.router, "/api/bridge/system", "GET")()
    assert sys_["go2rtc"] == {"running": True, "streams": 3, "online": 2}
    assert sys_["frigate"] == {"running": True, "version": "0.18.3", "detectors": ["cpu"]}
    assert sys_["version"] == BRIDGE_VERSION and sys_["testedProtect"] == TESTED_PROTECT  # header and Status footer


def test_system_status_takes_the_console_address_from_an_adopted_camera(env, monkeypatch):
    seen = []
    monkeypatch.setattr("Web.bridge_api.local_ip_towards", lambda host: seen.append(host) or "192.0.2.3")
    sys_ = _endpoint(env.router, "/api/bridge/system", "GET")()
    assert (sys_["protect"], sys_["ip"], seen) == ("192.0.2.1", "192.0.2.3", ["192.0.2.1"])


def test_system_status_without_an_adopted_camera_has_no_console_address(env, monkeypatch):
    monkeypatch.setattr("Web.bridge_api.local_ip_towards", lambda host: "192.0.2.3")
    path = next(env.dir.glob("*_Settings.json"))
    path.write_text(json.dumps({**SETTINGS, "management": {}}))
    (env.dir / "broken_Settings.json").write_text("{")
    sys_ = _endpoint(env.router, "/api/bridge/system", "GET")()
    assert sys_["protect"] is None and sys_["ip"] == "192.0.2.3"


def test_display_model_prefers_readable_names():
    from Web.camera_manager import display_model
    assert display_model({"marketName": "UVC_G4_DOME", "name": "G4 Dome"}) == "G4 Dome"
    assert display_model({"marketName": "G4 PTZ", "name": "G4 PTZ"}) == "G4 PTZ"
    assert display_model({"model": "UVC_X"}) == "X"
    assert display_model({"marketName": "UVC G4 DOME"}) == "G4 Dome"
    assert display_model({"marketName": "UVC_AI_PTZ"}) == "AI PTZ"
    assert display_model({}) is None


def test_source_kind_says_only_the_scheme():
    from Web.bridge_api import source_kind
    sources = {"Cam": ["rtsp://admin:pw@192.0.2.41:554/stream1"], "Tapo": ["tapo://pw@192.0.2.23"],
               "Wrapped": ["ffmpeg:rtsps://u:p@192.0.2.5/x#video=h264"], "Chained": ["ffmpeg:Cam#video=h264"],
               "Derived": ["exec:ffmpeg -i rtsp://127.0.0.1:8554/Cam -f rtsp {output}"], "Odd": ["Cam"]}
    kind = lambda name, **more: source_kind({"streams": {"stream0": {"go2rtcChannel": name}}, **more}, sources)  # noqa: E731
    assert kind("Cam") == "rtsp" and kind("Tapo") == "tapo" and kind("Wrapped") == "rtsps"
    assert kind("Chained") == "rtsp" and kind("Derived") == "exec"
    assert kind("SIM_TestPattern") == "testpattern"
    assert kind("Cam", sim={"player": {"enabled": True}}) == "player"
    assert kind("Missing") is None and kind("Odd") is None and source_kind({}, sources) is None


def test_cameras_summary_for_the_list(env):
    env.go2rtc.content = "streams:\n  PTZ:\n    - tapo://secret@192.0.2.23\n    - rtsp://x\n"
    (env.dir / "BROKEN_Settings.json").write_text("{")
    res = _endpoint(env.router, "/api/bridge/cameras", "GET")()
    assert [c["settings"] for c in res["cameras"]] == ["00005E005302_Settings.json"]
    cam = res["cameras"][0]
    assert cam["sourceKind"] == "tapo" and cam["name"] == "Driveway"
    assert cam["channels"][0]["height"] == 1296 and cam["audio"] == {"mic": True, "speaker": False, "talkback": "unknown"}
    text = json.dumps(res)
    assert "secret" not in text and "PW" not in text and "SECRET-TOKEN" not in text and "admin:pw" not in text
    env.go2rtc.content = ": not yaml ["
    assert _endpoint(env.router, "/api/bridge/cameras", "GET")()["cameras"][0]["sourceKind"] is None
