"""Package check (B2): geometry, the two-look watcher, and the hook in the Frigate bridge."""
import json
from types import SimpleNamespace

import yaml

from Unifi import snapshot_crops
from Unifi.package_check import PackageWatcher, candidates, inside, iou, same_place, zone_of, zone_polygons
from Unifi.sim.smart_detect import SmartDetectSimulator
from Web.frigate_bridge import FrigateBridge

FULL = [0, 0, 1000, 0, 1000, 1000, 0, 1000]
PORCH = [500, 600, 1000, 600, 1000, 1000, 500, 1000]  # lower right quarter
PARCEL = [660, 790, 50, 60]                           # foot at (685, 850): on the porch
MAILBOX = [810, 350, 100, 140]                        # on the wall, outside the porch zone


class Settings(dict):
    def get(self, key, default=None):
        node = self
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node


def cam_settings(zones=None, package=True):
    s = Settings(device={"mac": "00:00:5E:00:53:01"}, frigate={"enabled": True},
                 streams={"stream0": {"go2rtcChannel": "SIM01", "width": 1920, "height": 1080},
                          "stream1": {"go2rtcChannel": "SIM01_sub", "width": 1280, "height": 720}},
                 lastReceived={"ChangeSmartDetectSettings": {
                     "enableSmartDetect": ["person", "package"],
                     "zones": zones if zones is not None else {
                         "1": {"coord": FULL, "objectTypes": ["person"]},
                         "2": {"coord": PORCH, "objectTypes": ["person", "package"]}}}})
    if package is not None:
        s["package"] = {"enabled": package}
    return s


def test_geometry():
    assert iou([0, 0, 10, 10], [0, 0, 10, 10]) == 1.0
    assert iou([0, 0, 10, 10], [20, 20, 5, 5]) == 0.0
    assert 0.3 < iou([0, 0, 10, 10], [5, 0, 10, 10]) < 0.34
    sq = [(0, 0), (10, 0), (10, 10), (0, 10)]
    assert inside((5, 5), sq) and not inside((15, 5), sq)
    polys = zone_polygons(cam_settings())
    assert list(polys) == [2]  # only the zone set to package
    assert zone_of(PARCEL, polys) == 2 and zone_of(MAILBOX, polys) is None


def test_candidates_filter():
    polys = zone_polygons(cam_settings())
    dets = [(0.6, PARCEL), (0.5, [662, 792, 48, 58]),  # same parcel twice -> one
            (0.9, MAILBOX),                          # outside the package zone
            (0.12, [700, 900, 200, 80]),             # doormat-like: under the threshold
            (0.7, [600, 700, 3, 3])]                 # speck
    assert candidates(dets, polys, known=[]) == [(0.6, PARCEL, 2)]
    assert candidates(dets, polys, known=[PARCEL]) == []


class FakeDetector:
    def __init__(self, looks):
        self.looks = list(looks)
        self.error = ""

    def detect(self, jpeg):
        return self.looks.pop(0) if self.looks else []


def watcher(looks, settings=None):
    reports = []
    w = PackageWatcher("cam", FakeDetector(looks), grab=lambda: b"\xff\xd8jpeg",
                       settings=lambda: settings if settings is not None else cam_settings(),
                       report=lambda box, score, zone, jpeg: reports.append((box, round(score, 2), zone)),
                       sleep=lambda s: None)
    return w, reports


def test_watcher_confirms_once_and_forgets_when_gone():
    w, reports = watcher([[(0.62, PARCEL)], [(0.58, [661, 791, 50, 60])],   # trigger 1: seen twice -> reported
                          [(0.6, PARCEL)],                                  # trigger 2: the same parcel -> nothing new
                          [],                                               # trigger 3: gone
                          [(0.4, PARCEL)], [(0.41, PARCEL)]])               # trigger 4: a new delivery, same place
    w.trigger(start_thread=False)
    assert reports == [([661, 791, 50, 60], 0.58, 2)]
    w.trigger(start_thread=False)
    assert len(reports) == 1 and w.stats["looks"] == 3
    w.trigger(start_thread=False)
    assert w.known == [] and w.stats["gone"] == 1
    w.trigger(start_thread=False)
    assert len(reports) == 2 and w.stats["reported"] == 2


def test_watcher_needs_two_looks_and_a_package_zone():
    w, reports = watcher([[(0.6, PARCEL)], []])  # carried away before the second look
    w.trigger(start_thread=False)
    assert reports == [] and w.last["result"].startswith("0 reported")
    w, reports = watcher([[(0.6, PARCEL)], [(0.6, PARCEL)]],
                         settings=cam_settings(zones={"1": {"coord": FULL, "objectTypes": ["person"]}}))
    w.trigger(start_thread=False)
    assert reports == [] and w.last["result"] == "no package zone" and w.stats["looks"] == 0


