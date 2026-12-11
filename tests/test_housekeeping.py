import asyncio
import json
import logging

from Unifi.wss_manager import DEFAULT_CHANGE_ISP_PAYLOAD, CameraMessage, ControllerMessage, WssProtocol


class _Settings(dict):
    def update(self, mapping=None, **kw):  # dotted keys like SettingsManager
        for key, value in (mapping or {}).items():
            node = self
            parts = key.split(".")
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            node[parts[-1]] = value

    def get(self, key, default=None):
        node = self
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def update_path(self, key, value):
        node = self
        parts = key.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value


class _Ws:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def _protocol():
    p = WssProtocol.__new__(WssProtocol)
    p.settings = _Settings({"device": {"mac": "00:00:5E:00:53:01"}})
    p.driver = None
    p.log = logging.getLogger("t")
    p.tcp_in_log = p.tcp_out_log = None
    p._msg_id = 0
    p._raw_dump_fp = None
    p._raw_dump_path = None

    class _Filter:
        def log(self, *a):
            pass

    class _Capture:
        def maybe_record(self, *a):
            pass

    p.log_filter = _Filter()
    p.capture = _Capture()
    from Unifi.sim.day_night import DayNightSimulator
    from Unifi.wss_manager import build_handler_registry

    p.day_night = DayNightSimulator()
    p.handlers = build_handler_registry(p.settings, None, p.log, p)
    return p


def _raw(fn, payload=None, expect=True, mid=41):
    return json.dumps({"from": "UniFiVideo", "to": "ubnt_avclient", "functionName": fn, "messageId": mid,
                       "inResponseTo": 0, "responseExpected": expect, "payload": payload or {}})


def test_settings_protect_pushes_are_acknowledged():
    p, ws = _protocol(), _Ws()
    for fn in ("ChangeSmartDetectSettings", "ChangeSmartMotionSettings", "SmartMotionTest"):
        asyncio.run(p.handle_rx(ws, _raw(fn, {"objectTypes": ["person"]})))
    assert [m["functionName"] for m in ws.sent] == ["ChangeSmartDetectSettings", "ChangeSmartMotionSettings", "SmartMotionTest"]
    assert all(m["payload"]["statusCode"] == 0 and m["inResponseTo"] == 41 for m in ws.sent)
    # stored as a snapshot only, not merged into the top-level settings
    assert p.settings.get("lastReceived.ChangeSmartDetectSettings") == {"objectTypes": ["person"]}
    assert "objectTypes" not in p.settings


def test_unknown_request_gets_ok_instead_of_timeout():
    p, ws = _protocol(), _Ws()
    asyncio.run(p.handle_rx(ws, _raw("SomethingNew")))
    (reply,) = ws.sent
    assert reply["functionName"] == "SomethingNew" and reply["payload"]["statusCode"] == 0
    asyncio.run(p.handle_rx(ws, _raw("SomethingElse", expect=False)))
    assert len(ws.sent) == 1  # no reply when none is expected


def test_reset_isp_returns_defaults():
    p, ws = _protocol(), _Ws()
    asyncio.run(p.handle_rx(ws, _raw("ResetIspSettings")))
    (reply,) = ws.sent
    assert reply["payload"]["brightness"] == DEFAULT_CHANGE_ISP_PAYLOAD["brightness"]
