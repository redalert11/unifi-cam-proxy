"""Phase 2: Frigate config from Protect's settings, Frigate events -> EventSmartDetect, runtime sync."""
import json
from types import SimpleNamespace

import yaml

from Unifi import frigate_config as FC
from Unifi.frigate_events import FrigateDetectionTranslator, protect_coord, zone_ids
from Web.frigate_bridge import FrigateBridge

FULL = [0, 0, 1000, 0, 1000, 1000, 0, 1000]


def settings(enabled=True, smart=None, motion_level=25, masks=None):
    s = {
        "name": "Driveway",
        "device": {"mac": "00:00:5E:00:53:02"},
        "streams": {
            "stream0": {"go2rtcChannel": "PTZ", "width": 2304, "height": 1296},
            "stream1": {"go2rtcChannel": "PTZ_sub", "width": 1280, "height": 720},
        },
        "lastReceived": {
            "ChangeAnalyticsSettings": {"zones": {"1": {"coord": FULL, "level": motion_level}}},
        },
    }
    if enabled is not None:
        s["frigate"] = {"enabled": enabled}
    if smart is not None:
        s["lastReceived"]["ChangeSmartDetectSettings"] = smart
    if masks is not None:
        s["lastReceived"]["ChangeIspSettings"] = {"masks": masks}
    return s


def test_names_and_coords():
    assert FC.camera_name("00:00:5E:00:53:02") == "ucp_00005e005302"
    assert FC.mac_from_camera_name("ucp_00005e005302") == "00005E005302"
    assert FC.coords([50, 50, 600, 50, 800, 400]) == "0.05,0.05,0.6,0.05,0.8,0.4"
    assert FC.coords([0, 0, 1000, 1000]) is None
    assert FC.score_threshold(50) == 0.7 and FC.score_threshold(100) == 0.55 and FC.score_threshold(0) == 0.85
    assert FC.motion_threshold(50) == 30 and FC.motion_threshold(100) == 10


def test_disabled_camera_has_no_frigate_config():
    assert FC.camera_config(settings(enabled=False)) is None
    assert FC.camera_config(settings(enabled=None)) is None


def test_camera_config_from_protect_settings():
    smart = {"enableSmartDetect": ["person", "vehicle"],
             "zones": {"1": {"coord": FULL, "sensitivity": 50, "objectTypes": ["person", "vehicle"]},
                       "2": {"coord": [100, 100, 400, 150, 250, 450], "sensitivity": 80, "objectTypes": ["person"]}}}
    name, cfg = FC.camera_config(settings(smart=smart, masks={"1": {"coord": [700, 700, 950, 700, 950, 950, 700, 950]}}))
    assert name == "ucp_00005e005302"
    assert cfg["ffmpeg"]["inputs"][0]["path"] == "rtsp://127.0.0.1:8554/PTZ_sub?video"
    assert cfg["detect"] == {"enabled": True, "width": 1280, "height": 720, "fps": 5}
    assert cfg["objects"]["track"] == ["person", "car", "truck", "bus", "motorcycle", "bicycle"]
    assert cfg["objects"]["filters"]["person"]["threshold"] == FC.score_threshold(80)  # best zone wins
    assert cfg["objects"]["filters"]["car"]["threshold"] == FC.score_threshold(50)
    assert cfg["zones"]["z2"] == {"coordinates": "0.1,0.1,0.4,0.15,0.25,0.45", "objects": ["person"]}
    assert cfg["motion"]["threshold"] == FC.motion_threshold(75)  # level 25 on the wire
    assert cfg["motion"]["mask"] == ["0.7,0.7,0.95,0.7,0.95,0.95,0.7,0.95"] == cfg["objects"]["mask"]
    assert cfg["record"] == {"enabled": False} and cfg["snapshots"] == {"enabled": False}


def test_defaults_before_protect_sends_smart_settings():
    name, cfg = FC.camera_config(settings())
    assert cfg["objects"]["track"][:2] == ["person", "car"] and "dog" in cfg["objects"]["track"]
    assert "zones" not in cfg


def test_build_config_keeps_go2rtc_and_mqtt():
    cur = {"go2rtc": {"streams": {"PTZ": ["tapo://x"]}}, "mqtt": {"enabled": False}, "version": "0.18-0"}
    new = FC.build_config(cur, {"ucp_a": {"detect": {}}})
    assert new["go2rtc"] == cur["go2rtc"] and new["mqtt"] == {"enabled": False} and new["version"] == "0.18-0"
    assert new["detectors"]["ov"] == {"type": "openvino", "device": "GPU"}
    assert new["ffmpeg"]["hwaccel_args"] == "preset-vaapi" and list(new["cameras"]) == ["ucp_a"]


def test_smart_detect_features():
    assert FC.smart_detect_features({"audioCodecs": ["aac"]})["smartDetect"] == \
        ["person", "vehicle", "animal", "lineCrossing", "lineCrossingCounting"]
    assert FC.smart_detect_features({"smartDetect": ["person", "lineCrossing"]})["smartDetect"] == \
        ["person", "lineCrossing", "vehicle", "animal", "lineCrossingCounting"]


