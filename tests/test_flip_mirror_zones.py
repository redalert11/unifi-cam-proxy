"""Flip / mirror in Protect: Protect sends the smart-detect zones turned, the picture is not turned."""
import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from Unifi import frigate_config as FC
from Unifi.drivers.stream_driver import StreamDriver
from Unifi.package_check import zone_polygons
from Unifi.wss_manager import ControllerMessage, HousekeepingHandlers, SettingsHandlers
from Web.frigate_bridge import FrigateBridge

PROBE = Path(__file__).resolve().parent / "fixtures" / "flip-mirror-probe-7.3.74.json"
DRAWN = [100, 50, 600, 80, 400, 450]  # a zone on the top half, left of the middle
DRAWN_FRIGATE = "0.1,0.05,0.6,0.08,0.4,0.45"
COMBINATIONS = [(0, 0), (1, 0), (0, 1), (1, 1)]  # (flip, mirror)
CAMERA_FILE = "00005E005302_Settings.json"
FRIGATE_NAME = "ucp_00005e005302"


def on_wire(coord, flip, mirror):
    """What Protect sends for a drawn zone: flip makes y into 1000 - y, mirror makes x into 1000 - x."""
    return [1000 - v if (flip if i % 2 else mirror) else v for i, v in enumerate(coord)]


def smart(coord, **extra):
    return {"enableSmartDetect": ["person", "package"],
            "zones": {"1": {"coord": coord, "sensitivity": 50, "objectTypes": ["person", "package"]}}, **extra}


def settings(flip, mirror, **smart_extra):
    return {"device": {"mac": "00:00:5E:00:53:02"}, "frigate": {"enabled": True},
            "streams": {"stream1": {"go2rtcChannel": "PTZ_sub", "width": 1280, "height": 720}},
            "lastReceived": {"ChangeIspSettings": {"flip": flip, "mirror": mirror},
                             "ChangeSmartDetectSettings": smart(on_wire(DRAWN, flip, mirror), **smart_extra)}}


@pytest.mark.parametrize("flip,mirror", COMBINATIONS)
def test_same_drawn_zone_gives_same_frigate_zone(flip, mirror):
    _, cfg = FC.camera_config(settings(flip, mirror))
    assert cfg["zones"]["z1"]["coordinates"] == DRAWN_FRIGATE


@pytest.mark.parametrize("setting", ["ispSettings.isFlippedVertical", "ispSettings.isFlippedHorizontal"])
def test_captured_turned_zone_is_turned_back(setting):
    """The probe's messages: [value after the change, value after restoring it] per field."""
    messages = {m["function"]: m["fields"] for m in json.loads(PROBE.read_text())["results"][setting]["messages"]}
    turned, original = messages["ChangeSmartDetectSettings"]["zones.1.coord"]
    isp = {key: values[0] for key, values in messages["ChangeIspSettings"].items()}
    assert turned != original
    assert FC.zone_coords(turned, {"lastReceived": {"ChangeIspSettings": isp}}) == original


@pytest.mark.parametrize("flip,mirror", COMBINATIONS)
def test_package_zone_is_turned_back(flip, mirror):
    assert zone_polygons(settings(flip, mirror))[1] == [(100, 50), (600, 80), (400, 450)]


def test_no_image_settings_leaves_zones_as_sent():
    s = settings(0, 0)
    del s["lastReceived"]["ChangeIspSettings"]
    assert FC.camera_config(s)[1]["zones"]["z1"]["coordinates"] == DRAWN_FRIGATE


def test_lines_loiter_zones_and_masks_are_not_turned():
    """Whether Protect turns these is not known (docs/settings-honesty.md, Q5): used as they arrive."""
    loiter = {"2": {"coord": DRAWN, "loiterTriggerTimeMaps": {"0": {"objectType": "person", "loiterTriggerTime": 10000}}}}
    s = settings(1, 1, loiterZones=loiter)
    s["lastReceived"]["ChangeIspSettings"]["masks"] = {"1": {"coord": DRAWN}}
    _, cfg = FC.camera_config(s)
    assert cfg["zones"]["l2_10"]["coordinates"] == DRAWN_FRIGATE
    assert cfg["motion"]["mask"] == [DRAWN_FRIGATE] and cfg["objects"]["mask"] == [DRAWN_FRIGATE]


class FileSettings:
    """The camera's settings file, written with dotted keys as CameraSettings does."""

    def __init__(self, path, data):
        self.path, self.data = path, data
        self.update({})

    def get(self, key, default=None):
        node = self.data
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def update(self, updates):
        for key, value in updates.items():
            *parents, leaf = key.split(".")
            node = self.data
            for part in parents:
                node = node.setdefault(part, {})
            node[leaf] = value
        self.path.write_text(json.dumps(self.data))


class Protocol:
    def build_reply(self, msg, payload):
        return payload

    async def send(self, ws, msg):
        pass


def receive(store, function, payload):
    """Run the camera's real handler for one Protect message."""
    cls = SettingsHandlers if function == "ChangeIspSettings" else HousekeepingHandlers
    handler = cls(store, StreamDriver.__new__(StreamDriver), logging.getLogger("test"), Protocol())
    handler._device_id = lambda: "00:00:5E:00:53:02"
    method = handler.on_change_isp_settings if function == "ChangeIspSettings" else handler.on_store_and_ack
    asyncio.run(method(None, ControllerMessage.from_json(json.dumps({
        "from": "UniFiVideo", "to": "ubnt_avclient", "functionName": function, "messageId": 1,
        "inResponseTo": 0, "responseExpected": True, "payload": payload}))))


@pytest.mark.parametrize("isp_first", [True, False])
@pytest.mark.parametrize("sync_between", [True, False])
def test_flip_change_updates_frigate_in_either_message_order(tmp_path, isp_first, sync_between):
    cameras = tmp_path / "cameras"
    cameras.mkdir()
    store = FileSettings(cameras / CAMERA_FILE, settings(0, 0))
    config = tmp_path / "config.yml"
    topics = []
    bridge = FrigateBridge(SimpleNamespace(runtimes={}), cameras, frigate_config=config, restart=lambda: True,
                           live_update=lambda t: topics.append(t) or True, frigate_up=lambda: True)
    bridge.sync_once()

    def zone():
        return yaml.safe_load(config.read_text())["cameras"][FRIGATE_NAME]["zones"]["z1"]["coordinates"]

    for flip in (1, 0):  # flip on, then off again
        messages = [("ChangeIspSettings", {"flip": flip}),
                    ("ChangeSmartDetectSettings", smart(on_wire(DRAWN, flip, 0)))]
        if not isp_first:
            messages.reverse()
        receive(store, *messages[0])
        if sync_between:
            bridge.sync_once()  # half-updated for one sync interval at most
        receive(store, *messages[1])
        topics.clear()
        bridge.sync_once()
        assert zone() == DRAWN_FRIGATE
        # Corrected live when a sync saw the half-updated state, else nothing to write.
        assert topics == ([f"config/cameras/{FRIGATE_NAME}/zones"] if sync_between else [])
