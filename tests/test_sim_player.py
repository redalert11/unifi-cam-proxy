"""Video player (Unifi/sim/player.py, Unifi/sim/player_feed.py, Web/sim_player_api.py): clip store,
settings switch, go2rtc streams, control/status, the feed's bitstream handling and the API."""
import asyncio
import json
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi import HTTPException

from Unifi.sim import player as pl
from Unifi.sim import player_feed as feed
from Web.camera_manager import CameraManager
from Web.sim_player_api import _apply_dotted, _channels_arg, build_router

MAC = "00005E0053FF"
SETTINGS = {
    "name": "Test Camera",
    "device": {"mac": "00:00:5E:00:53:FF", "features": {"mic": True}},
    "streams": {
        "stream0": {"go2rtcChannel": "SIM_TestPattern", "width": 1920, "height": 1080, "fps": 15.0, "avgFps": 15.0,
                    "bitrate": 2000000, "streamUrl": "http://127.0.0.1:1984/api/stream.flv?src=SIM_TestPattern"},
        "stream1": {"go2rtcChannel": "SIM_TestPattern_720", "width": 1280, "height": 720, "fps": 15.0,
                    "streamUrl": "http://127.0.0.1:1984/api/stream.flv?src=SIM_TestPattern_720"},
        "stream2": {"go2rtcChannel": "SIM_TestPattern_360", "width": 641, "height": 361, "avgFps": 12.5,
                    "bitrate": 300000, "streamUrl": "http://127.0.0.1:1984/api/stream.flv?src=SIM_TestPattern_360"},
    },
    "frigate": {"enabled": True, "detectStream": "SIM_TestPattern_720"},
}


def _settings(**over):
    data = json.loads(json.dumps(SETTINGS))
    data.update(over)
    return data


# --------------------------------------------------------------------------- names
@pytest.mark.parametrize("name,expected", [
    ("walk.mp4", "walk.mp4"),
    ("My Clip (1).MOV", "My_Clip_1.mov"),
    ("car-park_2.mkv", "car-park_2.mkv"),
])
def test_safe_clip_name(name, expected):
    assert pl.safe_clip_name(name) == expected


@pytest.mark.parametrize("name", ["../etc/passwd.mp4", "a/b.mp4", "..\\x.mp4", ".mp4", "noext", "x.exe", "", "..",
                                  "clip.mp4\x00.txt", "___.mp4"])
def test_safe_clip_name_rejects(name):
    with pytest.raises(pl.ClipError):
        pl.safe_clip_name(name)


# --------------------------------------------------------------------------- clip store
@pytest.fixture
def store(tmp_path):
    return pl.ClipStore(tmp_path, max_bytes=1000, prober=lambda p: {"duration": 4.0, "hasAudio": False, "hasVideo": True})


def test_store_save_list_delete(store, tmp_path):
    info = store.save("walk.mp4", [b"a" * 10, b"b" * 10])
    assert info == {"name": "walk.mp4", "size": 20, "modified": info["modified"], "duration": 4.0,
                    "hasAudio": False, "hasVideo": True}
    assert [c["name"] for c in store.list()] == ["walk.mp4"]
    assert store.path("walk.mp4") == (tmp_path / "clips" / "walk.mp4").resolve()
    with pytest.raises(FileExistsError):
        store.save("walk.mp4", [b"x"])
    store.save("walk.mp4", [b"y"], overwrite=True)
    assert store.info("walk.mp4")["size"] == 1
    assert store.delete("walk.mp4")["deleted"] == "walk.mp4"
    assert store.list() == []


def test_store_limits_and_cleans_up(store):
    with pytest.raises(pl.ClipTooLarge):
        store.save("big.mp4", [b"x" * 600, b"x" * 600])
    with pytest.raises(pl.ClipError):
        store.save("empty.mp4", [])
    assert list(store.dir.iterdir()) == []  # no .part files left


def test_store_path_never_leaves_the_folder(store, tmp_path):
    (tmp_path / "secret.mp4").write_bytes(b"x")
    for bad in ("../secret.mp4", "/etc/passwd", "clips/../secret.mp4"):
        with pytest.raises((pl.ClipError, pl.ClipNotFound)):
            store.path(bad)
    with pytest.raises(pl.ClipNotFound):
        store.path("missing.mp4")
    store.dir.mkdir(exist_ok=True)
    (store.dir / "Has Space.mp4").write_bytes(b"x")  # put there by hand: not a store name
    with pytest.raises(pl.ClipNotFound):
        store.path("Has Space.mp4")


