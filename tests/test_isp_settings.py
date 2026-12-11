import asyncio
import json
import logging

from Unifi.drivers.stream_driver import StreamDriver
from Unifi.wss_manager import DEFAULT_CHANGE_ISP_PAYLOAD, ControllerMessage, SettingsHandlers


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
        self.sent = []
        self._n = 0

    def build_reply(self, in_msg, payload):
        from Unifi.wss_manager import CameraMessage

        self._n += 1
        return CameraMessage.reply_to(in_msg, self._n, payload)

    async def send(self, ws, msg):
        self.sent.append(json.loads(msg.to_json()))


def _handler():
    h = SettingsHandlers.__new__(SettingsHandlers)
    h.settings = _Settings()
    h.driver = StreamDriver.__new__(StreamDriver)
    h.log = logging.getLogger("test")
    h.protocol = _Proto()
    h.persisted = []
    h._persist_incoming_payload = lambda fn, p: h.persisted.append((fn, p))
    h._device_id = lambda: "00:00:5E:00:53:01"
    return h


def _msg(payload):
    return ControllerMessage.from_json(json.dumps({
        "from": "UniFiVideo", "to": "ubnt_avclient", "functionName": "ChangeIspSettings", "messageId": 11247,
        "inResponseTo": 0, "responseExpected": True, "payload": payload,
    }))


def test_stream_driver_has_apply_isp_settings():
    """Regression: the stream driver refactor dropped it; Protect got statusCode 1 for every change."""
    assert asyncio.run(StreamDriver.__new__(StreamDriver).apply_isp_settings({"brightness": 70})) == {}


def test_change_isp_settings_ok_and_echoes_merged_settings():
    h = _handler()
    asyncio.run(h.on_change_isp_settings(None, _msg({"brightness": 70, "irLedMode": "off"})))
    (reply,) = h.protocol.sent
    p = reply["payload"]
    assert p["statusCode"] == 0 and p["status"] == "ok"
    assert p["brightness"] == 70 and p["irLedMode"] == "off"
    assert p["contrast"] == DEFAULT_CHANGE_ISP_PAYLOAD["contrast"]  # rest of the settings echoed
    assert h.persisted[-1][1]["brightness"] == 70
