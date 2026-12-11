"""Smart-detect thumbnails around the object (Unifi/snapshot_crops.py): crop math, filing by the
snapshot names of the leave payload, the Frigate side (frame grab at the best moment) and the
camera's GetRequest answer."""
import asyncio
import io
import json
import logging
from types import SimpleNamespace

import pytest
from PIL import Image

from Unifi import snapshot_crops as SC
from Unifi.frigate_events import FrigateDetectionTranslator
from Unifi.wss_manager import ControllerMessage, SnapshotHandlers
from Web.frigate_bridge import FrigateBridge

MAC = "00:00:5E:00:53:02"
RED, BLUE = (220, 20, 20), (20, 20, 220)


@pytest.fixture(autouse=True)
def _fresh_registry():
    SC._registry.clear()
    yield
    SC._registry.clear()


def frame(w=1280, h=720, box=None):
    """A blue frame with the object (red) at pixel box [x1, y1, x2, y2]."""
    img = Image.new("RGB", (w, h), BLUE)
    if box:
        img.paste(RED, tuple(box))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=95)
    return out.getvalue()


def pixel(jpeg, xy):
    with Image.open(io.BytesIO(jpeg)) as img:
        return img.convert("RGB").getpixel(xy)


def is_red(p):
    return p[0] > 150 and p[2] < 100


# --- crop math -----------------------------------------------------------------------------------

def test_framing_rect_matches_the_leave_payload_formula():
    # person box 100x200 (0..1000) at 400,300: frame 2.15 x the height, 9:16 in 0..1000 units
    assert SC.framing_rect([400, 300, 100, 200]) == [330, 185, 241, 430]
    assert SC.framing_rect([0, 0, 50, 900]) == [0, 0, 562, 1000]  # clamped at the frame edges
    assert SC.framing_rect([980, 950, 20, 50]) == [940, 893, 60, 107]


def test_framing_rect_crop_is_square_in_pixels_on_16_9():
    left, top, right, bottom = SC.crop_box([330, 185, 241, 430], 1920, 1080, 360, 360)
    assert abs((right - left) - (bottom - top)) <= 1  # 360x360 without stretching
    assert (left, top, right, bottom) == (633, 200, 1097, 664)
    assert left <= 768 and top <= 324 and right >= 960 and bottom >= 540  # the object box is inside


def test_crop_box_stays_inside_the_frame():
    # object at the right edge: shifted left, full height
    assert SC.crop_box([900, 0, 100, 1000], 1280, 720, 360, 360) == (560, 0, 1280, 720)
    # object at the top-left corner
    assert SC.crop_box([0, 0, 50, 100], 1280, 720, 360, 360)[:2] == (0, 0)
    # wider than the frame allows at 1:1: shrunk to the frame height, still square
    l, t, r, b = SC.crop_box([0, 0, 1000, 1000], 1280, 720, 360, 360)
    assert (r - l, b - t) == (720, 720) and l == 280


def test_crop_box_full_view():
    assert SC.crop_box(None, 1280, 720, 640, 360) == (0, 0, 1280, 720)
    assert SC.crop_box(None, 640, 480, 640, 360) == (0, 60, 640, 420)  # 4:3 source: centre band
    assert SC.crop_box(None, 1280, 720, 360, 360) == (280, 0, 1000, 720)


def test_crop_jpeg_size_and_content():
    # object at pixels 768..960 x 216..648 of a 1920x1080 frame = 0..1000 [400, 200, 100, 400]
    jpeg = frame(1920, 1080, (768, 216, 960, 648))
    out = SC.crop_jpeg(jpeg, SC.framing_rect([400, 200, 100, 400]), 360, 360)
    with Image.open(io.BytesIO(out)) as img:
        assert img.size == (360, 360)
    assert is_red(pixel(out, (180, 180)))  # the object is in the middle of the thumbnail
    assert not is_red(pixel(out, (5, 5)))
    # an object near the left edge: the crop shifts to keep it (a centre crop would miss it)
    jpeg = frame(1920, 1080, (96, 108, 288, 540))  # [50, 100, 100, 400]
    out = SC.crop_jpeg(jpeg, SC.framing_rect([50, 100, 100, 400]), 360, 360)
    assert is_red(pixel(out, (75, 125))) and not is_red(pixel(out, (300, 125)))
    assert not is_red(pixel(SC.crop_jpeg(jpeg, None, 360, 360), (180, 180)))


# --- filing and lookup by name -------------------------------------------------------------------