def test_delete_drops_only_that_clips_cache(store):
    store.save("a.mp4", [b"x"])
    store.save("a_b.mp4", [b"x"])
    store.cache_dir.mkdir(parents=True)
    for name in ("a.mp4", "a_b.mp4"):
        for kind in ("clip", "hold"):
            key = feed.cache_key(kind, name, "id", 640, 360, 15, 300000)
            (store.cache_dir / f"{key}.h264").write_bytes(b"x")
    idle = store.cache_dir / (feed.cache_key("idle", "testsrc2", "testsrc2", 640, 360, 15, 300000) + ".h264")
    idle.write_bytes(b"x")
    assert store.delete("a.mp4")["cacheFilesRemoved"] == 2  # its encodes and its hold pieces
    left = sorted(p.name for p in store.cache_dir.iterdir())
    assert len(left) == 3 and any(n.startswith(feed.cache_prefix("clip", "a_b.mp4")) for n in left)


def test_cache_key_changes_with_input_and_channel():
    k = feed.cache_key("clip", "a.mp4", "a.mp4|10|1", 640, 360, 15, 300000)
    assert k.startswith(feed.cache_prefix("clip", "a.mp4"))
    assert k != feed.cache_key("clip", "a.mp4", "a.mp4|11|1", 640, 360, 15, 300000)
    assert k != feed.cache_key("clip", "a.mp4", "a.mp4|10|1", 1280, 720, 15, 300000)
    assert feed.cache_prefix("clip", "a.mp4") != feed.cache_prefix("clip", "a_b.mp4")


# --------------------------------------------------------------------------- channels / settings
def test_channel_params_come_from_the_cameras_settings():
    assert pl.channel_params(_settings()) == [
        {"channel": 0, "width": 1920, "height": 1080, "fps": 15, "bitrate": 2000000},
        {"channel": 1, "width": 1280, "height": 720, "fps": 15, "bitrate": 2000000},  # no bitrate: default by height
        {"channel": 2, "width": 640, "height": 360, "fps": 12, "bitrate": 300000},  # even sizes, measured fps
    ]
    only_video = {"streams": {"stream0": {"go2rtcChannel": "X"}},
                  "videoSettings": {"video": {"video1": {"width": 2688, "height": 1512, "fps": 20, "bitRateVbrMax": 6000000}}}}
    assert pl.channel_params(only_video) == [{"channel": 0, "width": 2688, "height": 1512, "fps": 20, "bitrate": 6000000}]
    assert pl.channel_params({"streams": {"stream0": {"go2rtcChannel": "X"}}}) == []


def test_enable_and_disable_round_trip():
    data = _settings()
    before = json.loads(json.dumps(data))
    _apply_dotted(data, pl.enable_updates(data))
    for ch in range(3):
        s = data["streams"][f"stream{ch}"]
        assert s["go2rtcChannel"] == f"SIM_Player_{MAC}_{ch}"
        assert s["streamUrl"] == f"http://127.0.0.1:1984/api/stream.flv?src=SIM_Player_{MAC}_{ch}"
    assert data["streams"]["stream0"]["width"] == 1920  # sizes untouched: the player matches them
    assert data["frigate"]["detectStream"] == f"SIM_Player_{MAC}_1"
    assert pl.player_enabled(data) and pl.player_audio(data)  # camera has a mic
    # enabling again keeps the original sources in revert
    _apply_dotted(data, pl.enable_updates(data, audio=False))
    assert data["sim"]["player"]["revert"]["stream1"]["go2rtcChannel"] == "SIM_TestPattern_720"
    assert pl.player_audio(data) is False
    _apply_dotted(data, pl.disable_updates(data))
    assert data["streams"] == before["streams"] and data["frigate"] == before["frigate"]
    assert data["sim"]["player"] == {"enabled": False, "audio": False}  # options kept for next time


def test_enable_needs_a_mac_and_sizes():
    with pytest.raises(ValueError):
        pl.enable_updates({"streams": SETTINGS["streams"]})
    with pytest.raises(ValueError):
        pl.enable_updates({"device": {"mac": MAC}, "streams": {"stream0": {"go2rtcChannel": "x"}}})