# --- events ------------------------------------------------------------------------------------

def ev(kind, fid="a", label="person", box=(128, 72, 256, 432), zones=("z1",), score=0.8, fp=False):
    return {"type": kind, "after": {"id": fid, "camera": "ucp_00005e005302", "label": label, "box": list(box),
                                    "score": score, "top_score": score, "current_zones": list(zones), "false_positive": fp}}


def clock_factory():
    t = {"n": 0}

    def clock():
        t["n"] += 100
        return {"clockMonotonic": t["n"], "clockStream": t["n"], "clockStreamRate": 1000, "clockWall": 1_700_000_000_000 + t["n"]}
    return clock


def test_coord_and_zone_helpers():
    assert protect_coord([128, 72, 256, 432], 1280, 720) == [100, 100, 100, 500]
    assert zone_ids(["z2", "z1", "porch", "z1"]) == [1, 2]


def test_enter_moving_leave_sequence():
    t = FrigateDetectionTranslator(1280, 720, clock=clock_factory())
    assert t.on_event(ev("new", fp=True)) == []          # false positive: nothing
    assert t.on_event(ev("new", zones=())) == []          # outside every Protect zone
    enter = t.on_event(ev("update"))
    assert len(enter) == 1 and enter[0]["edgeType"] == "enter"
    d = enter[0]["descriptors"][0]
    assert d["objectType"] == "person" and d["coord"] == [100, 100, 100, 500] and d["zones"] == [1] and d["confidenceLevel"] == 80
    assert enter[0]["zonesStatus"] == {"1": {"level": 80, "status": "enter"}}
    assert t.on_event(ev("new", fid="b", label="car", zones=("z1", "z2"), score=0.9)) == []  # joins the running event
    moving = t.tick()
    assert moving["edgeType"] == "moving" and moving["objectTypes"] == ["person", "vehicle"] and len(moving["descriptors"]) == 2
    assert t.on_event(ev("end")) == []                     # one object left, the other is still there
    leave = t.on_event(ev("end", fid="b", label="car"))
    assert len(leave) == 1 and leave[0]["edgeType"] == "leave" and leave[0]["descriptors"] == []
    assert [s["smartDetectSnapshotType"] for s in leave[0]["smartDetectSnapshots"]] == ["person", "vehicle"]
    assert leave[0]["trackerIDAttrMap"]["2"] == {"objectType": "vehicle", "zone": [1, 2]}
    assert [p["eventId"] for p in (enter[0], moving, leave[0])] == [1, 2, 3]
    assert t.tick() is None and t.status()["active"] is False


def test_unknown_label_and_no_zone_mode():
    t = FrigateDetectionTranslator(1280, 720, require_zone=False, clock=clock_factory())
    assert t.on_event(ev("new", label="umbrella")) == []
    assert t.on_event(ev("new", zones=()))[0]["descriptors"][0]["zones"] == [1]


# --- runtime -----------------------------------------------------------------------------------

class FakeWss:
    def __init__(self):
        self.sent = []
        self.motion = SimpleNamespace(active=False)
        self.smart = SimpleNamespace(_next_event_id=iter(range(100, 200)).__next__,
                                     _clock=lambda: {"clockMonotonic": 1, "clockStream": 1, "clockStreamRate": 1000, "clockWall": 2})
        self.motions = []

    def is_connected(self):
        return True

    def send_event(self, fn, payload):
        self.sent.append((fn, payload))

    def simulate_motion(self, edge):
        self.motions.append(edge)
        self.motion.active = edge == "start"


