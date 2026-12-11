"""Package detection on the main lens: features, zones, the "packageDetected" message, the sim API."""
import logging
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import Web.app as webapp
from Unifi.package_detect import package_enabled, package_features, package_zones
from Unifi.sim.smart_detect import SmartDetectSimulator
from Unifi.wss_manager import SnapshotHandlers, WssManager, WssProtocol


class Settings(dict):
    def get(self, key, default=None):
        node = self
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node


def cam(package=None, zones=None):
    s = Settings(device={"mac": "00:00:5E:00:53:E1", "features": {"smartDetect": ["person", "vehicle", "animal"]}})
    if package is not None:
        s["package"] = {"enabled": package}
    if zones is not None:
        s["lastReceived"] = {"ChangeSmartDetectSettings": {"zones": zones}}
    return s


def test_features_declare_package_on_the_main_lens_only():
    out = package_features({"smartDetect": ["person"], "mic": True})
    assert out["smartDetect"] == ["person", "package", "packageMaincam"]
    assert "packageCamera" not in out  # no second lens is claimed
    assert package_features(out)["smartDetect"] == out["smartDetect"]  # idempotent


def test_camera_features_add_package_only_when_enabled():
    p = WssProtocol.__new__(WssProtocol)
    p.settings = cam()
    assert "package" not in p._camera_features()["smartDetect"]
    p.settings = cam(package=False)
    assert "packageMaincam" not in p._camera_features()["smartDetect"]
    p.settings = cam(package=True)
    sd = p._camera_features()["smartDetect"]
    assert "package" in sd and "packageMaincam" in sd and "person" in sd


def test_enabled_flag_and_package_zones():
    assert not package_enabled(cam())
    assert package_enabled(cam(package=True))
    zones = {"1": {"objectTypes": ["person"]}, "3": {"objectTypes": ["person", "package"]},
             "2": {"objectTypes": ["package"]}, "x": {"objectTypes": ["package"]}}
    assert package_zones(cam(zones=zones)) == [2, 3]
    assert package_zones(cam()) == []


def test_package_detected_message():
    sim = SmartDetectSimulator(wall_ms=lambda: 1_795_810_000_000, monotonic_ms=lambda: 5000)
    p = sim.package_detected(confidence=77, zone=3)
    assert p["edgeType"] == "packageDetected" and p["objectTypes"] == ["package"]
    assert p["clockWall"] == 1_795_810_000_000 and p["eventId"] == 1
    assert p["zonesStatus"] == {"3": {"level": 77, "status": "packageDetected"}}
    snap = p["smartDetectSnapshots"][0]
    assert snap["smartDetectSnapshotType"] == "package" and snap["confidenceLevel"] == 77
    assert snap["smartDetectSnapshot"].startswith("smartdetectsnap_package_")
    assert p["smartDetectSnapshotFullFoV"].endswith("_fullfov.jpg")
    assert p["trackerIDAttrMap"][str(snap["trackerID"])] == {"objectType": "package", "zone": [3]}
    # Shares the camera's event id counter with the other smart-detect messages.
    assert sim.enter("person")["eventId"] == 2
    with pytest.raises(ValueError):
        sim.package_detected(confidence=0)


def _manager(settings):
    m = WssManager.__new__(WssManager)
    m.settings, m.smart, m.log, m.sent = settings, SmartDetectSimulator(), logging.getLogger("t"), []
    m.send_event = lambda fn, payload: m.sent.append((fn, payload))
    return m


def test_simulate_package_uses_the_package_zone_and_refuses_when_off():
    m = _manager(cam(package=True, zones={"1": {"objectTypes": ["person"]}, "4": {"objectTypes": ["package"]}}))
    p = m.simulate_package(80)
    assert m.sent == [("EventSmartDetect", p)] and list(p["zonesStatus"]) == ["4"]
    assert list(m.simulate_package(80, zone=2)["zonesStatus"]) == ["2"]
    assert list(_manager(cam(package=True)).simulate_package()["zonesStatus"]) == ["1"]
    with pytest.raises(ValueError):
        _manager(cam(package=False)).simulate_package()


def test_package_snapshot_names_are_answered():
    assert SnapshotHandlers.IMAGE_REQUEST_DIMS["motionSnapshotPackage"] == (360, 360)
    assert SnapshotHandlers.IMAGE_REQUEST_DIMS["motionSnapshotPackageFullFoV"] == (640, 360)


class FakeWss:
    def __init__(self, error=None):
        self.calls, self.error = [], error

    def simulate_package(self, confidence, zone):
        if self.error:
            raise self.error
        self.calls.append((confidence, zone))
        return {"edgeType": "packageDetected"}


def test_sim_package_api(monkeypatch):
    wss = FakeWss()
    monkeypatch.setitem(webapp.camera_manager.runtimes, "A_Settings.json", SimpleNamespace(wss_service=wss, wss_log=None))
    assert webapp.sim_package({"confidence": 70, "zone": "2"}, camera="A_Settings.json") == {"sent": {"edgeType": "packageDetected"}}
    assert webapp.sim_package({}, camera="A_Settings.json") == {"sent": {"edgeType": "packageDetected"}}
    assert wss.calls == [(70, 2), (80, None)]
    with pytest.raises(HTTPException) as exc:
        webapp.sim_package({"zone": "x"}, camera="A_Settings.json")
    assert exc.value.status_code == 400
    monkeypatch.setitem(webapp.camera_manager.runtimes, "B_Settings.json",
                        SimpleNamespace(wss_service=FakeWss(ValueError("off")), wss_log=None))
    with pytest.raises(HTTPException) as exc:
        webapp.sim_package({}, camera="B_Settings.json")
    assert exc.value.status_code == 400
