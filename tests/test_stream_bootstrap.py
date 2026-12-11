import struct

from Unifi.drivers.stream_driver import UPFLV_PREFIX, StreamDriver, _TELEMETRY_SENTINEL


class _Settings(dict):
    def get(self, key, default=None):
        return super().get(key, default)


def _driver(settings=None):
    d = StreamDriver.__new__(StreamDriver)  # skip __init__ (needs full settings/logger)
    d.settings = _Settings(settings or {})
    return d


def test_no_upflv_prefix_by_default(monkeypatch):
    """Protect 7.x media server rejects the old 11-byte prefix ("Invalid liveFLV header")."""
    monkeypatch.delenv("STREAM_UPFLV_PREFIX", raising=False)
    assert _driver()._stream_prefix() == b""


def test_upflv_prefix_can_be_enabled(monkeypatch):
    monkeypatch.delenv("STREAM_UPFLV_PREFIX", raising=False)
    assert _driver({"stream.upflvPrefix": True})._stream_prefix() == UPFLV_PREFIX
    monkeypatch.setenv("STREAM_UPFLV_PREFIX", "1")
    assert _driver()._stream_prefix() == UPFLV_PREFIX


def test_onclocksync_matches_tick_base():
    """streamClock 0, streamClockBase = tick base / 90 (ms), wallClock = epoch ms (real G4 Dome)."""
    d = _driver()
    d._build_script_tag = lambda name, fields: (name, fields)
    name, f = d._build_onclocksync_tag()
    assert name == "onClockSync"
    base_ticks = int.from_bytes(_TELEMETRY_SENTINEL[-4:], "big")
    assert f["streamClock"] == 0.0
    assert f["streamClockBase"] == float(base_ticks // 90)
    assert f["wallClock"] > 1.7e12