def test_go2rtc_streams_are_camera_neutral(tmp_path):
    a = _settings()
    _apply_dotted(a, pl.enable_updates(a))
    b = _settings(device={"mac": "00:00:5E:00:53:66", "features": {}},
                  streams={"stream0": {"go2rtcChannel": "Cam", "width": 2304, "height": 1296, "fps": 20, "bitrate": 4000000}})
    _apply_dotted(b, pl.enable_updates(b))
    off = _settings(device={"mac": "00:00:5E:00:53:99"})
    streams = pl.go2rtc_streams([a, b, off], root=tmp_path, python="/py", ffmpeg="/ff")
    assert sorted(streams) == sorted([f"SIM_Player_{MAC}_0", f"SIM_Player_{MAC}_1", f"SIM_Player_{MAC}_2",
                                      "SIM_Player_00005E005366_0"])
    src = streams["SIM_Player_00005E005366_0"]
    assert src.startswith(f"exec:/py {pl.FEED_SCRIPT} --media {tmp_path} --camera 00005E005366 --channel 0 ")
    assert "--width 2304 --height 1296 --fps 20 --bitrate 4000000" in src and "--audio" not in src
    assert src.endswith("--ffmpeg /ff --output {output}")
    assert "--audio" in streams[f"SIM_Player_{MAC}_2"] and "--width 640 --height 360 --fps 12" in streams[f"SIM_Player_{MAC}_2"]


def test_feed_source_refuses_paths_with_spaces(tmp_path):
    with pytest.raises(ValueError):
        pl.feed_source(MAC, {"channel": 0, "width": 2, "height": 2, "fps": 1, "bitrate": 1}, False,
                       root=tmp_path / "with space", python="/py", ffmpeg="")


def test_write_go2rtc_config(tmp_path):
    path = tmp_path / "player" / "go2rtc-player.yaml"
    assert pl.write_go2rtc_config({"SIM_Player_X_0": "exec:a {output}"}, path) is True
    assert yaml.safe_load(path.read_text())["streams"] == {"SIM_Player_X_0": "exec:a {output}"}
    assert pl.write_go2rtc_config({"SIM_Player_X_0": "exec:a {output}"}, path) is False
    assert pl.write_go2rtc_config({}, path) is True and not path.exists()
    assert pl.write_go2rtc_config({}, path) is False


def test_go2rtc_managers_load_the_player_config(tmp_path, monkeypatch):
    from Web.frigate_go2rtc import apply_streams_to_frigate_config, merged_streams
    from Web.go2rtc_manager import Go2RTCManager

    player = tmp_path / "go2rtc-player.yaml"
    monkeypatch.setenv("GO2RTC_SIM_CONFIG", "")
    monkeypatch.setenv("GO2RTC_PLAYER_CONFIG", str(player))
    mgr = Go2RTCManager(config_path=tmp_path / "config.yaml", log_path=tmp_path / "go2rtc.log")
    assert mgr.build_command(Path("go2rtc"), tmp_path / "config.yaml") == ["go2rtc", "-c", str(tmp_path / "config.yaml")]
    pl.write_go2rtc_config({"SIM_Player_X_0": "exec:a --output {output}"}, player)
    assert mgr.build_command(Path("go2rtc"), tmp_path / "config.yaml")[3:] == ["-c", str(player.resolve())]
    (tmp_path / "config.yaml").write_text("streams: {cam: rtsp://x}\n")
    streams = merged_streams(tmp_path / "config.yaml", mgr.extra_config_paths)
    assert streams == {"SIM_Player_X_0": "exec:a --output {output}", "cam": "rtsp://x"}
    cfg = apply_streams_to_frigate_config({}, streams)
    assert cfg["go2rtc"]["streams"]["SIM_Player_X_0"] == "exec:a --output {{output}}"


def test_frigate_detects_on_the_player_stream():
    from Unifi.frigate_config import camera_config

    data = _settings()
    _apply_dotted(data, pl.enable_updates(data))
    name, cfg = camera_config(data)
    assert f"/SIM_Player_{MAC}_1?" in cfg["ffmpeg"]["inputs"][0]["path"]
    assert cfg["detect"]["width"] == 1280 and cfg["detect"]["height"] == 720


