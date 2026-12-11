"""Tests for the startup restore wiring in Web/app.py. Services are mocked; no network."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import Web.app as webapp
from Unifi.utils.settings_manager import SettingsManager


@pytest.fixture
def app_env(tmp_path, monkeypatch):
    """Point Web.app at temp stores and a temp camera_data dir."""
    camera_dir = tmp_path / "camera_data"
    camera_dir.mkdir()
    process_state = SettingsManager(
        tmp_path / "process_state.json",
        defaults={"discovery": {"running": False, "camera": "", "started_at": "", "last_error": ""}, "cameras": {}},
    )
    web_settings = SettingsManager(tmp_path / "web_settings.json", defaults={"autostart_services": True})
    monkeypatch.setattr(webapp, "CAMERA_DATA_DIR", camera_dir)
    monkeypatch.setattr(webapp, "process_state_store", process_state)
    monkeypatch.setattr(webapp, "web_settings_store", web_settings)
    monkeypatch.setattr(webapp, "_unifi_runtime", None)
    monkeypatch.setattr(webapp, "_unifi_runtime_settings", None)
    monkeypatch.setattr(webapp, "_wss_runtimes", {})
    return SimpleNamespace(camera_dir=camera_dir, state=process_state, web=web_settings)


def _write_state(store, data):
    """Write state the way the endpoints do: dotted keys, which nest file names on disk."""
    updates = {f"discovery.{k}": v for k, v in data.get("discovery", {}).items()}
    for filename, entry in data.get("cameras", {}).items():
        updates.update({f"cameras.{filename}.{k}": v for k, v in entry.items()})
    store.update(updates)


def test_restore_runs_when_setting_was_never_saved(app_env, monkeypatch):
    """Existing installs have no autostart_services key yet; that must mean enabled."""
    app_env.web.delete("autostart_services")
    _write_state(app_env.state, {"discovery": {"running": True, "camera": ""}})
    calls = []
    monkeypatch.setattr(webapp, "_start_discovery", lambda f: calls.append(f))
    webapp.unifi_restore_services()
    assert calls == [""]


def test_startup_restores_in_order(app_env, monkeypatch):
    (app_env.camera_dir / "A_Settings.json").write_text("{}")
    _write_state(
        app_env.state,
        {
            "discovery": {"running": True, "camera": "A_Settings.json", "last_error": ""},
            "cameras": {"A_Settings.json": {"status": "running", "wss": "running"}},
        },
    )
    calls = []
    monkeypatch.setattr(webapp, "_start_camera", lambda f: calls.append(("camera", f)))
    monkeypatch.setattr(webapp, "_start_wss", lambda f: calls.append(("wss", f)))

    flag_seen_by_discovery = []

    def fake_discovery(f):
        calls.append(("discovery", f))
        flag_seen_by_discovery.append(app_env.state.get("discovery.running"))

    monkeypatch.setattr(webapp, "_start_discovery", fake_discovery)
    webapp.unifi_restore_services()
    # camera runtime includes WSS, so no separate WSS start for the same file
    assert calls == [("camera", "A_Settings.json"), ("discovery", "A_Settings.json")]
    # The stale flag from before the restart must not block the restore (409 "already running").
    assert flag_seen_by_discovery == [False]


def test_failed_restore_keeps_intent_and_reports_error(app_env, monkeypatch):
    (app_env.camera_dir / "A_Settings.json").write_text("{}")
    (app_env.camera_dir / "B_Settings.json").write_text("{}")
    _write_state(
        app_env.state,
        {
            "discovery": {"running": True, "camera": "", "last_error": ""},
            "cameras": {
                "A_Settings.json": {"status": "running", "wss": "running"},
                "B_Settings.json": {"wss": "running"},
            },
        },
    )

    def raise_(msg):
        def f(_):
            raise RuntimeError(msg)

        return f

    monkeypatch.setattr(webapp, "_start_camera", raise_("camera boom"))
    monkeypatch.setattr(webapp, "_start_wss", raise_("wss boom"))
    monkeypatch.setattr(webapp, "_start_discovery", raise_("discovery boom"))

    webapp.unifi_restore_services()  # must not raise

    saved = json.loads((Path(app_env.state.settings_path)).read_text())
    cam = saved["cameras"]["A_Settings"]["json"]  # SettingsManager nests on the dot
    assert cam["status"] == "running" and cam["wss"] == "running"
    assert cam["last_error"] == "camera boom"
    assert "wss_last_error" not in cam  # WSS for A is covered by its camera runtime
    assert saved["cameras"]["B_Settings"]["json"]["wss_last_error"] == "wss boom"
    assert saved["discovery"]["running"] is True
    assert saved["discovery"]["last_error"] == "discovery boom"


def test_failed_discovery_restore_survives_status_sync_and_allows_manual_start(app_env):
    app_env.state.update({"discovery.running": True, "discovery.last_error": "bind failed"})
    runtime = SimpleNamespace(discovery_service=SimpleNamespace(status=lambda: SimpleNamespace(running=False)))
    webapp._sync_discovery_state(runtime)
    assert app_env.state.get("discovery.running") is True  # intent kept for the next restart
    assert webapp._discovery_locked() is False  # but it does not block a manual start


def test_status_sync_still_clears_a_dead_discovery_without_error(app_env):
    app_env.state.update({"discovery.running": True, "discovery.last_error": ""})
    runtime = SimpleNamespace(discovery_service=SimpleNamespace(status=lambda: SimpleNamespace(running=False)))
    webapp._sync_discovery_state(runtime)
    assert app_env.state.get("discovery.running") is False


def test_restore_disabled_starts_nothing_and_keeps_state(app_env, monkeypatch):
    app_env.web.update({"autostart_services": False})
    (app_env.camera_dir / "A_Settings.json").write_text("{}")
    _write_state(
        app_env.state,
        {
            "discovery": {"running": True, "camera": "", "last_error": ""},
            "cameras": {"A_Settings.json": {"status": "running"}},
        },
    )
    called = []
    for name in ("_start_camera", "_start_wss", "_start_discovery"):
        monkeypatch.setattr(webapp, name, lambda f, name=name: called.append(name))
    webapp.unifi_restore_services()
    assert called == []
    assert app_env.state.get("cameras.A_Settings.json.status") == "running"


def test_restore_never_raises_even_if_state_read_fails(app_env, monkeypatch):
    monkeypatch.setattr(app_env.state, "all", lambda: (_ for _ in ()).throw(OSError("unreadable")))
    webapp.unifi_restore_services()


def test_restore_uses_real_discovery_start_logic(app_env, monkeypatch):
    """End-to-end through _start_discovery with a fake ServiceRuntime."""
    (app_env.camera_dir / "A_Settings.json").write_text("{}")
    _write_state(app_env.state, {"discovery": {"running": True, "camera": "A_Settings.json", "last_error": ""}})

    started = []

    class FakeDiscovery:
        def __init__(self):
            self.running = False

        def start(self):
            self.running = True
            started.append("discovery")

        def status(self):
            return SimpleNamespace(running=self.running)

    class FakeRuntime:
        def __init__(self, settings=None):
            self.settings = settings
            self.discovery_service = FakeDiscovery()

    monkeypatch.setattr(webapp, "ServiceRuntime", FakeRuntime)
    monkeypatch.setattr(webapp, "CameraSettings", lambda settings_file: settings_file)

    webapp.unifi_restore_services()

    assert started == ["discovery"]
    assert app_env.state.get("discovery.running") is True
    assert app_env.state.get("discovery.camera") == "A_Settings.json"
    assert app_env.state.get("discovery.last_error") == ""
    assert webapp._unifi_runtime_settings.endswith("A_Settings.json")


def test_settings_path_accepts_symlinked_camera_data_dir(tmp_path, monkeypatch):
    """In Docker Unifi/camera_data is a symlink to /data/camera_data."""
    real = tmp_path / "data" / "camera_data"
    real.mkdir(parents=True)
    (real / "A_Settings.json").write_text("{}")
    link = tmp_path / "app" / "camera_data"
    link.parent.mkdir()
    os.symlink(real, link)
    monkeypatch.setattr(webapp, "CAMERA_DATA_DIR", link)
    assert webapp._settings_path_or_404("A_Settings.json") == (real / "A_Settings.json").resolve()
    with pytest.raises(HTTPException) as exc:
        webapp._settings_path_or_404("../../escape_Settings.json")
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException):
        webapp._settings_path_or_404("Missing_Settings.json")
