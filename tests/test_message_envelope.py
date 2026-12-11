import json

from Unifi.wss_manager import CameraMessage, ControllerMessage


def test_envelope_has_response_expected():
    """Protect 7.x DS rejects camera messages without responseExpected (ds.log: missing field)."""
    raw = json.loads(CameraMessage(function_name="EventSmartMotion", message_id=1, in_response_to=0, payload={}).to_json())
    assert raw["responseExpected"] is False
    assert {"from", "to", "functionName", "messageId", "inResponseTo", "payload", "responseExpected"} <= set(raw)


def test_replies_have_response_expected():
    incoming = ControllerMessage.from_json(json.dumps({
        "from": "UniFiVideo", "to": "ubnt_avclient", "functionName": "GetRequest",
        "messageId": 7, "inResponseTo": 0, "responseExpected": True, "payload": {},
    }))
    raw = json.loads(CameraMessage.reply_to(incoming, 3, {"ok": True}).to_json())
    assert raw["inResponseTo"] == 7 and raw["responseExpected"] is False


def test_envelope_timestamp_iso_by_default(monkeypatch):
    """DS requires timeStamp; ISO 8601 UTC with milliseconds was accepted by Protect 7.3.74 DS."""
    import re

    monkeypatch.delenv("WSS_TIMESTAMP_FORMAT", raising=False)
    raw = json.loads(CameraMessage(function_name="X", message_id=1, in_response_to=0, payload={}).to_json())
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", raw["timeStamp"])


def test_envelope_timestamp_formats(monkeypatch):
    monkeypatch.setenv("WSS_TIMESTAMP_FORMAT", "ms")
    raw = json.loads(CameraMessage(function_name="X", message_id=1, in_response_to=0, payload={}).to_json())
    assert isinstance(raw["timeStamp"], int)
    monkeypatch.setenv("WSS_TIMESTAMP_FORMAT", "none")
    raw = json.loads(CameraMessage(function_name="X", message_id=1, in_response_to=0, payload={}).to_json())
    assert "timeStamp" not in raw
