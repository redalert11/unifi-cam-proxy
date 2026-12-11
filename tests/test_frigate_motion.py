"""Protect's motion sensitivity and motion switch -> Frigate threshold and EventSmartMotion."""
import json
from types import SimpleNamespace

import pytest

from Unifi import frigate_config as FC
from Web.frigate_bridge import FrigateBridge

FULL = [0, 0, 1000, 0, 1000, 1000, 0, 1000]
CAMERA = "ucp_00005e005302"
FILE = "00005E005302_Settings.json"
MESSAGES = ("ChangeSmartMotionSettings", "ChangeAnalyticsSettings")
ON = {"ChangeSmartMotionSettings": {"enable": True}, "ChangeAnalyticsSettings": {"sendEvents": 1, "sendPulse": 1}}
OFF = {"ChangeSmartMotionSettings": {"enable": False}, "ChangeAnalyticsSettings": {"sendEvents": 0, "sendPulse": 0}}


METHOD = {"ChangeSmartMotionSettings": "enhanced", "ChangeAnalyticsSettings": "stable"}


def settings(message, *levels, switch=ON):
    zones = {str(i): {"coord": FULL, "level": lv} for i, lv in enumerate(levels, 1)}
    return {
        "device": {"mac": "00:00:5E:00:53:02", "features": {"motionDetect": [METHOD[message]]}},
        "frigate": {"enabled": True},
        "streams": {"stream1": {"go2rtcChannel": "PTZ_sub", "width": 1280, "height": 720}},
        "lastReceived": {message: {"zones": zones, **switch[message]}},
    }


@pytest.mark.parametrize("message", MESSAGES)
@pytest.mark.parametrize("level, sensitivity, threshold", [(70, 30, 38), (50, 50, 30), (25, 75, 20)])
def test_level_on_the_wire_is_turned_around(message, level, sensitivity, threshold):
    s = settings(message, level)
    assert FC.motion_sensitivity(s) == sensitivity
    assert FC.camera_config(s)[1]["motion"]["threshold"] == threshold


@pytest.mark.parametrize("message", MESSAGES)
def test_most_sensitive_zone_counts(message):
    s = settings(message, 70, 30)
    assert FC.motion_sensitivity(s) == 70
    assert FC.camera_config(s)[1]["motion"]["threshold"] == FC.motion_threshold(70)


def test_no_or_unreadable_levels_give_the_middle():
    assert FC.motion_sensitivity({}) == 50
    assert FC.motion_sensitivity(settings("ChangeAnalyticsSettings", None, "x")) == 50
    assert FC.motion_sensitivity(settings("ChangeAnalyticsSettings", None, 20)) == 80


@pytest.mark.parametrize("message", MESSAGES)
def test_motion_switch(message):
    assert FC.motion_enabled(settings(message, 50, switch=ON)) is True
    assert FC.motion_enabled(settings(message, 50, switch=OFF)) is False
    assert FC.motion_enabled({}) is True


@pytest.mark.parametrize("message", MESSAGES)
def test_motion_off_leaves_frigates_motion_detection_alone(message):
    assert FC.camera_config(settings(message, 50, switch=OFF))[1]["motion"] == {"threshold": 30}


def both_messages(declared, enable, send_events):
    """A camera with both messages stored: smart motion at sensitivity 80, analytics at sensitivity 30."""
    s = settings("ChangeSmartMotionSettings", 20)
    s["device"]["features"] = {} if declared is None else {"motionDetect": declared}
    s["lastReceived"]["ChangeSmartMotionSettings"]["enable"] = enable
    s["lastReceived"]["ChangeAnalyticsSettings"] = {"zones": {"1": {"coord": FULL, "level": 70}},
                                                    "sendEvents": send_events, "sendPulse": send_events}
    return s


BOTH = ["stable", "enhanced"]