# --------------------------------------------------------------------------- control
def test_clip_plan():
    now = 1000.0
    c = {"clip": "a.mp4", "playAt": now - 0.5, "duration": 10.0, "loop": False, "channels": None}
    assert feed.clip_plan(c, 1, now) == ("a.mp4", 0.0, False, 0)
    assert feed.clip_plan({**c, "playAt": now - 4}, 1, now) == ("a.mp4", 4.0, False, 0)  # feed restarted mid-clip
    assert feed.clip_plan({**c, "playAt": now - 11}, 1, now) is None  # already over
    assert feed.clip_plan({**c, "playAt": now - 23, "loop": True}, 1, now) == ("a.mp4", 3.0, True, 0)
    assert feed.clip_plan({**c, "channels": [0, 2]}, 1, now) is None
    assert feed.clip_plan({**c, "channels": [1]}, 1, now)[0] == "a.mp4"
    assert feed.clip_plan({"clip": None}, 1, now) is None
    assert feed.clip_plan({**c, "playAt": now - 30, "duration": None}, 1, now) == ("a.mp4", 30.0, False, 0)


def test_clip_plan_with_a_first_frame_hold():
    """The clip's timeline starts `hold` s after playAt on every channel; a feed joining later
    plays the rest of the hold or joins the clip where the other channels are."""
    now = 1000.0
    c = {"clip": "a.mp4", "playAt": now - 0.5, "duration": 10.0, "loop": False, "hold": 3}
    assert feed.clip_plan(c, 1, now) == ("a.mp4", 0.0, False, 3)  # fresh request: whole hold
    assert feed.clip_plan({**c, "hold": 5, "playAt": now - 2.2}, 1, now) == ("a.mp4", 0.0, False, 3)  # rest of it
    assert feed.clip_plan({**c, "playAt": now - 2.8}, 1, now) == ("a.mp4", 0.0, False, 0)  # hold nearly over
    assert feed.clip_plan({**c, "playAt": now - 7}, 1, now) == ("a.mp4", 4.0, False, 0)  # 7 - 3 s into the clip
    assert feed.clip_plan({**c, "playAt": now - 12}, 1, now) == ("a.mp4", 9.0, False, 0)  # not over: 3 s later
    assert feed.clip_plan({**c, "playAt": now - 14}, 1, now) is None
    assert feed.clip_plan({**c, "playAt": now - 26, "loop": True}, 1, now) == ("a.mp4", 3.0, True, 0)
    assert feed.clip_plan({**c, "hold": 2.2}, 1, now)[3] == 3  # whole GOPs: rounded up
    for bad in (None, -1, True, "3", float("nan")):
        assert feed.clip_plan({**c, "hold": bad}, 1, now)[3] == 0
    assert feed.clip_plan({**c, "hold": 999}, 1, now)[3] == feed.MAX_HOLD_S


def test_control_play_stop_and_status(tmp_path):
    ctl = pl.PlayerControl(tmp_path)
    first = ctl.play(MAC, "a.mp4", loop=False, channels=[1], duration=10.0, hold=0)
    assert first["seq"] == 1 and ctl.control(MAC)["channels"] == [1]
    st = ctl.status(MAC, [0, 1], now=first["playAt"] + 4)
    assert st["requested"] == "a.mp4" and st["position"] == 4.0 and st["endsAt"] == round(first["playAt"] + 10, 3)
    assert st["channels"] == {"0": {"running": False}, "1": {"running": False}} and st["playing"] is False
    feed.write_json(ctl.status_path(MAC, 1), {"state": "clip", "clip": "a.mp4", "clipStartedAt": first["playAt"],
                                              "updatedAt": first["playAt"] + 3.5, "size": [1280, 720], "fps": 15})
    st = ctl.status(MAC, [1], now=first["playAt"] + 4)
    assert st["channels"]["1"]["running"] is True and st["channels"]["1"]["position"] == 4.0 and st["playing"]
    assert ctl.status(MAC, [1], now=first["playAt"] + 60)["channels"]["1"]["running"] is False  # stale status file
    done = ctl.status(MAC, [1], now=first["playAt"] + 12)
    assert done["requested"] is None and done["finished"] == "a.mp4"
    assert ctl.stop(MAC)["seq"] == 2 and ctl.status(MAC, [1])["requested"] is None


