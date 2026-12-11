"""ESPHome groundwork: entity -> Protect sensor mapping (Unifi/esphome_map.py) and the device state
handling of Web/esphome_bridge.py, with a fake native-API client (no network)."""
import asyncio
import json
import os
import stat
import time

import pytest
from aioesphomeapi import (BinarySensorInfo, BinarySensorState, ButtonInfo, DeviceInfo, Event, EventInfo, SensorInfo,
                           SensorState, SwitchInfo, SwitchState)
from aioesphomeapi.core import InvalidEncryptionKeyAPIError
from fastapi import HTTPException

from Unifi.esphome_map import (entity_kind, map_entity, reading_for, readings, state_value, valid_host, valid_key)
from Web.esphome_bridge import DeviceLive, DeviceStore, EsphomeBridge, build_router, describe_error

KEY = "px7tsbK3C7bpXHr2OevEV2ZMg/FXNTw6pMCH5YqcErs="  # test-only key (base64 of 32 bytes)

ENTITIES = [
    BinarySensorInfo(key=1, object_id="door", name="Door", device_class="door"),
    BinarySensorInfo(key=2, object_id="motion", name="Motion", device_class="motion"),
    BinarySensorInfo(key=3, object_id="water_leak", name="Water leak", device_class="moisture"),
    BinarySensorInfo(key=4, object_id="tamper", name="Tamper", device_class="tamper"),
    SensorInfo(key=5, object_id="temperature", name="Temperature", device_class="temperature", unit_of_measurement="°C",
               accuracy_decimals=2),
    SensorInfo(key=6, object_id="humidity", name="Humidity", device_class="humidity", unit_of_measurement="%"),
    SensorInfo(key=7, object_id="illuminance", name="Illuminance", device_class="illuminance", unit_of_measurement="lx"),
    SensorInfo(key=8, object_id="battery", name="Battery", device_class="battery", unit_of_measurement="%"),
    EventInfo(key=9, object_id="button", name="Button", device_class="button", event_types=["press", "double_press", "long_press"]),
    SwitchInfo(key=10, object_id="siren", name="Siren"),
]
INITIAL = [
    BinarySensorState(key=1, state=False), BinarySensorState(key=2, state=False), BinarySensorState(key=3, state=False),
    BinarySensorState(key=4, state=False), SensorState(key=5, state=21.0), SensorState(key=6, state=45.0),
    SensorState(key=7, state=120.0), SensorState(key=8, state=100.0), SwitchState(key=10, state=False),
]


# ---------- pure mapping ----------
@pytest.mark.parametrize("kind,dc,reading,field", [
    ("binary_sensor", "door", "hall", "isOpened"),
    ("binary_sensor", "window", "hall", "isOpened"),
    ("binary_sensor", "garage_door", "accYHi", "isOpened"),
    ("binary_sensor", "motion", "pir", "isMotionDetected"),
    ("binary_sensor", "occupancy", "pir", "isMotionDetected"),
    ("binary_sensor", "moisture", "wdet", "leakDetectedAt"),
    ("binary_sensor", "tamper", "tamper", "tamperingDetectedAt"),
    ("binary_sensor", "smoke", "alrmSmoke", "smokeStatus.smokeAlarm"),
    ("binary_sensor", "battery", "batteryLow", "wirelessConnectionState.batteryStatus.isLow"),
    ("sensor", "temperature", "temp", "stats.temperature.value"),
    ("sensor", "humidity", "hum", "stats.humidity.value"),
    ("sensor", "illuminance", "als", "stats.light.value"),
    ("sensor", "battery", "battery", "wirelessConnectionState.batteryStatus.percentage"),
])
def test_map_entity(kind, dc, reading, field):
    m = map_entity(kind, dc)
    assert m["reading"] == reading and m["field"] == field


