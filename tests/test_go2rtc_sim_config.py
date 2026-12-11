from pathlib import Path

import yaml

from Web.go2rtc_manager import Go2RTCManager

SIM_CFG = Path(__file__).resolve().parent.parent / "Unifi" / "sim" / "go2rtc-sim.yaml"


def test_sim_config_defines_test_pattern():
    streams = yaml.safe_load(SIM_CFG.read_text())["streams"]
    src = streams["SIM_TestPattern"]
    assert src.startswith("exec:ffmpeg ") and src.endswith("{output}")
    assert "testsrc2=size=1920x1080:rate=15" in src


def test_test_pattern_is_encoded_like_a_camera():
    """One slice per frame, no B-frames, 1 s keyframes, capped bitrate, real-camera sizes."""
    streams = yaml.safe_load(SIM_CFG.read_text())["streams"]
    sizes = {"SIM_TestPattern": "1920x1080", "SIM_TestPattern_720": "1280x720", "SIM_TestPattern_360": "640x360"}
    for name, size in sizes.items():
        src = streams[name]
        assert f"testsrc2=size={size}:rate=15" in src
        assert "sliced-threads=0" in src and "-bf 0" in src and "keyint=15" in src and "-maxrate" in src


def test_command_appends_sim_config(tmp_path, monkeypatch):
    monkeypatch.delenv("GO2RTC_SIM_CONFIG", raising=False)
    mgr = Go2RTCManager(config_path=tmp_path / "config.yaml", log_path=tmp_path / "go2rtc.log")
    cmd = mgr.build_command(Path("/usr/local/bin/go2rtc"), tmp_path / "config.yaml")
    assert cmd[:3] == ["/usr/local/bin/go2rtc", "-c", str(tmp_path / "config.yaml")]
    assert cmd[3:] == ["-c", str(SIM_CFG.resolve())]


def test_sim_config_can_be_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("GO2RTC_SIM_CONFIG", "")
    mgr = Go2RTCManager(config_path=tmp_path / "config.yaml", log_path=tmp_path / "go2rtc.log")
    assert mgr.build_command(Path("go2rtc"), tmp_path / "config.yaml") == ["go2rtc", "-c", str(tmp_path / "config.yaml")]


def test_start_stop_with_fake_binary(tmp_path, monkeypatch):
    """Regression: PR #10 left part of __init__ unreachable, so start() raised AttributeError."""
    monkeypatch.delenv("GO2RTC_SIM_CONFIG", raising=False)
    fake = tmp_path / "go2rtc"
    fake.write_text("#!/bin/sh\nsleep 30\n")
    fake.chmod(0o755)
    cfg = tmp_path / "config.yaml"
    cfg.write_text("streams: {}\n")
    mgr = Go2RTCManager(binary_path=str(fake), config_path=cfg, log_path=tmp_path / "go2rtc.log")
    for attr in ("_last_exit", "_started_at", "_stopped_at"):
        assert hasattr(mgr, attr)
    status = mgr.start()
    try:
        assert status.running, status.message
    finally:
        mgr.stop()
