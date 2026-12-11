import asyncio
import io
import json
import logging

from PIL import Image

from Unifi.wss_manager import ControllerMessage, SnapshotHandlers


def _jpeg(w, h):
    out = io.BytesIO()
    Image.new("RGB", (w, h), (200, 30, 30)).save(out, format="JPEG")
    return out.getvalue()


class _Driver:
    async def get_snapshot_jpeg(self, timeout_s=5):
        return _jpeg(1920, 1080)


class _Config:
    snapshot_debug = False


class _Proto:
    config = _Config()


def _handler():
    h = SnapshotHandlers.__new__(SnapshotHandlers)
    h.driver = _Driver()
    h.log = logging.getLogger("test")
    h.protocol = _Proto()
    h.uploads = []

    async def fake_upload(ws, msg, jpeg, uri, timeout_s, quality=None, dims=(None, None)):
        h.uploads.append((uri, Image.open(io.BytesIO(jpeg)).size, dims))

    h._upload_snapshot_and_ack = fake_upload
    return h


def _msg(what, uri="https://192.0.2.1:6666/internal/camera-upload/tok"):
    return ControllerMessage.from_json(json.dumps({
        "from": "UniFiVideo", "to": "ubnt_avclient", "functionName": "GetRequest", "messageId": 100023,
        "inResponseTo": 0, "responseExpected": True,
        "payload": {"filename": "", "quality": "medium", "timeoutMs": 60000, "uri": uri, "what": what},
    }))


def test_motion_snapshot_fullfov_is_uploaded_at_640x360():
    h = _handler()
    asyncio.run(h.on_get_request(None, _msg("motionSnapshotFullFoV")))
    assert h.uploads == [("https://192.0.2.1:6666/internal/camera-upload/tok", (640, 360), (640, 360))]


def test_motion_snapshot_is_square_crop_360():
    h = _handler()
    asyncio.run(h.on_get_request(None, _msg("motionSnapshot")))
    assert h.uploads[0][1] == (360, 360)


def test_plain_snapshot_uses_quality():
    h = _handler()
    asyncio.run(h.on_get_request(None, _msg("snapshot", uri="https://192.0.2.1:7444/x")))
    assert h.uploads[0][1] == (640, 360)


def test_smart_detect_zone_snapshots():
    h = _handler()
    asyncio.run(h.on_get_request(None, _msg("smartDetectZoneSnapshotFullFoV")))
    asyncio.run(h.on_get_request(None, _msg("smartDetectZoneSnapshot")))
    assert [u[1] for u in h.uploads] == [(640, 360), (360, 360)]
