"""Bridge mode: streams go into Frigate's config (go2rtc section), everything else is kept."""
from pathlib import Path

import yaml

from Web.frigate_go2rtc import FrigateGo2RTCManager, apply_streams_to_frigate_config, merged_streams


def _write(p: Path, data):
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    return p


def test_user_streams_override_simulation_streams(tmp_path):
    sim = _write(tmp_path / "sim.yaml", {"streams": {"SIM_TestPattern": "exec:a", "Both": "sim"}})
    user = _write(tmp_path / "user.yaml", {"streams": {"PTZ": "tapo://x", "Both": "user"}})
    assert merged_streams(user, [sim]) == {"SIM_TestPattern": "exec:a", "Both": "user", "PTZ": "tapo://x"}


def test_frigate_config_keeps_other_keys():
    cfg = {"mqtt": {"enabled": False}, "cameras": {"door": {"enabled": True}}, "go2rtc": {"api": {"origin": "*"}, "streams": {"old": "x"}}}
    out = apply_streams_to_frigate_config(cfg, {"new": "y"})
    assert out["go2rtc"] == {"api": {"origin": "*"}, "streams": {"new": "y"}}
    assert out["cameras"] == {"door": {"enabled": True}} and out["mqtt"] == {"enabled": False}


def test_sync_writes_frigate_config_and_reports_change(tmp_path, monkeypatch):
    monkeypatch.setenv("GO2RTC_SIM_CONFIG", "")
    frigate = _write(tmp_path / "config.yml", {"mqtt": {"enabled": False}})
    user = _write(tmp_path / "go2rtc.yaml", {"streams": {"PTZ": "tapo://x"}})
    m = FrigateGo2RTCManager(frigate_config=frigate, config_path=user, log_path=tmp_path / "g.log")
    assert m.sync_to_frigate() is True
    assert yaml.safe_load(frigate.read_text())["go2rtc"]["streams"] == {"PTZ": "tapo://x"}
    assert m.sync_to_frigate() is False  # unchanged -> no rewrite (no needless go2rtc restart)


def test_stop_never_stops_frigates_go2rtc(tmp_path, monkeypatch):
    monkeypatch.setenv("GO2RTC_SIM_CONFIG", "")
    m = FrigateGo2RTCManager(frigate_config=tmp_path / "c.yml", config_path=tmp_path / "u.yaml", log_path=tmp_path / "g.log")
    called = []
    monkeypatch.setattr(m, "_restart_frigate_go2rtc", lambda: called.append(1) or True)
    m.stop()
    assert called == []


def test_literal_braces_are_escaped_for_frigate():
    out = apply_streams_to_frigate_config({}, {"P": "exec:ffmpeg -i x -f rtsp {output}", "L": ["a{b}", "c"]})
    assert out["go2rtc"]["streams"] == {"P": "exec:ffmpeg -i x -f rtsp {{output}}", "L": ["a{{b}}", "c"]}


def test_mqtt_defaults_to_off_but_user_setting_is_kept():
    from Web.frigate_go2rtc import apply_streams_to_frigate_config
    assert apply_streams_to_frigate_config({}, {})["mqtt"] == {"enabled": False}
    user = {"mqtt": {"enabled": True, "host": "broker"}}
    assert apply_streams_to_frigate_config(user, {})["mqtt"] == {"enabled": True, "host": "broker"}
