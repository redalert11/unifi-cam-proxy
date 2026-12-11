import asyncio
import json
import logging

import pytest

from Unifi.sim.day_night import DayNightSimulator
from Unifi.wss_manager import ControllerMessage, DayNightHandlers


def test_scene_and_lux():
    dn = DayNightSimulator()
    assert dn.illuminance() == {"illuminance": 400}
    assert dn.set_scene("night") == {"scene": "NIGHT"}
    assert dn.illuminance() == {"illuminance": 2}
    dn.set_scene("DAY", lux=1234)
    assert dn.illuminance() == {"illuminance": 1234}
    with pytest.raises(ValueError):
        dn.set_scene("dusk")


def test_ir_zones_match_protect_schema():
    dn = DayNightSimulator()
    s = dn.ir_zone_settings()
    assert set(s) == {"mode", "irZone1", "irZone2", "irZone3", "irZone4"}
    dn.turn_on_optimize_ir({"enable": 1, "enableMode": "manual"})
    out = dn.set_ir_zones({"irZone1": 10, "irZone2": 120, "irZone3": 30, "irZone4": 40})
    assert out == {"mode": "manual", "irZone1": 10, "irZone2": 100, "irZone3": 30, "irZone4": 40}


class _Proto:
    def __init__(self):
        self.day_night = DayNightSimulator()
        self.sent = []
        self._n = 0

    def build_reply(self, in_msg, payload):
        from Unifi.wss_manager import CameraMessage

        self._n += 1
        return CameraMessage.reply_to(in_msg, self._n, payload)

    async def send(self, ws, msg):
        self.sent.append(json.loads(msg.to_json()))


def _msg(fn, payload=None):
    return ControllerMessage.from_json(json.dumps({
        "from": "UniFiVideo", "to": "ubnt_avclient", "functionName": fn, "messageId": 7,
        "inResponseTo": 0, "responseExpected": True, "payload": payload or {},
    }))


def test_get_illuminance_reply():
    h = DayNightHandlers.__new__(DayNightHandlers)
    h.protocol = _Proto()
    h.log = logging.getLogger("t")
    h._device_id = lambda: "X"
    h._persist_incoming_payload = lambda *a: None
    h.protocol.day_night.set_scene("NIGHT")
    asyncio.run(h.on_get_illuminance(None, _msg("GetIlluminance")))
    (reply,) = h.protocol.sent
    assert reply["inResponseTo"] == 7 and reply["payload"]["illuminance"] == 2 and reply["payload"]["statusCode"] == 0
