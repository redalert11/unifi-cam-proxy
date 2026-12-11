"""Camera events are stamped on the video stream clock (one clock, like a real camera)."""
import logging
from types import SimpleNamespace

from Unifi.drivers.flv_extended import ExtendedFlvRewriter
from Unifi.drivers.stream_driver import StreamDriver
from Unifi.sim.audio import AudioSimulator
from Unifi.sim.motion import MotionSimulator
from Unifi.sim.smart_detect import SmartDetectSimulator


def test_rewriter_remembers_its_last_clock_sync():
    r = ExtendedFlvRewriter(base_ticks=3250819, wall_clock_ms=lambda: 1_795_000_000_000)
    assert r.last_sync is None
    r._sync_tags(1500)
    assert r.last_sync == (3250819 // 90 + 1500, 1_795_000_000_000)


def test_driver_stream_clock_follows_the_last_sync(monkeypatch):
    d = StreamDriver({}, logging.getLogger("t"))
    assert d.stream_clock_ms("video1") is None
    d._push_sessions["video1"] = {"rewriter": SimpleNamespace(last_sync=(40_000, 1_795_000_000_000))}
    monkeypatch.setattr("Unifi.drivers.stream_driver.time.time", lambda: 1_795_000_002.5)
    assert d.stream_clock_ms("video1") == 42_500
    assert d.stream_clock_ms("video2") is None


def test_simulators_use_the_stream_clock_and_fall_back():
    for sim in (SmartDetectSimulator(monotonic_ms=lambda: 5000), MotionSimulator(monotonic_ms=lambda: 5000),
                AudioSimulator(monotonic_ms=lambda: 5000)):
        assert sim._camera_clock_ms() == 0  # no stream clock: own uptime counter
        sim.stream_clock_ms = lambda: 123_456
        assert sim._camera_clock_ms() == 123_456
        sim.stream_clock_ms = lambda: None  # channel not pushing yet
        assert sim._camera_clock_ms() == 0
    s = SmartDetectSimulator(monotonic_ms=lambda: 5000)
    s.stream_clock_ms = lambda: 777
    p = s.enter("person")
    assert p["clockStream"] == p["clockMonotonic"] == 777