def test_bridge_sync_writes_config_once_and_routes_events(tmp_path):
    camdir = tmp_path / "cams"
    camdir.mkdir()
    (camdir / "00005E005302_Settings.json").write_text(json.dumps(settings()))
    (camdir / "00005E005301_Settings.json").write_text(json.dumps({**settings(enabled=False), "device": {"mac": "00:00:5E:00:53:01"}}))
    cfg_file = tmp_path / "config.yml"
    cfg_file.write_text(yaml.safe_dump({"go2rtc": {"streams": {"PTZ": ["tapo://x"]}}, "mqtt": {"enabled": False}}))
    restarts, topics = [], []
    wss = FakeWss()
    cm = SimpleNamespace(runtimes={"00005E005302_Settings.json": SimpleNamespace(wss_service=SimpleNamespace(_manager=wss))})
    fb = FrigateBridge(cm, camdir, frigate_config=cfg_file, restart=lambda: restarts.append(1) or True,
                       live_update=lambda t: topics.append(t) or True, frigate_up=lambda: True)
    # First write adds the detector/model: global change -> restart, no live topics.
    assert fb.sync_once() is True and fb.sync_once() is False and len(restarts) == 1 and topics == []
    # A zone drawn in Protect: applied live, no restart.
    s2 = settings(smart={"enableSmartDetect": ["person"], "zones": {"1": {"coord": FULL, "sensitivity": 60, "objectTypes": ["person"]}}})
    (camdir / "00005E005302_Settings.json").write_text(json.dumps(s2))
    assert fb.sync_once() is True and len(restarts) == 1
    assert topics == ["config/cameras/ucp_00005e005302/objects", "config/cameras/ucp_00005e005302/zones"]
    written = yaml.safe_load(cfg_file.read_text())
    assert list(written["cameras"]) == ["ucp_00005e005302"] and written["go2rtc"]["streams"]["PTZ"] == ["tapo://x"]

    fb.handle({"topic": "events", "payload": json.dumps(ev("new", label="umbrella"))})  # no Protect type -> ignored
    fb.handle({"topic": "events", "payload": json.dumps(ev("new", zones=()))})  # Protect has zones: outside -> ignored
    assert wss.sent == []
    fb.handle({"topic": "events", "payload": json.dumps(ev("new"))})
    fb.handle({"topic": "events", "payload": json.dumps(ev("end"))})
    assert [(fn, p["edgeType"], p["eventId"]) for fn, p in wss.sent] == [("EventSmartDetect", "enter", 100), ("EventSmartDetect", "leave", 101)]
    fb.handle({"topic": "ucp_00005e005302/motion", "payload": "ON"})
    fb.handle({"topic": "ucp_00005e005302/motion", "payload": "ON"})
    fb.handle({"topic": "ucp_00005e005302/motion", "payload": "OFF"})
    assert wss.motions == ["start", "stop"]
    st = fb.status()["cameras"]["00005E005302_Settings.json"]
    assert st["frigateCamera"] == "ucp_00005e005302" and st["detectStream"] == "PTZ_sub" and st["detection"]["sent"] == 2


def test_plan_changes():
    base = FC.build_config({}, {"ucp_a": {"detect": {"fps": 5}, "zones": {}}})
    same = FC.plan_changes(base, base)
    assert same == {"restart": False, "topics": []}
    assert FC.plan_changes({}, base)["restart"] is True
    nxt = FC.build_config(base, {"ucp_a": {"detect": {"fps": 5}, "zones": {"z1": {}}}, "ucp_b": {}})
    assert FC.plan_changes(base, nxt) == {"restart": False, "topics": ["config/cameras/ucp_b/add", "config/cameras/ucp_a/zones"]}
    assert FC.plan_changes(nxt, base)["topics"] == ["config/cameras/ucp_b/remove", "config/cameras/ucp_a/zones"]


def test_no_zone_camera_counts_every_detection(tmp_path):
    camdir = tmp_path / "cams"
    camdir.mkdir()
    (camdir / "00005E005302_Settings.json").write_text(json.dumps(settings()))
    wss = FakeWss()
    cm = SimpleNamespace(runtimes={"00005E005302_Settings.json": SimpleNamespace(wss_service=wss)})
    fb = FrigateBridge(cm, camdir, frigate_config=tmp_path / "c.yml", restart=lambda: True,
                       live_update=lambda t: True, frigate_up=lambda: True)
    fb.sync_once()
    fb.handle({"topic": "events", "payload": json.dumps(ev("new", zones=()))})
    assert [p["edgeType"] for _, p in wss.sent] == ["enter"]


def test_stationary_object_ends_and_comes_back_only_after_moving():
    t = FrigateDetectionTranslator(1280, 720, clock=clock_factory())

    def e(kind, stationary=False, moves=0):
        m = ev(kind)
        m["after"].update({"stationary": stationary, "position_changes": moves})
        return m

    assert [p["edgeType"] for p in t.on_event(e("new", moves=1))] == ["enter"]
    leave = t.on_event(e("update", stationary=True, moves=1))       # sat down: Protect event closes
    assert [p["edgeType"] for p in leave] == ["leave"] and t.tick() is None
    assert t.on_event(e("update", stationary=False, moves=1)) == []  # fidgeting, no new position
    again = t.on_event(e("update", stationary=False, moves=2))      # walked off: new event
    assert [p["edgeType"] for p in again] == ["enter"]
    assert again[0]["descriptors"][0]["trackerID"] == 2
    assert [p["edgeType"] for p in t.on_event(e("end", moves=2))] == ["leave"]


def test_smart_detect_features_declare_audio_types_for_cameras_with_a_mic():
    out = FC.smart_detect_features({"mic": True, "smartDetect": ["alrmSpeak"]})["smartDetect"]
    assert out[:4] == ["alrmSpeak", "person", "vehicle", "animal"]
    assert {typ for typ, _ in FC.AUDIO_LABELS} <= set(out) and len(out) == len(set(out))
    assert not any(t.startswith("alrm") for t in FC.smart_detect_features({"mic": False})["smartDetect"])


def test_audio_min_volume_follows_protect_mic_volume():
    assert FC.audio_min_volume(100) == 25 and FC.audio_min_volume(50) == 262 and FC.audio_min_volume(0) == 500
    assert FC.audio_min_volume(None) == 25 and FC.audio_min_volume("x") == 25 and FC.audio_min_volume(250) == 25