def test_package_message_carries_the_detected_box():
    sim = SmartDetectSimulator(wall_ms=lambda: 1_796_000_000_000, monotonic_ms=lambda: 0)
    p = sim.package_detected(confidence=58, zone=2, coord=PARCEL, tracker_id=41)
    assert p["descriptors"][0]["objectType"] == "package" and p["descriptors"][0]["coord"] == PARCEL
    assert p["descriptors"][0]["confidenceLevel"] == 58 and p["descriptors"][0]["zones"] == [2]
    snap = p["smartDetectSnapshots"][0]
    assert snap["coord"] == PARCEL and snap["trackerID"] == 41 and p["zonesStatus"] == {"2": {"level": 58, "status": "packageDetected"}}


class FakeWss:
    def __init__(self, settings):
        self.settings = settings
        self.sent = []
        self.motion = SimpleNamespace(active=False)
        self.smart = SmartDetectSimulator(wall_ms=lambda: 1_796_000_000_000, monotonic_ms=lambda: 0)

    def is_connected(self):
        return True

    def send_event(self, fn, payload):
        self.sent.append((fn, payload))


def ev(kind, label="person"):
    return {"type": kind, "after": {"id": "a", "camera": "ucp_00005e005301", "label": label, "box": [100, 100, 200, 400],
                                    "score": 0.8, "top_score": 0.8, "current_zones": ["z1", "z2"], "false_positive": False}}


def bridge(tmp_path, settings, looks):
    camdir = tmp_path / "cams"
    camdir.mkdir()
    (camdir / "00005E005301_Settings.json").write_text(json.dumps(settings))
    cfg = tmp_path / "config.yml"
    cfg.write_text(yaml.safe_dump({"mqtt": {"enabled": False}}))
    wss = FakeWss(settings)
    cm = SimpleNamespace(runtimes={"00005E005301_Settings.json": SimpleNamespace(wss_service=SimpleNamespace(_manager=wss))})
    fb = FrigateBridge(cm, camdir, frigate_config=cfg, restart=lambda: True, live_update=lambda t: True,
                       frigate_up=lambda: True, package_detector=FakeDetector(looks),
                       full_frame=lambda n: b"\xff\xd8frame", package_threads=False,
                       package_options={"sleep": lambda s: None})
    fb.sync_once()
    return fb, wss


def test_bridge_reports_a_parcel_after_a_person_leaves(tmp_path):
    fb, wss = bridge(tmp_path, cam_settings(), [[(0.6, PARCEL)], [(0.6, PARCEL)]])
    fb.handle({"topic": "events", "payload": json.dumps(ev("new"))})
    assert fb.package_watchers == {}  # only the end of a person event looks
    fb.handle({"topic": "events", "payload": json.dumps(ev("end"))})
    w = fb.package_watchers["ucp_00005e005301"]
    pkg = [p for fn, p in wss.sent if p.get("edgeType") == "packageDetected"]
    assert len(pkg) == 1 and pkg[0]["smartDetectSnapshots"][0]["coord"] == PARCEL and w.stats["reported"] == 1
    store = snapshot_crops.find("00:00:5E:00:53:01")
    assert store.lookup(pkg[0]["smartDetectSnapshots"][0]["smartDetectSnapshot"])[0] == b"\xff\xd8frame"
    assert store.lookup(pkg[0]["smartDetectSnapshotFullFoV"]) == (b"\xff\xd8frame", None)
    assert fb.status()["cameras"]["00005E005301_Settings.json"]["package"]["reported"] == 1


def test_bridge_ignores_cameras_without_package_and_other_labels(tmp_path):
    fb, wss = bridge(tmp_path, cam_settings(package=False), [[(0.6, PARCEL)], [(0.6, PARCEL)]])
    fb.handle({"topic": "events", "payload": json.dumps(ev("new"))})
    fb.handle({"topic": "events", "payload": json.dumps(ev("end"))})
    assert fb.package_watchers == {}
    fb2_settings = cam_settings()
    (tmp_path / "b").mkdir()
    fb2, wss2 = bridge(tmp_path / "b", fb2_settings, [])
    fb2.handle({"topic": "events", "payload": json.dumps(ev("end", label="car"))})
    assert fb2.package_watchers == {}


def test_a_box_around_the_parcel_is_the_same_place():
    # Live 2026-12-01 (delivery-hold): the parcel 0.44 and a larger box around it 0.34 were two reports.
    parcel, around = [666, 792, 47, 63], [672, 804, 140, 195]
    assert iou(parcel, around) < 0.4 and same_place(parcel, around)
    polys = {1: [(0, 0), (1000, 0), (1000, 1000), (0, 1000)]}
    assert candidates([(0.44, parcel), (0.34, around)], polys, known=[]) == [(0.44, parcel, 1)]
    assert candidates([(0.34, around)], polys, known=[parcel]) == []
    assert not same_place([100, 100, 50, 50], [300, 300, 50, 50])
