"""Doorbell module: the feature flag, the ring message and the snapshot log after a ring (docs/modules.md)."""
import asyncio
import json
import logging
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from Modules.doorbell import DoorbellModule, doorbell_enabled, send_ring
from Modules.registry import SCOPE_CAMERA, ModuleRegistry
from Unifi import wss_manager
from Unifi.services.wss_service import WssService
from Unifi.utils.settings_manager import SettingsManager
from Unifi.wss_manager import ControllerMessage, NotConnectedError, SnapshotHandlers, WssManager, WssProtocol
from Web.bridge_api import camera_detail
from Web.camera_manager import CameraManager, CameraManagerError
from Web.doorbell_api import build_router
from Web.modules_api import require_module

FEATURES = {"smartDetect": ["person"], "mic": True}


def test_module_is_off_by_default_and_per_camera():
    m = DoorbellModule()
    assert (m.id, m.name, m.description) == ("doorbell", "Doorbell", "Lets a camera ring in Protect")
    assert m.scope == SCOPE_CAMERA and m.default_enabled() is False


@pytest.mark.parametrize("settings", [{}, {"doorbell": {}}, {"doorbell": {"enabled": False}}, {"doorbell": True}])
def test_features_stay_as_they_were_without_the_camera_switch(settings):
    assert not doorbell_enabled(settings)
    assert DoorbellModule().camera_features(settings, dict(FEATURES)) == FEATURES


def test_camera_switch_adds_the_doorbell_feature_to_a_new_dict():
    features = dict(FEATURES)
    out = DoorbellModule().camera_features({"doorbell": {"enabled": True}}, features)
    assert out == {**FEATURES, "doorbell": True}
    assert features == FEATURES  # the input is not changed


def _manager(connected=True):
    """A WssManager with the real send path and a fake websocket on a loop of its own."""
    sent = []

    async def ws_send(raw):
        sent.append(json.loads(raw))

    protocol = WssProtocol.__new__(WssProtocol)
    protocol._msg_id, protocol._raw_dump_fp, protocol.tcp_out_log, protocol.rang_at = 0, None, None, None
    protocol.log = logging.getLogger("t")
    protocol.log_filter = SimpleNamespace(log=lambda *a: None)
    m = WssManager.__new__(WssManager)
    m.log, m.protocol = logging.getLogger("t"), protocol
    m._loop = m._ws = None
    if connected:
        m._ws = SimpleNamespace(send=ws_send)
    return m, sent


def _ring_on_a_running_loop(manager, wss):
    async def run():
        manager._loop = asyncio.get_running_loop()
        return await asyncio.to_thread(send_ring, wss)

    return asyncio.run(run())


def test_ring_is_one_camera_event_with_only_the_event_type():
    manager, sent = _manager()
    service = WssService.__new__(WssService)
    service._manager = manager
    manager.is_alive = lambda: True
    before = time.monotonic()
    assert _ring_on_a_running_loop(manager, service) == {"eventType": "EventRingButtonPressed"}
    assert len(sent) == 1
    assert sent[0]["functionName"] == "MCUEventMessage"
    assert sent[0]["payload"] == {"eventType": "EventRingButtonPressed"}
    assert sent[0]["responseExpected"] is False and sent[0]["inResponseTo"] == 0
    assert before <= manager.protocol.rang_at <= time.monotonic()


def test_ring_without_a_connection_sends_nothing():
    manager, sent = _manager(connected=False)
    with pytest.raises(NotConnectedError):
        send_ring(manager)
    assert sent == [] and manager.protocol.rang_at is None
    service = WssService.__new__(WssService)
    service._manager = None
    with pytest.raises(NotConnectedError):
        send_ring(service)


def _get_request(rang_at, what, caplog):
    handler = SnapshotHandlers.__new__(SnapshotHandlers)
    handler.log = logging.getLogger("t.snap")
    handler.protocol = SimpleNamespace(rang_at=rang_at)

    async def reply_ok(ws, msg):
        pass

    handler._reply_ok = reply_ok
    msg = ControllerMessage.from_json(json.dumps({
        "functionName": "GetRequest", "messageId": 7, "responseExpected": True,
        "payload": {"what": what, "filename": "ring.jpg", "quality": "medium",
                    "uri": "https://nvr.invalid/upload/secret-token"},
    }))
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="t.snap"):
        asyncio.run(handler.on_get_request(None, msg))
    return [r for r in caplog.records if r.getMessage().startswith("RING:")]


def test_snapshot_names_are_logged_for_30_seconds_after_a_ring(caplog):
    # A name the Bridge does not know: it must show up too, that is what the live check looks for.
    lines = _get_request(time.monotonic() - 1, "someNewRingSnapshot", caplog)
    assert len(lines) == 1 and lines[0].levelno == logging.INFO
    text = lines[0].getMessage()
    assert "'someNewRingSnapshot'" in text and "'ring.jpg'" in text and "'medium'" in text
    assert "secret-token" not in text
    assert _get_request(time.monotonic() - 29, "otherName", caplog)
    assert not _get_request(time.monotonic() - 31, "otherName", caplog)
    assert not _get_request(None, "otherName", caplog)


