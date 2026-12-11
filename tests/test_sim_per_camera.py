"""Simulation endpoints target a Bridge camera with ?camera=<settings file>; logs never show tokens."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import Web.app as webapp


class FakeWss:
    def __init__(self):
        self.calls = []

    def simulate_scene(self, scene, lux):
        self.calls.append(("scene", scene))
        return {"scene": scene}

    def motion_status(self):
        return {"active": False}


def test_sim_targets_the_named_bridge_camera(monkeypatch):
    wss = FakeWss()
    monkeypatch.setitem(webapp.camera_manager.runtimes, "A_Settings.json", SimpleNamespace(wss_service=wss, wss_log=None))
    assert webapp.sim_daynight({"scene": "NIGHT"}, camera="A_Settings.json") == {"sent": {"scene": "NIGHT"}}
    assert wss.calls == [("scene", "NIGHT")]
    assert webapp.sim_motion_status(camera="A_Settings.json") == {"active": False}


def test_sim_on_a_stopped_camera_is_refused():
    with pytest.raises(HTTPException) as exc:
        webapp.sim_motion_status(camera="nope_Settings.json")
    assert exc.value.status_code == 409


def test_camera_logs_hide_protect_tokens(monkeypatch):
    monkeypatch.setattr(webapp, "get_log_buffer", lambda source, max_lines: [
        "WSS: URL=wss://192.0.2.1:7442/camera/1.0/ws?token=abcDEF123 subprotocols=['x']",
        "plain line"])
    out = webapp.unifi_logs(source="wss.X", lines=10)["lines"]
    assert out[0] == "WSS: URL=wss://192.0.2.1:7442/camera/1.0/ws?token=*** subprotocols=['x']"
    assert out[1] == "plain line"