def test_file_leave_and_lookup_by_snapshot_name():
    now = [100.0]
    store = SC.SnapshotCrops(clock=lambda: now[0])
    a, b = frame(box=(0, 0, 10, 10)), frame(box=(20, 20, 30, 30))
    store.put_frame(1, a, [100, 100, 100, 500])
    store.put_frame(2, b, [600, 200, 50, 100])
    snaps = [{"trackerID": 1, "smartDetectSnapshot": "smartdetectsnap_zone_11700000000100.jpg"},
             {"trackerID": 2, "smartDetectSnapshot": "smartdetectsnap_zone_21700000000200.jpg"},
             {"trackerID": 3, "smartDetectSnapshot": "smartdetectsnap_zone_31700000000300.jpg"}]  # never grabbed
    assert store.file_leave(snaps, "smartdetectsnap_zone_00000001_fullfov.jpg", 1) == 3
    assert store.lookup("smartdetectsnap_zone_11700000000100.jpg") == (a, SC.framing_rect([100, 100, 100, 500]))
    assert store.lookup("smartdetectsnap_zone_21700000000200.jpg") == (b, SC.framing_rect([600, 200, 50, 100]))
    assert store.lookup("smartdetectsnap_zone_00000001_fullfov.jpg") == (a, None)
    assert store.lookup("smartdetectsnap_zone_31700000000300.jpg") is None
    assert store.lookup("") is None and store.lookup("other.jpg") is None
    assert not store.has_frame(1)  # filed frames leave the per-object table
    with Image.open(io.BytesIO(store.render("smartdetectsnap_zone_00000001_fullfov.jpg", 640, 360))) as img:
        assert img.size == (640, 360)
    now[0] += SC.FILE_TTL_S + 1
    assert store.lookup("smartdetectsnap_zone_11700000000100.jpg") is None  # Protect asks within seconds


def test_registry_by_mac():
    store = SC.for_camera("00:00:5e:00:53:02")
    assert SC.find("00005E005302") is store and SC.find(MAC) is store and SC.find("00:00:5E:00:53:FF") is None


# --- Frigate side: grab at the best moment, file at leave ----------------------------------------

def _settings():
    return {"name": "Driveway", "device": {"mac": MAC}, "frigate": {"enabled": True},
            "streams": {"stream1": {"go2rtcChannel": "PTZ_sub", "width": 1280, "height": 720}}}


def _ev(kind, box, score, fid="a"):
    return {"topic": "events", "payload": json.dumps({"type": kind, "after": {
        "id": fid, "camera": "ucp_00005e005302", "label": "person", "box": list(box), "score": score,
        "top_score": score, "current_zones": [], "false_positive": False}})}


class _Inline:
    def submit(self, fn, *args):
        fn(*args)


class _Wss:
    def __init__(self):
        self.sent = []
        self.smart = SimpleNamespace(_next_event_id=iter(range(1, 100)).__next__,
                                     _clock=iter([{"clockMonotonic": n, "clockStream": n, "clockStreamRate": 1000,
                                                   "clockWall": 1_800_000_000_000 + n} for n in range(100)]).__next__)

    def is_connected(self):
        return True

    def send_event(self, fn, payload):
        self.sent.append(payload)


def _bridge(tmp_path, grabs):
    camdir = tmp_path / "cams"
    camdir.mkdir()
    (camdir / "00005E005302_Settings.json").write_text(json.dumps(_settings()))
    wss = _Wss()
    cm = SimpleNamespace(runtimes={"00005E005302_Settings.json": SimpleNamespace(wss_service=SimpleNamespace(_manager=wss))})
    fb = FrigateBridge(cm, camdir, frigate_config=tmp_path / "config.yml", restart=lambda: True,
                       live_update=lambda t: True, frigate_up=lambda: False, model_file=tmp_path / "none.onnx",
                       frame_grab=lambda cam: grabs.append(cam) or frame(box=(400, 100, 560, 600)),
                       grab_executor=_Inline())
    fb.desired()
    return fb, wss