@pytest.mark.parametrize("declared, enable, send_events, on, sensitivity", [
    (BOTH, False, 1, True, 30),            # stable chosen
    (BOTH, True, 0, True, 80),             # enhanced chosen
    (BOTH, False, 0, False, 80),           # motion off
    (["enhanced"], False, 1, False, 80),   # the sendEvents 1 is stale
    (["enhanced"], True, 0, True, 80),
    (["stable"], True, 0, False, 30),      # the enable true is stale
    (None, True, 0, False, 30),            # motionDetect missing = stable
    (None, False, 1, True, 30),
])
def test_only_declared_methods_count(declared, enable, send_events, on, sensitivity):
    s = both_messages(declared, enable, send_events)
    assert FC.motion_enabled(s) is on
    assert FC.motion_sensitivity(s) == sensitivity
    assert FC.camera_config(s)[1]["motion"]["threshold"] == FC.motion_threshold(sensitivity)


def test_only_a_stale_message_stored_counts_as_nothing_stored():
    s = settings("ChangeAnalyticsSettings", 20, switch=OFF)
    s["device"]["features"] = {"motionDetect": ["enhanced"]}
    assert FC.motion_enabled(s) is True
    assert FC.motion_sensitivity(s) == 50


def test_stable_chosen_on_a_camera_with_both_methods_sends_motion(tmp_path):
    _fb, wss, store, motion = bridge(tmp_path, both_messages(BOTH, False, 1))
    motion("ON")
    assert wss.motions == ["start"]
    store(both_messages(BOTH, False, 0))
    motion("ON")
    assert wss.motions == ["start", "stop"]


class FakeWss:
    def __init__(self):
        self.motion = SimpleNamespace(active=False)
        self.motions = []

    def is_connected(self):
        return True

    def simulate_motion(self, edge):
        self.motions.append(edge)
        self.motion.active = edge == "start"


def bridge(tmp_path, first):
    camdir = tmp_path / "cams"
    camdir.mkdir()
    (camdir / FILE).write_text(json.dumps(first))
    wss = FakeWss()
    cm = SimpleNamespace(runtimes={FILE: SimpleNamespace(wss_service=wss)})
    fb = FrigateBridge(cm, camdir, frigate_config=tmp_path / "config.yml", restart=lambda: True,
                       live_update=lambda t: True, frigate_up=lambda: True)
    fb.sync_once()

    def store(s):
        (camdir / FILE).write_text(json.dumps(s))

    def motion(state):
        fb.handle({"topic": f"{CAMERA}/motion", "payload": state})

    return fb, wss, store, motion


@pytest.mark.parametrize("message", MESSAGES)
def test_motion_off_sends_nothing(tmp_path, message):
    fb, wss, _store, motion = bridge(tmp_path, settings(message, 50, switch=OFF))
    motion("ON")
    motion("OFF")
    fb.sync_once()
    assert wss.motions == []


@pytest.mark.parametrize("message", MESSAGES)
def test_switching_off_stops_a_running_event_at_the_next_sync(tmp_path, message):
    fb, wss, store, motion = bridge(tmp_path, settings(message, 50))
    motion("ON")
    fb.sync_once()
    assert wss.motions == ["start"]  # still on: the event keeps running
    store(settings(message, 50, switch=OFF))
    fb.sync_once()
    assert wss.motions == ["start", "stop"]
    fb.sync_once()
    motion("ON")
    motion("OFF")
    assert wss.motions == ["start", "stop"]
    store(settings(message, 50))  # on again: the next motion counts
    motion("ON")
    assert wss.motions == ["start", "stop", "start"]


@pytest.mark.parametrize("message", MESSAGES)
def test_motion_on_right_after_switching_off_stops_without_waiting_for_the_sync(tmp_path, message):
    _fb, wss, store, motion = bridge(tmp_path, settings(message, 50))
    motion("ON")
    store(settings(message, 50, switch=OFF))
    motion("ON")
    assert wss.motions == ["start", "stop"]


def test_unreadable_settings_file_leaves_motion_on(tmp_path):
    _fb, wss, _store, motion = bridge(tmp_path, settings("ChangeAnalyticsSettings", 50))
    (tmp_path / "cams" / FILE).write_text("{")
    motion("ON")
    assert wss.motions == ["start"]