def test_button_event_and_unmapped():
    assert map_entity("event", "button")["reading"] == "button"
    assert map_entity("event", "", ["double_press"])["reading"] == "button"
    assert map_entity("event", "", ["ring"]) is None
    assert map_entity("binary_sensor", "") is None
    assert map_entity("sensor", "voltage") is None
    assert map_entity("switch", "") is None
    assert map_entity("button", "") is None


def test_entity_kind_from_aioesphomeapi_classes():
    assert [entity_kind(e) for e in (ENTITIES[0], ENTITIES[4], ENTITIES[8], ENTITIES[9], ButtonInfo())] == [
        "binary_sensor", "sensor", "event", "switch", "button"]


def test_state_value():
    assert state_value("binary_sensor", BinarySensorState(key=1, state=True)) is True
    assert state_value("binary_sensor", BinarySensorState(key=1, state=True, missing_state=True)) is None
    assert state_value("sensor", SensorState(key=5, state=float("nan"))) is None
    assert state_value("sensor", SensorState(key=5, state=22.5)) == 22.5
    assert state_value("event", Event(key=9, event_type="long_press")) == "long_press"
    assert state_value("sensor", None) is None


def test_reading_for_conversions():
    assert reading_for(map_entity("sensor", "temperature"), 68.0, "°F") == {"temp": 20.0}
    assert reading_for(map_entity("event", "button"), "double_press") == {"button": True, "buttonEvent": "doublePress"}
    assert reading_for(map_entity("event", "button"), "long_press") == {"button": True, "buttonEvent": "longPress"}
    assert reading_for(map_entity("binary_sensor", "door"), True) == {"hall": True}
    assert reading_for(None, True) == {} and reading_for(map_entity("binary_sensor", "door"), None) == {}


def test_readings_combines_device():
    ents = [
        {"mapping": map_entity("binary_sensor", "door"), "value": False},
        {"mapping": map_entity("binary_sensor", "window"), "value": True},
        {"mapping": map_entity("sensor", "temperature"), "value": 21.456, "unit": "°C"},
        {"mapping": map_entity("event", "button"), "value": "press", "fresh": False},
        {"mapping": None, "value": True},
    ]
    assert readings(ents) == {"hall": True, "temp": 21.46}
    ents[3]["fresh"] = True
    assert readings(ents)["buttonEvent"] == "press"


def test_validators():
    assert valid_key(KEY)
    assert not valid_key("") and not valid_key("not-base64!") and not valid_key("c2hvcnQ=")
    assert valid_host("192.0.2.11") and valid_host("virtual-sensors.local")
    assert not valid_host("") and not valid_host("http://x") and not valid_host("a b") and not valid_host("x:6053")


def test_describe_error_has_no_key():
    assert describe_error(InvalidEncryptionKeyAPIError("bad", "virtual-sensors")) == "wrong encryption key"
    assert describe_error(asyncio.TimeoutError()) == "timed out"
    assert describe_error(ConnectionRefusedError(111, "Connection refused")) == "Connection refused"
    wrapped = RuntimeError("Error connecting to [AddrInfo(...)]: [Errno 113] Connect call failed ('192.0.2.13', 6053)")
    assert describe_error(wrapped) == os.strerror(113)


# ---------- fake native API client ----------
class FakeClient:
    """Stands in for aioesphomeapi.APIClient. `fail` raises on connect; `push` sends a state."""

    instances = []

    def __init__(self, dev, fail=None, entities=ENTITIES, initial=INITIAL):
        self.dev, self.fail, self.entities, self.initial = dev, fail, entities, initial
        self.on_stop = self.cb = None
        self.loop = None
        self.disconnected = False
        FakeClient.instances.append(self)

    async def connect(self, on_stop=None, login=False):
        if self.fail:
            raise self.fail
        self.on_stop, self.loop = on_stop, asyncio.get_running_loop()

    async def device_info(self):
        return DeviceInfo(name="virtual-sensors", friendly_name="Virtual sensors", mac_address="00:00:5E:00:53:0B",
                          esphome_version="2026.10.2")

    async def list_entities_services(self):
        return list(self.entities), []

    def subscribe_states(self, cb):
        self.cb = cb
        for st in self.initial:
            cb(st)

    def push(self, st):
        self.loop.call_soon_threadsafe(self.cb, st)

    def drop(self):
        """The device goes away (as aioesphomeapi reports it: on_stop(expected=False))."""
        asyncio.run_coroutine_threadsafe(self.on_stop(False), self.loop)

    async def disconnect(self):
        self.disconnected = True
        if self.on_stop:
            await self.on_stop(True)


