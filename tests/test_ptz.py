"""PTZ: Protect 7.3.74 commands mapped onto a pan/tilt backend (docs/ptz.md)."""
import asyncio
import json
import logging

import pytest

from Unifi.drivers.ptz_controller import (
    STEPS_MAX,
    STEPS_MID,
    PtzController,
    PtzMapping,
    onvif_to_steps,
    steps_to_onvif,
)
from Unifi.wss_manager import ControllerMessage, PtzHandlers


class FakeClient:
    def __init__(self, pos=(-0.131319, -0.571451)):
        self.calls = []
        self.pos = pos

    def status(self):
        return self.pos, "UNKNOWN"

    def __getattr__(self, name):
        return lambda *a: self.calls.append((name, a))


def test_steps_round_trip_lands_on_the_same_position():
    for v in (-1.0, -0.571451, -0.131319, 0.0, 0.42, 1.0):
        assert abs(steps_to_onvif(onvif_to_steps(v)) - v) < 1 / STEPS_MID
    assert onvif_to_steps(-1) == 0 and onvif_to_steps(0) == STEPS_MID and onvif_to_steps(1) == STEPS_MAX


def test_features_make_protect_see_a_pan_tilt_camera():
    f = PtzMapping({}).features()
    assert f["ptz"] is True and f["opticalZoom"] is False
    assert f["zoom"]["steps"]["max"] > 0  # Protect divides by it
    for axis in ("pan", "tilt", "zoom", "focus"):
        assert set(f[axis]) >= {"steps", "degrees"}


def test_continuous_scaling_and_signs():
    m = PtzMapping({"contPanSign": -1, "contTiltSign": 1})
    assert m.continuous(500, -1000) == (-0.5, -1.0)


def test_center_moves_toward_the_clicked_point():
    m = PtzMapping({"fovH": 90, "fovV": 52, "panDegrees": 360, "tiltDegrees": 114, "relPanSign": 1, "relTiltSign": 1})
    assert m.center(500, 500) == (0.0, 0.0)
    dp, dt = m.center(1000, 0)  # top-right corner
    assert dp == pytest.approx(45 / 180) and dt == pytest.approx(26 / 57)


def test_position_reply_shape():
    r = PtzMapping({}).position(0.0, 0.0)
    assert r["steps"] == {"pan": STEPS_MID, "tilt": STEPS_MID, "zoom": 0, "focus": 0}
    assert set(r["degree"]) == {"pan", "tilt", "zoom"}


def _run_ctrl(coro_fn):
    return asyncio.run(coro_fn())


def test_controller_continuous_stop_and_preset_goto():
    client = FakeClient()
    ctrl = PtzController({"contPanSign": -1}, logging.getLogger("t"), client=client)

    async def go():
        await ctrl.continuous(1000, 0)
        await ctrl.continuous(0, 0)  # 0,0,0 = stop
        pos = await ctrl.current_position()
        ctrl.config_presets([{"index": -1, "name": "HomeView", **{"pan": pos["steps"]["pan"], "tilt": pos["steps"]["tilt"], "zoom": 0}}])
        assert await ctrl.goto_preset(-1) is True
        assert await ctrl.goto_preset(7) is False  # never configured

    _run_ctrl(go)
    names = [c[0] for c in client.calls]
    assert names == ["continuous_move", "stop", "absolute_move"]
    assert client.calls[0][1] == (-1.0, 0.0)
    pan, tilt = client.calls[2][1]
    assert pan == pytest.approx(-0.131319, abs=1e-3) and tilt == pytest.approx(-0.571451, abs=1e-3)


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
        self.sent, self._n, self.ptz = [], 0, None

    def build_reply(self, in_msg, payload):
        from Unifi.wss_manager import CameraMessage

        self._n += 1
        return CameraMessage.reply_to(in_msg, self._n, payload)

    async def send(self, ws, msg):
        self.sent.append(json.loads(msg.to_json()))


def _msg(fn, payload, expects=True):
    return ControllerMessage.from_json(json.dumps({
        "from": "UniFiVideo", "to": "ubnt_avclient", "functionName": fn, "messageId": 9,
        "inResponseTo": 0, "responseExpected": expects, "payload": payload,
    }))


def _handlers(with_backend=True):
    settings = _Settings({"device": {"mac": "00:00:5E:00:53:02"}})
    proto = _Proto()
    h = PtzHandlers(settings, None, logging.getLogger("t"), proto)
    if with_backend:
        proto.ptz = PtzController({}, logging.getLogger("t"), client=FakeClient())
    return h, proto


def test_get_current_position_reply():
    h, proto = _handlers()
    asyncio.run(h.on_get_current_position(None, _msg("GetCurrentPosition", {"inDegree": True, "inSteps": True})))
    p = proto.sent[-1]["payload"]
    assert p["statusCode"] == 0 and set(p["steps"]) == {"pan", "tilt", "zoom", "focus"} and "degree" in p


def test_preset_config_then_go_moves_camera():
    h, proto = _handlers()
    asyncio.run(h.on_preset(None, _msg("Preset", {"action": "config", "items": [{"index": 3, "name": "Door", "pan": 6000, "tilt": 4095, "zoom": 0}]})))
    asyncio.run(h.on_preset(None, _msg("Preset", {"action": "go", "index": 3, "speed": 1000}, expects=False)))
    assert proto.ptz.client.calls[-1][0] == "absolute_move"
    assert proto.sent[0]["payload"]["statusCode"] == 0  # config expects a reply


def test_commands_without_backend_are_acknowledged():
    h, proto = _handlers(with_backend=False)
    asyncio.run(h.on_continuous_move(None, _msg("ContinuousMove", {"x": 100, "y": 0, "z": 0})))
    asyncio.run(h.on_ack_only(None, _msg("EnablePtzControl", {"uri": "wss://192.0.2.1/camera/1.0/ws"})))
    assert [m["payload"]["statusCode"] for m in proto.sent] == [0, 0]


def test_defaults_are_the_tapo_c210_calibration():
    """Calibrated with the owner in Protect: Center pan reversed, tilt as-is."""
    m = PtzMapping({})
    dp, dt = m.center(1000, 0)  # click top-right
    assert dp < 0 and dt > 0
