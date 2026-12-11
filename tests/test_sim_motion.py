import asyncio
import json
import logging
import threading
import time

import pytest

from Unifi.sim.motion import UPDATE_EVENT_ID, MotionSimulator, MotionStateError

# Keys every real EventSmartMotion payload has (G4 Dome fw 5.5.51, as logged by DS).
REAL_KEYS = {
    "clockBestMonotonic", "clockBestWall", "clockMonotonic", "clockStream", "clockStreamRate",
    "clockWall", "edgeType", "eventId", "eventType", "motionHeatmap", "motionHeatmapHeight",
    "motionHeatmapWidth", "motionRawHeatmapNPZ", "motionSnapshot", "motionSnapshotFullFoV",
    "motionSnapshotFullFoVHeight", "motionSnapshotFullFoVWidth", "motionSnapshotHeight",
    "motionSnapshotWidth",
}


def make_sim():
    clock = {"wall": 1_700_000_000_000, "mono": 5_000}
    sim = MotionSimulator(wall_ms=lambda: clock["wall"], monotonic_ms=lambda: clock["mono"])
    return sim, clock


def test_event_sequence_matches_real_camera():
    sim, clock = make_sim()
    clock["mono"] += 1_500
    start = sim.payload_for("start", level=46)
    assert set(start) == REAL_KEYS | {"levels"}
    assert (start["edgeType"], start["eventId"], start["levels"]) == ("start", 1, {"1": 46})
    assert start["eventType"] == "motion" and start["clockStreamRate"] == 1000
    assert start["clockMonotonic"] == 1_500 and start["clockWall"] == 1_700_000_000_000
    sim.commit("start", start)

    upd = sim.payload_for("update")
    assert (upd["edgeType"], upd["eventId"], upd["levels"]) == ("unknown", UPDATE_EVENT_ID, {"1": 46})
    assert UPDATE_EVENT_ID == 18446744073709551615
    sim.commit("update", sim.payload_for("update", level=0))
    assert sim.status()["level"] == 0

    stop = sim.payload_for("stop")
    assert set(stop) == REAL_KEYS  # real stop messages have no "levels"
    assert (stop["edgeType"], stop["eventId"]) == ("stop", 2)
    sim.commit("stop", stop)
    assert sim.status()["active"] is False
    assert sim.payload_for("start")["eventId"] == 3  # counter bumps on start and on stop


def test_invalid_transitions_and_levels():
    sim, _ = make_sim()
    for edge in ("stop", "update"):
        with pytest.raises(MotionStateError):
            sim.payload_for(edge)
    sim.commit("start", sim.payload_for("start"))
    with pytest.raises(MotionStateError):
        sim.payload_for("start")
    with pytest.raises(ValueError):
        sim.payload_for("sideways")
    with pytest.raises(ValueError):
        sim.payload_for("update", level=101)


def test_failed_send_leaves_state_unchanged():
    sim, _ = make_sim()
    sim.payload_for("start")  # built but never committed (send failed)
    assert sim.status()["active"] is False and sim.status()["eventId"] == 0


def test_reset_drops_active_event():
    sim, _ = make_sim()
    sim.commit("start", sim.payload_for("start"))
    sim.reset()
    assert sim.status()["active"] is False


class _FakeWs:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def _manager(monkeypatch):
    import Unifi.wss_manager as wm

    monkeypatch.setattr(wm, "MOTION_UPDATE_INTERVAL_S", 0.05)
    mgr = wm.WssManager.__new__(wm.WssManager)  # skip __init__ (needs real settings/driver)
    mgr.log = logging.getLogger("test")
    mgr.motion = MotionSimulator()
    mgr._motion_updates = None
    mgr._loop = None
    mgr._ws = None

    class _Proto:
        _n = 0

        def _next_msg_id(self):
            self._n += 1
            return self._n

        async def send(self, ws, msg):
            await ws.send(msg.to_json())

    mgr.protocol = _Proto()
    return wm, mgr


def test_wss_manager_sends_start_updates_stop_from_other_thread(monkeypatch):
    wm, mgr = _manager(monkeypatch)
    with pytest.raises(wm.NotConnectedError):
        mgr.simulate_motion("start")

    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    try:
        ws = _FakeWs()
        mgr._loop, mgr._ws = loop, ws
        mgr.simulate_motion("start")
        time.sleep(0.2)  # a few 0.05 s update ticks
        mgr.simulate_motion("stop")
        time.sleep(0.1)  # let an update that was already being sent land (timing-safe under CI load)
        n = len(ws.sent)
        time.sleep(0.2)
        assert len(ws.sent) == n, "updates must stop after stop"
        assert {m["functionName"] for m in ws.sent} == {"EventSmartMotion"}
        edges = [m["payload"]["edgeType"] for m in ws.sent]
        assert edges[0] == "start" and edges[-1] == "stop"
        assert edges[1:-1] and set(edges[1:-1]) == {"unknown"}
        assert ws.sent[0]["from"] == "ubnt_avclient" and ws.sent[0]["inResponseTo"] == 0
    finally:
        loop.call_soon_threadsafe(loop.stop)
        t.join(timeout=2)