def wait_for(cond, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    raise AssertionError("condition not met")


@pytest.fixture
def path(tmp_path):
    return tmp_path / "data" / "esphome_devices.json"


# ---------- storage ----------
def test_store_writes_mode_600(path):
    store = DeviceStore(path)
    store.save([{"id": "a1", "host": "192.0.2.11", "port": 6053, "key": KEY}])
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert store.load()[0]["key"] == KEY
    assert [p.name for p in path.parent.iterdir()] == ["esphome_devices.json"]


def test_store_missing_or_broken_file(path):
    assert DeviceStore(path).load() == []
    path.parent.mkdir(parents=True)
    path.write_text("{broken")
    assert DeviceStore(path).load() == []


# ---------- state handling ----------
def test_session_maps_entities_and_follows_states(path):
    bridge = EsphomeBridge(path, client_factory=lambda dev: FakeClient(dev))
    live = DeviceLive()

    async def run():
        task = asyncio.create_task(bridge.session({"host": "h", "port": 6053, "key": KEY}, live))
        await asyncio.sleep(0.05)
        client = FakeClient.instances[-1]
        assert live.state == "connected" and live.info["esphome_version"] == "2026.10.2"
        client.cb(BinarySensorState(key=1, state=True))
        client.cb(Event(key=9, event_type="double_press"))
        client.cb(SensorState(key=5, state=22.250000476837158))  # float32 noise is rounded to accuracy_decimals
        client.cb(BinarySensorState(key=99, state=True))  # unknown key: ignored
        snap = live.snapshot(time.time())
        await client.on_stop(False)
        assert await task is True
        return snap

    snap = asyncio.run(run())
    by_name = {e["name"]: e for e in snap["entities"]}
    assert by_name["Door"]["value"] is True and by_name["Door"]["mapping"]["reading"] == "hall"
    assert by_name["Temperature"]["value"] == 22.25
    assert by_name["Button"]["value"] == "double_press" and by_name["Button"]["fresh"]
    assert by_name["Siren"]["mapping"] is None and "output" in by_name["Siren"]["unmapped"]
    assert snap["mapped"] == 9 and snap["unmapped"] == 1
    assert snap["entities"][-1]["name"] == "Siren"  # unmapped last
    assert snap["readings"] == {"hall": True, "pir": False, "wdet": False, "tamper": False, "temp": 22.25, "hum": 45.0,
                                "als": 120.0, "battery": 100.0, "button": True, "buttonEvent": "doublePress"}


def test_add_device_validates_and_never_returns_key(path):
    bridge = EsphomeBridge(path, client_factory=lambda dev: FakeClient(dev))
    with pytest.raises(ValueError):
        bridge.add_device("192.0.2.11", "short")
    with pytest.raises(ValueError):
        bridge.add_device("bad host", KEY)
    dev = bridge.add_device("192.0.2.11", KEY)
    assert dev["name"] == "Virtual sensors" and dev["encrypted"] is True
    assert KEY not in json.dumps(bridge.snapshot())
    assert FakeClient.instances[-1].disconnected  # the probe connection is closed again
    with pytest.raises(ValueError, match="already added"):
        bridge.add_device("192.0.2.11", KEY)
    assert DeviceStore(path).load()[0]["key"] == KEY


def test_add_device_connection_failure_is_not_stored(path):
    bridge = EsphomeBridge(path, client_factory=lambda dev: FakeClient(dev, fail=InvalidEncryptionKeyAPIError("x", "y")))
    with pytest.raises(ConnectionError, match="wrong encryption key"):
        bridge.add_device("192.0.2.11", KEY)
    assert bridge.snapshot()["devices"] == [] and not path.exists()


def test_background_thread_reconnects_and_remove_stops(path):
    attempts = []

    def factory(dev):
        attempts.append(1)
        return FakeClient(dev, fail=ConnectionRefusedError(111, "Connection refused") if len(attempts) == 2 else None)

    bridge = EsphomeBridge(path, client_factory=factory, backoff=(0.01,))
    bridge.start()
    try:
        dev = bridge.add_device("192.0.2.11", KEY)  # attempt 1: probe
        state = lambda: bridge.device_snapshot(dev["id"])["state"]
        # attempt 2 fails (refused) and is retried; attempt 3 connects
        wait_for(lambda: state() == "connected")
        client = FakeClient.instances[-1]
        client.push(BinarySensorState(key=2, state=True))
        wait_for(lambda: next(e for e in bridge.device_snapshot(dev["id"])["entities"] if e["name"] == "Motion")["value"])
        client.drop()  # link lost -> reconnect
        wait_for(lambda: len(attempts) >= 4 and state() == "connected")
        assert bridge.remove_device(dev["id"]) and not bridge.remove_device(dev["id"])
        wait_for(lambda: FakeClient.instances[-1].disconnected)
        assert bridge.snapshot()["devices"] == [] and DeviceStore(path).load() == []
    finally:
        bridge.stop()


def test_restart_loads_saved_devices(path):
    DeviceStore(path).save([{"id": "ab12", "host": "192.0.2.11", "port": 6053, "key": KEY, "name": "Virtual sensors"}])
    bridge = EsphomeBridge(path, client_factory=lambda dev: FakeClient(dev), backoff=(0.01,))
    bridge.start()
    try:
        wait_for(lambda: bridge.device_snapshot("ab12")["state"] == "connected")
    finally:
        bridge.stop()


# ---------- API ----------
def _endpoint(router, path, method):
    for r in router.routes:
        if r.path == path and method in r.methods:
            return r.endpoint
    raise AssertionError(f"{method} {path} not found")


def test_router(path):
    bridge = EsphomeBridge(path, client_factory=lambda dev: FakeClient(dev))
    router = build_router(bridge)
    add = _endpoint(router, "/api/esphome/devices", "POST")
    with pytest.raises(HTTPException) as e:
        add({"host": "192.0.2.11", "key": "nope"})
    assert e.value.status_code == 400
    dev = add({"host": "192.0.2.11", "key": KEY, "name": "Hall"})
    assert dev["name"] == "Hall"
    listing = _endpoint(router, "/api/esphome", "GET")()
    assert [d["id"] for d in listing["devices"]] == [dev["id"]] and KEY not in json.dumps(listing)
    delete = _endpoint(router, "/api/esphome/devices/{dev_id}", "DELETE")
    assert delete(dev["id"]) == {"removed": dev["id"]}
    with pytest.raises(HTTPException) as e:
        delete(dev["id"])
    assert e.value.status_code == 404

    bad = build_router(EsphomeBridge(path, client_factory=lambda d: FakeClient(d, fail=OSError(113, "No route to host"))))
    with pytest.raises(HTTPException) as e:
        _endpoint(bad, "/api/esphome/devices", "POST")({"host": "192.0.2.99", "key": KEY})
    assert e.value.status_code == 502 and "No route to host" in e.value.detail


def test_router_without_bridge():
    router = build_router(None)
    assert _endpoint(router, "/api/esphome", "GET")()["devices"] == []
    with pytest.raises(HTTPException) as e:
        _endpoint(router, "/api/esphome/devices", "POST")({"host": "x", "key": KEY})
    assert e.value.status_code == 503
