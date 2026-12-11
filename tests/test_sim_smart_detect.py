import asyncio
import json
import logging
import threading
import time

import pytest

from Unifi.sim.smart_detect import SmartDetectSimulator, SmartDetectStateError

# Keys of real EventSmartDetect payloads (G4 Dome fw 5.5.51, as logged by DS).
TOP_KEYS = {
    "clockMonotonic", "clockStream", "clockStreamRate", "clockWall", "descriptors", "displayTimeoutMSec",
    "edgeType", "eventId", "objectTypes", "smartDetectSnapshotFullFoV", "smartDetectSnapshotFullFoVHeight",
    "smartDetectSnapshotFullFoVWidth", "smartDetectSnapshots", "zonesStatus",
}
DESC_KEYS = {
    "attributes", "boxColor", "confidenceLevel", "coord", "coord3d", "firstShownTimeMs", "idleSinceTimeMs",
    "intelligenceZones", "lines", "loiterZones", "name", "objectType", "secondLensZones", "stationary", "tag",
    "trackerID", "zones",
}
SNAP_KEYS = {
    "clockBestMonotonic", "clockBestWall", "confidenceLevel", "coord", "framingRect", "reVerifyEligible",
    "smartDetectSnapshot", "smartDetectSnapshotHeight", "smartDetectSnapshotName", "smartDetectSnapshotType",
    "smartDetectSnapshotWidth", "trackerID",
}


def test_enter_moving_leave_match_real_format():
    sim = SmartDetectSimulator(wall_ms=lambda: 1_800_000_000_000, monotonic_ms=lambda: 0)
    enter = sim.enter("person", confidence=72)
    assert set(enter) == TOP_KEYS
    assert enter["edgeType"] == "enter" and enter["objectTypes"] == ["person"]
    assert enter["zonesStatus"] == {"1": {"level": 72, "status": "enter"}}
    (d,) = enter["descriptors"]
    assert set(d) == DESC_KEYS and d["objectType"] == "person" and d["zones"] == [1]
    assert all(0 <= v <= 1000 for v in d["coord"]) and d["coord"][0] + d["coord"][2] <= 1000

    mid = sim.moving(0.5)
    assert mid["edgeType"] == "moving" and mid["descriptors"][0]["coord"][0] > d["coord"][0]
    leave = sim.leave()
    assert set(leave) == TOP_KEYS | {"trackerIDAttrMap"}
    assert leave["descriptors"] == [] and leave["objectTypes"] == []
    assert leave["zonesStatus"]["1"]["status"] == "leave"
    (snap,) = leave["smartDetectSnapshots"]
    assert set(snap) == SNAP_KEYS and snap["smartDetectSnapshotType"] == "person"
    assert snap["coord"] == mid["descriptors"][0]["coord"]  # best frame = middle of the path
    assert leave["trackerIDAttrMap"] == {str(d["trackerID"]): {"objectType": "person", "zone": [1]}}
    assert [enter["eventId"], mid["eventId"], leave["eventId"]] == [1, 2, 3]  # +1 per message


def test_validation_and_state():
    sim = SmartDetectSimulator()
    with pytest.raises(ValueError):
        sim.enter("spaceship")
    with pytest.raises(ValueError):
        sim.enter("person", confidence=0)
    with pytest.raises(SmartDetectStateError):
        sim.leave()
    sim.enter("vehicle")
    with pytest.raises(SmartDetectStateError):
        sim.enter("person")
    sim.reset()
    assert sim.status()["active"] is None


class _FakeWs:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def test_wss_manager_runs_full_detection(monkeypatch):
    import Unifi.wss_manager as wm

    monkeypatch.setattr(wm, "SMART_UPDATE_INTERVAL_S", 0.02)
    mgr = wm.WssManager.__new__(wm.WssManager)
    mgr.log = logging.getLogger("test")
    mgr.smart = SmartDetectSimulator()
    mgr._smart_task = None

    class _Proto:
        _n = 0

        def _next_msg_id(self):
            self._n += 1
            return self._n

        async def send(self, ws, msg):
            await ws.send(msg.to_json())

    mgr.protocol = _Proto()
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    try:
        ws = _FakeWs()
        mgr._loop, mgr._ws = loop, ws
        mgr.simulate_smart_detect("animal", seconds=0.1)
        mgr._smart_task.result(timeout=2)
        edges = [m["payload"]["edgeType"] for m in ws.sent]
        assert edges[0] == "enter" and edges[-1] == "leave" and set(edges[1:-1]) == {"moving"}
        assert {m["functionName"] for m in ws.sent} == {"EventSmartDetect"}
        assert mgr.smart.status()["active"] is None
    finally:
        loop.call_soon_threadsafe(loop.stop)
        t.join(timeout=2)