def test_bridge_grabs_at_the_best_moment_and_files_the_leave_names(tmp_path, monkeypatch):
    import Web.frigate_bridge as FB
    t = [1000.0]
    monkeypatch.setattr(FB.time, "monotonic", lambda: t[0])
    grabs = []
    fb, wss = _bridge(tmp_path, grabs)
    box = (400, 100, 560, 600)
    fb.handle(_ev("new", box, 0.6))
    assert grabs == ["ucp_00005e005302"]
    t[0] += 0.2
    fb.handle(_ev("update", box, 0.7))  # better, but within 0.5 s of the last grab: no new grab
    t[0] += 0.5
    fb.handle(_ev("update", box, 0.65))  # not better: no grab
    fb.handle(_ev("update", box, 0.9))  # better and 0.7 s later: grab
    assert len(grabs) == 2
    fb.handle(_ev("end", box, 0.9))
    leave = wss.sent[-1]
    assert leave["edgeType"] == "leave" and fb.status()["thumbnails"] == {"grabbed": 2, "failed": 0, "filed": 2}
    store = SC.find(MAC)
    name = leave["smartDetectSnapshots"][0]["smartDetectSnapshot"]
    jpeg, rect = store.lookup(name)
    assert rect == leave["smartDetectSnapshots"][0]["framingRect"]
    assert store.lookup(leave["smartDetectSnapshotFullFoV"])[1] is None
    out = store.render(name, 360, 360)
    assert is_red(pixel(out, (180, 180)))


def test_failed_grab_files_nothing(tmp_path):
    fb, wss = _bridge(tmp_path, [])
    fb.frame_grab = lambda cam: None
    fb.handle(_ev("new", (0, 0, 100, 100), 0.8))
    fb.handle(_ev("end", (0, 0, 100, 100), 0.8))
    leave = wss.sent[-1]
    assert fb.status()["thumbnails"] == {"grabbed": 0, "failed": 1, "filed": 0}
    assert SC.find(MAC).lookup(leave["smartDetectSnapshots"][0]["smartDetectSnapshot"]) is None


def test_translator_reports_best_moments():
    seen = []
    t = FrigateDetectionTranslator(1280, 720, require_zone=False, on_best=lambda tid, coord: seen.append((tid, coord)))
    after = {"id": "a", "label": "person", "box": [128, 72, 256, 432], "current_zones": [], "false_positive": False}
    t.on_event({"type": "new", "after": {**after, "score": 0.5}})
    t.on_event({"type": "update", "after": {**after, "score": 0.4}})
    t.on_event({"type": "update", "after": {**after, "score": 0.8, "box": [0, 0, 128, 72]}})
    assert seen == [(1, [100, 100, 100, 500]), (1, [0, 0, 100, 100])]


# --- the camera's GetRequest ---------------------------------------------------------------------

class _Driver:
    async def get_snapshot_jpeg(self, timeout_s=5):
        return frame(1920, 1080)  # live frame: no object


def _handler():
    h = SnapshotHandlers.__new__(SnapshotHandlers)
    h.driver = _Driver()
    h.settings = {"device.mac": MAC}
    h.log = logging.getLogger("test")
    h.protocol = SimpleNamespace(config=SimpleNamespace(snapshot_debug=False))
    h.uploads = []

    async def fake_upload(ws, msg, jpeg, uri, timeout_s, quality=None, dims=(None, None)):
        h.uploads.append((jpeg, dims))

    h._upload_snapshot_and_ack = fake_upload
    return h


def _get(what, filename):
    return ControllerMessage.from_json(json.dumps({
        "from": "UniFiVideo", "to": "ubnt_avclient", "functionName": "GetRequest", "messageId": 1,
        "inResponseTo": 0, "responseExpected": True,
        "payload": {"filename": filename, "quality": "medium", "timeoutMs": 60000,
                    "uri": "https://192.0.2.1:6666/internal/camera-upload/tok", "what": what}}))


def test_get_request_serves_the_filed_crop_and_falls_back():
    store = SC.for_camera(MAC)
    store.put_frame(5, frame(1280, 720, (128, 72, 256, 432)), [100, 100, 100, 500])
    store.file_leave([{"trackerID": 5, "smartDetectSnapshot": "smartdetectsnap_zone_51800000000001.jpg"}],
                     "smartdetectsnap_zone_00000005_fullfov.jpg", 5)
    h = _handler()
    asyncio.run(h.on_get_request(None, _get("smartDetectZoneSnapshot", "smartdetectsnap_zone_51800000000001.jpg")))
    asyncio.run(h.on_get_request(None, _get("smartDetectZoneSnapshotFullFoV", "smartdetectsnap_zone_00000005_fullfov.jpg")))
    asyncio.run(h.on_get_request(None, _get("smartDetectZoneSnapshot", "smartdetectsnap_zone_91800000000009.jpg")))  # simulated
    (crop, d1), (full, d2), (centre, d3) = h.uploads
    assert (d1, d2, d3) == ((360, 360), (640, 360), (360, 360))
    assert is_red(pixel(crop, (96, 126)))  # around the object (left part of the frame)
    assert is_red(pixel(full, (120, 120)))  # full view of the best frame (object at 10-20 %, 10-60 %)
    assert not is_red(pixel(centre, (180, 180)))  # fallback: centre crop of the live frame