def test_control_status_counts_the_hold():
    ctl = pl.PlayerControl(Path("/nonexistent"))
    ctl.control = lambda mac: {"clip": "a.mp4", "playAt": 100.0, "duration": 10.0, "hold": 3}
    st = ctl.status(MAC, [], now=101.0)
    assert st["hold"] == 3 and st["holding"] is True and st["position"] == 0.0 and st["endsAt"] == 113.0
    st = ctl.status(MAC, [], now=105.0)
    assert st["holding"] is False and st["position"] == 2.0
    assert ctl.status(MAC, [], now=112.0)["requested"] == "a.mp4"  # 9 s into the clip
    assert ctl.status(MAC, [], now=113.5)["finished"] == "a.mp4"


# --------------------------------------------------------------------------- bitstream / FLV
def _au(*nals):
    return b"".join(b"\x00\x00\x00\x01" + n for n in nals)


SPS, PPS = b"\x67\x64\x00\x1f\xac\xb4", b"\x68\xef\x3c\xb0"
IDR_AU = _au(b"\x09\xf0", SPS, PPS, b"\x06\x05\x01", b"\x65\x88\x80\x00\x00\x03\x00\x01")
P_AU = _au(b"\x09\xf0", b"\x41\x9a\x00\x00\x03\x00")


def test_split_access_units_on_delimiters():
    data = IDR_AU + P_AU + P_AU
    for size in (1, 3, 7, len(data)):
        chunks = [data[i:i + size] for i in range(0, len(data), size)]
        assert list(feed.split_access_units(iter(chunks))) == [IDR_AU, P_AU, P_AU]
    assert feed.is_idr(IDR_AU) and not feed.is_idr(P_AU)
    assert feed.nal_types(IDR_AU) == [9, 7, 8, 6, 5]
    assert feed.parameter_sets(IDR_AU) == [SPS, PPS]


def _tags(data):
    assert data[:3] == b"FLV"
    pos, out = 13, []
    while pos < len(data):
        size = int.from_bytes(data[pos + 1:pos + 4], "big")
        ts = int.from_bytes(data[pos + 4:pos + 7], "big") | (data[pos + 7] << 24)
        body = data[pos + 11:pos + 11 + size]
        assert int.from_bytes(data[pos + 11 + size:pos + 15 + size], "big") == 11 + size
        out.append((data[pos], ts, body))
        pos += 15 + size
    return out


def test_flv_writer_keeps_one_clock_across_pieces():
    w = feed.FlvWriter(640, 360, 15, audio=True)
    data = b""
    for au in [IDR_AU, P_AU, P_AU, IDR_AU, P_AU]:  # second IDR = a splice (same SPS/PPS)
        data += w.video(au, prefix=w.pcm(b"\x00\x00" * 2940))
    tags = _tags(data)
    assert data[4] == 0x05  # audio + video
    assert tags[0][0] == 18 and b"onMetaData" in tags[0][2]
    video = [(ts, body) for t, ts, body in tags if t == 9]
    audio = [ts for t, ts, body in tags if t == 8]
    assert video[0][1][:2] == b"\x17\x00"  # one sequence header for identical parameter sets
    assert sum(1 for ts, b in video if b[1] == 0) == 1
    frames = [(ts, b[0]) for ts, b in video if b[1] == 1]
    assert [ts for ts, _ in frames] == [0, 67, 133, 200, 267]
    assert [k for _, k in frames] == [0x17, 0x27, 0x27, 0x17, 0x27]
    assert audio == [0, 67, 133, 200, 267]
    body = video[1][1][5:]  # first frame: AVCC, no AUD
    n = int.from_bytes(body[:4], "big")
    assert body[4:4 + n] == SPS
    meta = tags[0][2]
    i = meta.index(b"width") + 5
    assert struct.unpack(">d", meta[i + 1:i + 9])[0] == 640.0


def test_flv_writer_resends_changed_parameter_sets():
    w = feed.FlvWriter(640, 360, 15, audio=False)
    other = _au(b"\x09\xf0", b"\x67\x64\x00\x28\xac\xb4", PPS, b"\x65\x88")
    tags = _tags(w.video(IDR_AU) + w.video(other))
    assert sum(1 for t, ts, b in tags if t == 9 and b[1] == 0) == 2


def test_encoder_settings_are_g4_like():
    args = feed.encode_args(1280, 720, 15, 1000000)
    x264 = args[args.index("-x264-params") + 1]
    for opt in ("sliced-threads=0", "keyint=15", "min-keyint=15", "scenecut=0", "aud=1", "repeat-headers=1"):
        assert opt in x264.split(":")
    assert args[args.index("-bf") + 1] == "0" and args[args.index("-maxrate") + 1] == "1000000"
    assert "fps=15,scale=1280:720" in args[args.index("-vf") + 1]
    out = feed.output_cmd("rtsp://127.0.0.1:8554/x", audio=True)
    assert out[-1] == "rtsp://127.0.0.1:8554/x" and "copy" in out and "aac" in out


