import asyncio
import json
import logging
import threading

import pytest

from Unifi.sim.audio import AUDIO_TYPES, AudioSimulator, AudioStateError

# Protect 7.3.74 audioMessageSchema: required numbers/strings + optional enum per audio type.
REQUIRED = {"clockMonotonic": (int, float), "clockStream": (int, float), "clockStreamRate": (int, float),
            "clockWall": (int, float), "eventId": (int, float), "leveldB": (int, float), "levels": (int, float),
            "loudNoise": str, "soundLoss": str}
ACTIONS = {"enter", "moving", "leave", "none"}


def _valid(p):
    for key, typ in REQUIRED.items():
        assert isinstance(p[key], typ), key
    for t in AUDIO_TYPES:
        assert p[t] in ACTIONS
    return True


def _active(p):  # Protect isActiveAudioPayload
    return any(p.get(t) and p[t] != "none" for t in AUDIO_TYPES)


def _ends_event(p):  # Protect onAudioAlarm: every type leave/none
    return all(p.get(t) in ("leave", "none") for t in AUDIO_TYPES)


def test_enter_moving_leave_follow_protect_rules():
    sim = AudioSimulator()
    enter = sim.enter("alrmSmoke", level=70)
    assert _valid(enter) and _active(enter) and not _ends_event(enter)
    assert enter["alrmSmoke"] == "enter" and all(enter[t] == "none" for t in AUDIO_TYPES if t != "alrmSmoke")
    moving = sim.moving()
    assert _valid(moving) and moving["alrmSmoke"] == "moving" and not _ends_event(moving)
    leave = sim.leave()
    assert _valid(leave) and leave["alrmSmoke"] == "leave" and _ends_event(leave)
    assert [enter["eventId"], moving["eventId"], leave["eventId"]] == [1, 2, 3]
    assert sim.status() == {"active": None, "eventId": 3, "last": {"type": "alrmSmoke", "endedAtMs": leave["clockWall"]}}


def test_validation_and_state():
    sim = AudioSimulator()
    with pytest.raises(ValueError):
        sim.enter("alrmDragon")
    with pytest.raises(ValueError):
        sim.enter("alrmSmoke", level=0)
    with pytest.raises(AudioStateError):
        sim.leave()
    sim.enter("alrmBark")
    with pytest.raises(AudioStateError):
        sim.enter("alrmSiren")


class _FakeWs:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def test_wss_manager_runs_full_audio_detection(monkeypatch):
    import Unifi.wss_manager as wm

    monkeypatch.setattr(wm, "AUDIO_UPDATE_INTERVAL_S", 0.02)
    mgr = wm.WssManager.__new__(wm.WssManager)
    mgr.log = logging.getLogger("test")
    mgr.audio = AudioSimulator()
    mgr._audio_task = None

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
        mgr.simulate_audio("alrmGlassBreak", seconds=0.1)
        mgr._audio_task.result(timeout=2)
        states = [m["payload"]["alrmGlassBreak"] for m in ws.sent]
        assert states[0] == "enter" and states[-1] == "leave"
        assert {m["functionName"] for m in ws.sent} == {"EventSmartAudio"}
    finally:
        loop.call_soon_threadsafe(loop.stop)
        t.join(timeout=2)