# --------------------------------------------------------------------------- #
# API                                                                          #
# --------------------------------------------------------------------------- #
CAMERA = "A_Settings.json"


class FakeWss:
    def __init__(self, error=None):
        self.rings, self.error = [], error

    def ring(self, function_name, payload):
        if self.error:
            raise self.error
        self.rings.append((function_name, payload))


class FakeSettings(dict):
    def update(self, patch):  # CameraSettings.update takes {key: value} and persists it
        dict.update(self, patch)


class FakeCameraManager:
    def __init__(self, directory):
        self.directory, self.runtimes, self.restarts = directory, {}, []

    def _path(self, filename):
        path = self.directory / filename
        if not path.is_file():
            raise CameraManagerError(f"settings file not found: {filename}")
        return path

    def restart(self, filename):
        self.restarts.append(filename)


class Switch:
    """The web settings the registry stores its switches in."""

    def __init__(self, on):
        self.data = {"modules.doorbell.enabled": on}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value


@pytest.fixture
def api(tmp_path):
    (tmp_path / CAMERA).write_text(json.dumps({"name": "test", "device": {"mac": "x"}}), encoding="utf-8")
    manager = FakeCameraManager(tmp_path)
    registry = ModuleRegistry(Switch(True))
    registry.register(DoorbellModule())
    app = FastAPI()
    app.include_router(build_router(manager), dependencies=[Depends(require_module(registry, "doorbell"))])
    return SimpleNamespace(client=TestClient(app), manager=manager, registry=registry, file=tmp_path / CAMERA)


def _run(api, doorbell=True, wss=None):
    settings = FakeSettings({"doorbell": {"enabled": doorbell}})
    runtime = SimpleNamespace(settings=settings, wss_service=wss or FakeWss())
    api.manager.runtimes[CAMERA] = runtime
    return runtime


def test_camera_switch_of_a_stopped_camera_is_written_to_its_file(api):
    r = api.client.post(f"/api/cameras/{CAMERA}/doorbell", json={"enabled": True})
    assert r.status_code == 200 and r.json() == {"doorbell": {"enabled": True}, "restarted": False}
    assert json.loads(api.file.read_text()) == {"name": "test", "device": {"mac": "x"}, "doorbell": {"enabled": True}}
    assert api.manager.restarts == []


def test_camera_switch_reconnects_a_running_camera(api):
    runtime = _run(api, doorbell=False)
    r = api.client.post(f"/api/cameras/{CAMERA}/doorbell", json={"enabled": True})
    assert r.json() == {"doorbell": {"enabled": True}, "restarted": True}
    assert runtime.settings["doorbell"] == {"enabled": True} and api.manager.restarts == [CAMERA]


def test_ring_sends_once_and_returns_the_payload(api):
    runtime = _run(api)
    r = api.client.post("/api/doorbell/ring", params={"camera": CAMERA})
    assert r.status_code == 200 and r.json() == {"sent": {"eventType": "EventRingButtonPressed"}}
    assert runtime.wss_service.rings == [("MCUEventMessage", {"eventType": "EventRingButtonPressed"})]


def test_module_off_refuses_both_routes_and_changes_nothing(api):
    runtime = _run(api)
    api.registry.set_enabled("doorbell", False)
    before = api.file.read_text()
    r = api.client.post(f"/api/cameras/{CAMERA}/doorbell", json={"enabled": False})
    assert r.status_code == 409 and r.json() == {"detail": "The Doorbell module is off"}
    assert api.client.post("/api/doorbell/ring", params={"camera": CAMERA}).status_code == 409
    assert api.file.read_text() == before and runtime.settings == {"doorbell": {"enabled": True}}
    assert api.manager.restarts == [] and runtime.wss_service.rings == []


def test_ring_refusals(api):
    ring = lambda camera=CAMERA: api.client.post("/api/doorbell/ring", params={"camera": camera})
    assert ring().status_code == 409  # stopped, doorbell off
    api.client.post(f"/api/cameras/{CAMERA}/doorbell", json={"enabled": True})
    assert ring().status_code == 409 and "not connected" in ring().json()["detail"]  # stopped
    runtime = _run(api, doorbell=False)
    assert ring().status_code == 409 and runtime.wss_service.rings == []  # doorbell off
    _run(api, wss=FakeWss(NotConnectedError("down")))
    assert ring().status_code == 409
    _run(api, wss=FakeWss(TimeoutError()))
    assert ring().status_code == 502 and "TimeoutError" in ring().json()["detail"]
    assert ring("missing_Settings.json").status_code == 404


def test_camera_detail_reports_the_switch():
    assert camera_detail({}, {})["doorbell"] == {"enabled": False}
    assert camera_detail({"doorbell": True}, {})["doorbell"] == {"enabled": False}
    assert camera_detail({"doorbell": {"enabled": False}}, {})["doorbell"] == {"enabled": False}
    assert camera_detail({"doorbell": {"enabled": True}}, {})["doorbell"] == {"enabled": True}