# --------------------------------------------------------------------------- API
class FakeGo2rtc:
    def __init__(self):
        self.reloads = 0

    def reload(self):
        self.reloads += 1


def _endpoint(router, path, method):
    for r in router.routes:
        if r.path == path and method in r.methods:
            return r.endpoint
    raise AssertionError(f"{method} {path} not found")


@pytest.fixture
def api(tmp_path, monkeypatch):
    cams = tmp_path / "camera_data"
    cams.mkdir()
    (cams / f"{MAC}_Settings.json").write_text(json.dumps(_settings()))
    media = tmp_path / "media"
    store = pl.ClipStore(media, max_bytes=100, prober=lambda p: {"duration": 6.0, "hasAudio": True, "hasVideo": True})
    m = CameraManager(cams, lambda p: None, None, host_ip_resolver=None)
    g = FakeGo2rtc()
    router = build_router(m, g, cams, store=store, media_root=media)
    monkeypatch.setattr(pl.shutil, "which", lambda name: None)
    return SimpleNamespace(router=router, go2rtc=g, cams=cams, media=media, store=store,
                           call=lambda path, method, *a, **kw: _endpoint(router, path, method)(*a, **kw))


class FakeRequest:
    def __init__(self, chunks, length=None):
        self.chunks = chunks
        self.headers = {"content-length": str(length)} if length is not None else {}

    async def stream(self):
        for c in self.chunks:
            yield c


def _upload(api, name, chunks, **kw):
    return asyncio.run(_endpoint(api.router, "/api/sim/clips/{name}", "PUT")(name, FakeRequest(chunks, kw.pop("length", None)), **kw))


def _status(exc):
    return exc.value.status_code


def test_api_clip_upload_list_delete(api):
    info = _upload(api, "walk.mp4", [b"x" * 10], overwrite=False)
    assert info["name"] == "walk.mp4" and info["size"] == 10
    with pytest.raises(HTTPException) as e:
        _upload(api, "walk.mp4", [b"x"], overwrite=False)
    assert _status(e) == 409
    with pytest.raises(HTTPException) as e:
        _upload(api, "big.mp4", [b"x" * 60, b"x" * 60], overwrite=False)
    assert _status(e) == 413
    with pytest.raises(HTTPException) as e:
        _upload(api, "big.mp4", [b"x"], length=10_000, overwrite=False)
    assert _status(e) == 413
    with pytest.raises(HTTPException) as e:
        _upload(api, "evil.sh", [b"x"], overwrite=False)
    assert _status(e) == 400
    assert [c["name"] for c in api.call("/api/sim/clips", "GET")["clips"]] == ["walk.mp4"]
    with pytest.raises(HTTPException) as e:
        api.call("/api/sim/clips/{name}", "DELETE", "../walk.mp4")
    assert _status(e) == 400
    with pytest.raises(HTTPException) as e:
        api.call("/api/sim/clips/{name}", "DELETE", "nope.mp4")
    assert _status(e) == 404
    assert api.call("/api/sim/clips/{name}", "DELETE", "walk.mp4")["deleted"] == "walk.mp4"


def test_api_play_needs_the_player_on(api):
    api.store.save("walk.mp4", [b"x"])
    with pytest.raises(HTTPException) as e:
        api.call("/api/sim/play", "POST", {"camera": "Test Camera", "clip": "walk.mp4"})
    assert _status(e) == 409 and "turn it on first" in e.value.detail
    with pytest.raises(HTTPException) as e:
        api.call("/api/sim/play", "POST", {"camera": "NOPE", "clip": "walk.mp4"})
    assert _status(e) == 404
    with pytest.raises(HTTPException) as e:
        api.call("/api/sim/play", "POST", {"clip": "walk.mp4"})
    assert _status(e) == 400