def test_re_verify_eligible_is_opt_in():
    """SSV test: reVerifyEligible on the leave snapshot only when asked; default false like real G4 Domes."""
    sim = SmartDetectSimulator(wall_ms=lambda: 1_800_000_000_000, monotonic_ms=lambda: 0)
    sim.enter("person", confidence=60)
    assert sim.leave()["smartDetectSnapshots"][0]["reVerifyEligible"] is False
    sim.enter("person", confidence=60, re_verify_eligible=True)
    assert sim.status()["active"]["reVerifyEligible"] is True
    assert sim.leave()["smartDetectSnapshots"][0]["reVerifyEligible"] is True
    sim.enter("vehicle")
    assert sim.leave()["smartDetectSnapshots"][0]["reVerifyEligible"] is False  # not sticky


def test_sim_smart_api_passes_re_verify_eligible(monkeypatch):
    from fastapi import HTTPException
    import Web.app as app_mod

    calls, paths = [], []

    class FakeWss:
        def simulate_smart_detect(self, object_type, seconds, confidence, re_verify_eligible=False,
                                  re_verification_snapshot_path=None):
            calls.append((object_type, seconds, confidence, re_verify_eligible))
            paths.append(re_verification_snapshot_path)
            return {"eventId": 1}

    monkeypatch.setattr(app_mod, "_sim_wss", lambda camera: (FakeWss(), None))
    app_mod.sim_smart({"objectType": "person", "seconds": 8, "confidence": 60, "reVerifyEligible": True}, camera="x")
    app_mod.sim_smart({"objectType": "person", "seconds": 8, "confidence": 60}, camera="x")
    assert calls == [("person", 8.0, 60, True), ("person", 8.0, 60, False)]
    with pytest.raises(HTTPException) as exc:
        app_mod.sim_smart({"reVerifyEligible": "yes"}, camera="x")
    assert exc.value.status_code == 400



def test_re_verification_snapshot_path_is_opt_in():
    """Real G4 Domes add reVerificationSnapshotPath to an eligible snapshot; the sim adds it only when asked."""
    sim = SmartDetectSimulator(wall_ms=lambda: 1_800_000_000_000, monotonic_ms=lambda: 0)
    sim.enter("person", confidence=60, re_verify_eligible=True)
    assert "reVerificationSnapshotPath" not in sim.leave()["smartDetectSnapshots"][0]
    sim.enter("person", confidence=60, re_verify_eligible=True,
              re_verification_snapshot_path="/tmp/snap_reverification_stub.jpeg")
    (snap,) = sim.leave()["smartDetectSnapshots"]
    assert snap["reVerificationSnapshotPath"] == "/tmp/snap_reverification_stub.jpeg" and snap["reVerifyEligible"] is True
    assert set(snap) == SNAP_KEYS | {"reVerificationSnapshotPath"}
    sim.enter("person")
    assert "reVerificationSnapshotPath" not in sim.leave()["smartDetectSnapshots"][0]  # not sticky


def test_sim_smart_api_validates_re_verification_snapshot_path(monkeypatch):
    from fastapi import HTTPException
    import Web.app as app_mod

    got = []

    class FakeWss:
        def simulate_smart_detect(self, object_type, seconds, confidence, re_verify_eligible=False,
                                  re_verification_snapshot_path=None):
            got.append(re_verification_snapshot_path)
            return {"eventId": 1}

    monkeypatch.setattr(app_mod, "_sim_wss", lambda camera: (FakeWss(), None))
    app_mod.sim_smart({"reVerifyEligible": True, "reVerificationSnapshotPath": "/tmp/x.jpeg"}, camera="x")
    assert got == ["/tmp/x.jpeg"]
    for bad in ("", 5, "x" * 300):
        with pytest.raises(HTTPException) as exc:
            app_mod.sim_smart({"reVerificationSnapshotPath": bad}, camera="x")
        assert exc.value.status_code == 400
