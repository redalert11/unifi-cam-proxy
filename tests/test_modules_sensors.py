"""The sensors module (Modules/sensors.py), the modules API (Web/modules_api.py) and their wiring in Web/app.py.
ESPHome devices are faked and Protect is a local stub; no network outside 127.0.0.1."""
import asyncio
import json
import threading

import pytest
from aioesphomeapi import BinarySensorState
from fastapi import Depends, FastAPI

import Web.app as webapp
from Modules.registry import ModuleRegistry
from Modules.sensors import SensorsModule
from Unifi.utils.settings_manager import SettingsManager
from Web.esphome_bridge import DeviceStore, EsphomeBridge, build_router as build_esphome_router
from Web.modules_api import build_router, require_module
from Web.protect_alarms import ProtectAlarms, SettingsStore, WebhookSender, build_router as build_alarms_router

from test_esphome import KEY, FakeClient, wait_for
from test_protect_alarms import API_KEY, protect  # noqa: F401 - fixture: a local Protect stub

DEVICE = {"id": "ab12", "host": "192.0.2.11", "port": 6053, "key": KEY, "name": "Virtual sensors"}
OFF_DETAIL = {"detail": "The Sensors module is off"}


def call(app, method, path, body=None):
    """One request through the real ASGI app (FastAPI's TestClient needs httpx, which CI doesn't install)."""
    raw = b"" if body is None else json.dumps(body).encode()
    sent = []

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
             "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
             "headers": [(b"content-type", b"application/json")], "client": ("127.0.0.1", 1),
             "server": ("127.0.0.1", 8000)}
    asyncio.run(app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, json.loads(b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body"))


def sensor_threads():
    return [t.name for t in threading.enumerate() if t.name in ("esphome", "protect-alarms")]


class Bridge:
    """The Bridge's web side on temp files: settings, registry, the Sensors module and its guarded routes."""

    def __init__(self, tmp_path, client_factory=None):
        data = tmp_path / "data"
        self.devices_file, self.alarms_file = data / "esphome_devices.json", data / "protect_alarms.json"
        self.settings_file = data / "web_settings.json"
        self.clients = []
        self.client_factory = client_factory or self._client
        self.module = None

    def _client(self, dev):
        self.clients.append(FakeClient(dev))
        return self.clients[-1]

    def start(self):
        """A process start."""
        self.settings = SettingsManager(self.settings_file, defaults={"autostart_services": True})
        esphome = EsphomeBridge(self.devices_file, client_factory=self.client_factory, backoff=(0.01,))
        alarms = ProtectAlarms(self.alarms_file, sender=WebhookSender(timeout=2, attempts=1))
        self.module = SensorsModule(self.devices_file, self.alarms_file, esphome=esphome, alarms=alarms)
        self.registry = ModuleRegistry(self.settings)
        self.registry.register(self.module)
        self.app = FastAPI()
        self.app.include_router(build_router(self.registry))
        guard = [Depends(require_module(self.registry, "sensors"))]
        self.app.include_router(build_esphome_router(esphome), dependencies=guard)
        self.app.include_router(build_alarms_router(alarms, esphome), dependencies=guard)
        self.registry.start_all()
        return self

    def entry(self):
        return call(self.app, "GET", "/api/modules")[1]["modules"][0]

    def switch(self, enabled):
        status, body = call(self.app, "POST", "/api/modules/sensors", {"enabled": enabled})
        assert status == 200, body
        return body

    def connected(self):
        wait_for(lambda: self.module.esphome.device_snapshot("ab12")["state"] == "connected")


@pytest.fixture
def bridge(tmp_path):
    b = Bridge(tmp_path)
    yield b
    if b.module is not None:
        b.module.stop()
    wait_for(lambda: not sensor_threads())


def _existing_installation(bridge, console, webhook_id="ok"):
    """What a Bridge from before the modules has in Web/data."""
    DeviceStore(bridge.devices_file).save([DEVICE])
    SettingsStore(bridge.alarms_file).save({
        "console_url": console, "api_key": API_KEY, "verify_tls": False,
        "rules": [{"id": "r1", "device_id": "ab12", "device_name": "Virtual sensors", "entity": "motion",
                   "entity_name": "Motion", "entity_kind": "binary_sensor", "kind": "binary", "mode": "on",
                   "webhook_id": webhook_id, "cooldown_s": 0, "enabled": True}],
    })


def _trigger_motion(bridge):
    client = bridge.clients[-1]
    wait_for(lambda: client.cb is not None)
    client.push(BinarySensorState(key=2, state=False))
    client.push(BinarySensorState(key=2, state=True))


def test_existing_installation_is_on_by_itself_and_works(bridge, protect):  # noqa: F811
    _existing_installation(bridge, protect.console)
    before = bridge.devices_file.read_bytes(), bridge.alarms_file.read_bytes()
    bridge.start()
    assert bridge.entry() == {"id": "sensors", "name": "Sensors", "description": "ESPHome devices and alarm triggers",
                              "scope": "bridge", "enabled": True, "state": "running", "error": None}
    bridge.connected()
    _trigger_motion(bridge)
    wait_for(lambda: len(protect.requests) == 1)
    assert protect.requests[0]["id"] == "ok" and protect.requests[0]["key"] == API_KEY
    wait_for(lambda: bridge.module.alarms.history()[0]["status"] == "sent")
    assert call(bridge.app, "GET", "/api/esphome")[1]["devices"][0]["state"] == "connected"
    assert call(bridge.app, "GET", "/api/esphome/alarms")[1]["rules"][0]["id"] == "r1"
    # only a key is added: the files are as they were
    assert (bridge.devices_file.read_bytes(), bridge.alarms_file.read_bytes()) == before
    assert json.loads(bridge.settings_file.read_text())["modules"] == {"sensors": {"enabled": True}}


@pytest.mark.parametrize("which", ["devices", "rules"])
def test_either_devices_or_rules_turn_it_on(bridge, which):
    if which == "devices":
        DeviceStore(bridge.devices_file).save([DEVICE])
    else:
        SettingsStore(bridge.alarms_file).save({"rules": [{"id": "r1"}]})
    bridge.start()
    assert bridge.entry()["enabled"] is True and bridge.entry()["state"] == "running"


def test_fresh_installation_is_off(bridge):
    SettingsStore(bridge.alarms_file).save({"console_url": "", "rules": []})  # settings alone don't count
    DeviceStore(bridge.devices_file).save([])
    bridge.start()
    entry = bridge.entry()
    assert entry["enabled"] is False and entry["state"] == "off" and entry["error"] is None
    assert sensor_threads() == [] and bridge.clients == []
    for method, path, body in (
        ("GET", "/api/esphome", None),
        ("POST", "/api/esphome/devices", {"host": "192.0.2.11", "key": KEY}),
        ("DELETE", "/api/esphome/devices/ab12", None),
        ("GET", "/api/esphome/alarms", None),
        ("PUT", "/api/esphome/alarms/settings", {"console_url": "192.0.2.1"}),
        ("POST", "/api/esphome/alarms/rules", {}),
        ("PUT", "/api/esphome/alarms/rules/r1", {}),
        ("DELETE", "/api/esphome/alarms/rules/r1", None),
        ("POST", "/api/esphome/alarms/rules/r1/test", None),
    ):
        assert call(bridge.app, method, path, body) == (409, OFF_DETAIL), (method, path)
    assert "modules" not in json.loads(bridge.settings_file.read_text())
    assert bridge.clients == []

    assert bridge.switch(True)["state"] == "running"
    status, dev = call(bridge.app, "POST", "/api/esphome/devices", {"host": "192.0.2.11", "key": KEY})
    assert status == 200 and dev["name"] == "Virtual sensors"


def test_off_and_on_again_while_running(bridge, protect):  # noqa: F811
    _existing_installation(bridge, protect.console)
    bridge.start()
    bridge.connected()
    first = bridge.clients[-1]

    for _ in range(3):
        entry = bridge.switch(False)
        assert entry["enabled"] is False and entry["state"] == "off"
        assert sensor_threads() == []
        assert all(c.disconnected for c in bridge.clients)
        assert call(bridge.app, "GET", "/api/esphome") == (409, OFF_DETAIL)

        assert bridge.switch(True)["state"] == "running"
        bridge.connected()
        assert bridge.clients[-1] is not first
        assert sorted(sensor_threads()) == ["esphome", "protect-alarms"]

    _trigger_motion(bridge)
    wait_for(lambda: bridge.module.alarms.history() and bridge.module.alarms.history()[0]["status"] == "sent")
    assert len(protect.requests) == 1 and len(bridge.module.alarms.history()) == 1  # one webhook: the listener was not added twice


def test_the_switch_survives_a_restart(bridge, protect):  # noqa: F811
    _existing_installation(bridge, protect.console)
    bridge.start()
    bridge.switch(False)
    bridge.start()
    assert bridge.entry()["enabled"] is False and bridge.entry()["state"] == "off"
    assert sensor_threads() == []


def test_switching_off_ends_a_device_check_in_flight(bridge):
    connecting = threading.Event()

    class Hanging(FakeClient):
        async def connect(self, on_stop=None, login=False):
            connecting.set()
            await asyncio.sleep(60)

    bridge.client_factory = lambda dev: bridge.clients.append(Hanging(dev)) or bridge.clients[-1]
    bridge.start()
    bridge.switch(True)
    answer = []
    t = threading.Thread(target=lambda: answer.append(
        call(bridge.app, "POST", "/api/esphome/devices", {"host": "192.0.2.11", "key": KEY})))
    t.start()
    assert connecting.wait(5)
    assert bridge.switch(False)["state"] == "off"
    t.join(5)
    assert answer and answer[0][0] == 502 and "stopped" in answer[0][1]["detail"]
    assert bridge.clients[-1].disconnected and sensor_threads() == []


def test_switching_off_drops_a_webhook_in_flight(bridge, protect):  # noqa: F811
    _existing_installation(bridge, protect.console, webhook_id="slow")
    bridge.start()
    bridge.connected()
    _trigger_motion(bridge)
    wait_for(lambda: len(protect.requests) == 1)
    bridge.switch(False)
    assert sensor_threads() == [] and bridge.module.alarms.sender.pending == 0
    assert bridge.module.alarms.history()[0]["status"] == "failed"
    assert "stopped" in bridge.module.alarms.history()[0]["error"]


def test_one_half_failing_leaves_the_other_running(bridge, monkeypatch):
    DeviceStore(bridge.devices_file).save([DEVICE])

    def broken(self):
        raise RuntimeError("no sender")

    monkeypatch.setattr(ProtectAlarms, "start", broken)
    bridge.start()
    entry = bridge.entry()
    assert entry["state"] == "error" and entry["error"] == "Sensors could not start: alarm triggers: no sender."
    bridge.connected()


def test_api_errors(bridge):
    bridge.start()
    assert call(bridge.app, "POST", "/api/modules/nope", {"enabled": True})[0] == 404
    for body in (None, {}, {"enabled": "true"}, {"enabled": 1}, [True]):
        status, answer = call(bridge.app, "POST", "/api/modules/sensors", body)
        assert status == 400, (body, answer)
    assert bridge.entry()["enabled"] is False


# ---------- Web/app.py ----------
def test_app_wires_the_modules(tmp_path, monkeypatch):
    registry = webapp.module_registry
    assert registry.get("sensors") is webapp.sensors_module
    from Unifi import wss_manager

    assert wss_manager._camera_features_hook == registry.camera_features
    operations = webapp.app.openapi()["paths"]
    paths = set(operations)
    assert {"/api/modules", "/api/modules/{module_id}", "/api/esphome", "/api/esphome/alarms"} <= paths
    # every ESPHome and alarm route of the real app is behind the switch
    monkeypatch.setattr(registry, "is_enabled", lambda module_id: False)
    checked = 0
    for route, methods in operations.items():
        if route.startswith("/api/esphome"):
            path = route.replace("{dev_id}", "x").replace("{rule_id}", "x")
            for method in methods:
                assert call(webapp.app, method.upper(), path, {}) == (409, OFF_DETAIL), (method, path)
                checked += 1
    assert checked == 9
    startup = [h.__name__ for h in webapp.app.router.on_startup]
    assert startup.index("modules_start") < startup.index("unifi_restore_services")


def test_startup_survives_a_broken_module(monkeypatch):
    def broken():
        raise RuntimeError("boom")

    monkeypatch.setattr(webapp.module_registry, "start_all", broken)
    webapp.modules_start()