def test_api_enable_play_stop_disable(api):
    api.store.save("walk.mp4", [b"x"])
    res = api.call("/api/sim/player", "POST", {"camera": "00:00:5e:00:53:ff", "enabled": True})
    assert res["enabled"] and res["streams"] == [f"SIM_Player_{MAC}_{c}" for c in range(3)]
    assert res["go2rtcReloaded"] is True and res["restarted"] is False and api.go2rtc.reloads == 1
    saved = json.loads((api.cams / f"{MAC}_Settings.json").read_text())
    assert saved["streams"]["stream0"]["go2rtcChannel"] == f"SIM_Player_{MAC}_0"
    cfg = yaml.safe_load((api.media / "player" / "go2rtc-player.yaml").read_text())["streams"]
    assert sorted(cfg) == res["streams"] and "--audio" in cfg[f"SIM_Player_{MAC}_0"]
    # same again: nothing changes, go2rtc is left alone
    assert api.call("/api/sim/player", "POST", {"camera": "Test Camera", "enabled": True})["go2rtcReloaded"] is False

    for bad in ({"channel": 5}, {"channel": "two"}, {"loop": "yes"}, {"channel": True}, {"hold": -1},
                {"hold": "3"}, {"hold": True}, {"hold": 31}):
        with pytest.raises(HTTPException) as e:
            api.call("/api/sim/play", "POST", {"camera": "Test Camera", "clip": "walk.mp4", **bad})
        assert _status(e) == 400
    with pytest.raises(HTTPException) as e:
        api.call("/api/sim/play", "POST", {"camera": "Test Camera", "clip": "other.mp4"})
    assert _status(e) == 404

    st = api.call("/api/sim/play", "POST", {"camera": f"{MAC}_Settings.json", "clip": "walk.mp4", "channel": 1})
    assert st["requested"] == "walk.mp4" and st["duration"] == 6.0 and st["endsAt"] > st["startedAt"]
    control = json.loads((api.media / "player" / "control" / f"{MAC}.json").read_text())
    assert control["clip"] == "walk.mp4" and control["channels"] == [1] and control["loop"] is False
    assert control["hold"] == feed.DEFAULT_HOLD_S == 3 and st["hold"] == 3 and st["holding"] is True
    assert st["endsAt"] == round(st["startedAt"] + 3 + 6.0, 3)
    st = api.call("/api/sim/play", "POST", {"camera": "Test Camera", "clip": "walk.mp4", "hold": 1.5})
    assert st["hold"] == 2  # whole seconds (GOPs), rounded up
    st = api.call("/api/sim/play", "POST", {"camera": "Test Camera", "clip": "walk.mp4", "hold": 0})
    assert st["hold"] == 0 and st["holding"] is False
    assert api.call("/api/sim/play", "GET", camera="Test Camera")["requested"] == "walk.mp4"
    with pytest.raises(HTTPException) as e:
        api.call("/api/sim/clips/{name}", "DELETE", "walk.mp4")
    assert _status(e) == 409
    assert api.call("/api/sim/play/stop", "POST", {"camera": "Test Camera"})["requested"] is None

    res = api.call("/api/sim/player", "POST", {"camera": "Test Camera", "enabled": False})
    assert res["enabled"] is False and res["go2rtcReloaded"] is True
    saved = json.loads((api.cams / f"{MAC}_Settings.json").read_text())
    assert saved["streams"] == SETTINGS["streams"] and saved["frigate"] == SETTINGS["frigate"]
    assert not (api.media / "player" / "go2rtc-player.yaml").exists()


def test_api_player_validation(api):
    for body in ({"camera": "Test Camera"}, {"camera": "Test Camera", "enabled": "yes"},
                 {"camera": "Test Camera", "enabled": True, "audio": "no"}):
        with pytest.raises(HTTPException) as e:
            api.call("/api/sim/player", "POST", body)
        assert _status(e) == 400
    with pytest.raises(HTTPException) as e:
        api.call("/api/sim/player", "POST", {"camera": "Test Camera", "enabled": True, "idleClip": "missing.mp4"})
    assert _status(e) == 404
    listing = api.call("/api/sim/player", "GET")
    assert listing["cameras"][0]["enabled"] is False and listing["cameras"][0]["mac"] == MAC


def test_channels_arg():
    assert _channels_arg(None, [0, 1, 2]) is None and _channels_arg("all", [0, 1]) is None
    assert _channels_arg([2, 0, 2], [0, 1, 2]) == [0, 2] and _channels_arg("1", [0, 1]) == [1]
    for bad in (3, "x", [0, 9], True):
        with pytest.raises(ValueError):
            _channels_arg(bad, [0, 1, 2])