# --------------------------------------------------------------------------- #
# Switching the module reconnects the doorbell cameras                         #
# --------------------------------------------------------------------------- #
DOOR, DOOR2, PLAIN, STOPPED = (f"{n}_Settings.json" for n in ("door", "door2", "plain", "stopped"))


def _declared(settings):
    """What a camera tells Protect, through the core's real feature code and hook."""
    protocol = WssProtocol.__new__(WssProtocol)
    protocol.settings, protocol.log = settings, logging.getLogger("t")
    return protocol._camera_features()


class FakeRuntime:
    """A camera whose connection is up as soon as it starts, so its features are read at once."""

    def __init__(self, path, connects, fail):
        self.settings = SettingsManager(path)
        service = SimpleNamespace(start=lambda: self._connect(path.name, connects, fail), _manager=None)
        self.wss_service = service
        self.discovery_service = self.api_service = SimpleNamespace(start=lambda: None, stop=lambda: None)

    def _connect(self, name, connects, fail):
        if name in fail:
            raise RuntimeError("no connection")
        connects.append((name, _declared(self.settings).get("doorbell", False)))

    def _start_uptime(self):
        pass

    def status(self):
        return SimpleNamespace()

    def stop_all(self):
        pass


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    for name, doorbell in ((DOOR, True), (DOOR2, True), (PLAIN, False), (STOPPED, True)):
        (tmp_path / name).write_text(json.dumps(
            {"doorbell": {"enabled": doorbell}, "management": {"token": "t"}, "device": {"features": {"mic": True}}}))
    connects, fail = [], set()
    cameras = CameraManager(tmp_path, lambda path: FakeRuntime(path, connects, fail), host_ip_resolver=None)
    cameras._ensure_watcher = lambda: None
    registry = ModuleRegistry(Switch(False))
    registry.register(DoorbellModule(cameras, is_running=lambda: registry.entry("doorbell")["state"] == "running"))
    monkeypatch.setattr(wss_manager, "_camera_features_hook", registry.camera_features)  # as Web/app.py sets it

    def switch(on):
        entry = registry.set_enabled("doorbell", on)
        for thread in threading.enumerate():
            if thread.name == "DoorbellReconnect":
                thread.join(timeout=10)
        return entry

    def start_cameras():
        for name in (DOOR, DOOR2, PLAIN):
            cameras.start(name)
        connects.clear()

    return SimpleNamespace(cameras=cameras, registry=registry, connects=connects, fail=fail, switch=switch,
                           start_cameras=start_cameras)


def test_switching_on_and_off_reconnects_only_the_running_doorbell_cameras(bridge):
    bridge.start_cameras()
    declared = _declared(bridge.cameras.runtimes[DOOR].settings)  # module off: nothing added
    assert declared["mic"] is True and "doorbell" not in declared
    assert bridge.switch(True)["state"] == "running"
    assert sorted(bridge.connects) == sorted([(DOOR, True), (DOOR2, True)])  # the new connection declares it
    bridge.connects.clear()
    assert bridge.switch(False)["state"] == "off"
    assert sorted(bridge.connects) == sorted([(DOOR, False), (DOOR2, False)])
    assert STOPPED not in bridge.cameras.runtimes


def test_bridge_start_reconnects_nothing(bridge):
    bridge.registry.store.set("modules.doorbell.enabled", True)
    bridge.registry.start_all()
    assert not [t for t in threading.enumerate() if t.name == "DoorbellReconnect"]
    bridge.cameras.start(DOOR)
    assert bridge.connects == [(DOOR, True)]  # the first connection only


@pytest.mark.parametrize("on", [True, False])
def test_a_failed_reconnect_is_logged_and_the_switch_goes_on(bridge, caplog, on):
    if not on:
        bridge.switch(True)
    bridge.start_cameras()
    bridge.fail.add(DOOR)
    with caplog.at_level(logging.ERROR, logger="modules"):
        entry = bridge.switch(on)
    assert (entry["enabled"], entry["state"], entry["error"]) == (on, "running" if on else "off", None)
    assert bridge.connects == [(DOOR2, on)]
    assert f"could not reconnect {DOOR}" in caplog.text


def test_the_app_registers_the_module_and_guards_its_routes(monkeypatch):
    import Web.app as webapp

    assert webapp.module_registry.get("doorbell").camera_manager is webapp.camera_manager
    monkeypatch.setattr(webapp.module_registry, "is_enabled", lambda module_id: False)
    client = TestClient(webapp.app)
    for url in ("/api/cameras/x_Settings.json/doorbell", "/api/doorbell/ring?camera=x_Settings.json"):
        r = client.post(url, json={"enabled": True})
        assert (r.status_code, r.json()) == (409, {"detail": "The Doorbell module is off"})
