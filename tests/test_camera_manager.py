"""Many cameras on one IP (Bridge Phase 1): one adoption slot, connection-only once adopted."""
import json
from types import SimpleNamespace

import pytest

from Web.camera_manager import CameraManager, CameraManagerError


class FakeSettings(dict):
    def get(self, key, default=None):
        node = self
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def update(self, d):
        for k, v in d.items():
            self[k] = v


class FakeService:
    def __init__(self, calls, name):
        self.calls, self.name = calls, name

    def start(self):
        self.calls.append(f"{self.name}.start")
        return True

    def stop(self):
        self.calls.append(f"{self.name}.stop")
        return True


class FakeWss(FakeService):
    def __init__(self, calls, name):
        super().__init__(calls, name)
        self._manager = SimpleNamespace(is_connected=lambda: self.connected)
        self.connected = False


class FakeRuntime:
    def __init__(self, path, calls):
        self.settings = FakeSettings(json.loads(path.read_text()))
        self.calls = calls
        n = path.name.split("_")[0]
        self.discovery_service = FakeService(calls, f"{n}.discovery")
        self.api_service = FakeService(calls, f"{n}.api443")
        self.upload_service = FakeService(calls, f"{n}.upload")
        self.wss_service = FakeWss(calls, f"{n}.wss")

    def _start_uptime(self):
        pass

    def stop_all(self):
        self.calls.append("stop_all")

    def status(self):
        return SimpleNamespace(api=SimpleNamespace(running=True))


class Store(dict):
    def update(self, d):
        super().update(d)


def _cam(tmp_path, name, adopted):
    data = {"device": {"mac": name, "name": name}}
    if adopted:
        data["management"] = {"token": "tok-" + name}
    (tmp_path / f"{name}_Settings.json").write_text(json.dumps(data))
    return f"{name}_Settings.json"


def _manager(tmp_path, calls, store=None):
    uploads = []
    m = CameraManager(tmp_path, lambda p: FakeRuntime(p, calls), store,
                      upload_service_factory=lambda: uploads.append(1) or FakeService(calls, "shared.upload"))
    m._ensure_watcher = lambda: None  # no background thread in tests
    return m, uploads


def test_adopted_cameras_run_connection_only_together(tmp_path):
    calls = []
    a, b = _cam(tmp_path, "A", True), _cam(tmp_path, "B", True)
    m, uploads = _manager(tmp_path, calls)
    m.start(a)
    m.start(b)
    assert "A.wss.start" in calls and "B.wss.start" in calls
    assert not [c for c in calls if "discovery" in c or "api443" in c]  # 10001/443 not needed
    assert uploads == [1]  # one shared upload server for the container
    assert m.slot is None


def test_only_one_camera_can_hold_the_adoption_slot(tmp_path):
    calls = []
    n1, n2 = _cam(tmp_path, "N1", False), _cam(tmp_path, "N2", False)
    m, _ = _manager(tmp_path, calls)
    m.start(n1)
    assert m.slot == n1 and "N1.discovery.start" in calls and "N1.api443.start" in calls
    with pytest.raises(CameraManagerError, match="busy"):
        m.start(n2)


def test_slot_is_released_after_adoption_and_next_camera_can_adopt(tmp_path):
    calls = []
    n1, n2 = _cam(tmp_path, "N1", False), _cam(tmp_path, "N2", False)
    m, _ = _manager(tmp_path, calls)
    m.start(n1)
    rt = m.runtimes[n1]
    assert m.release_slot_if_adopted() is False  # not adopted yet
    rt.settings["management"] = {"token": "new"}  # Protect adopted it (443 stored the token)
    rt.wss_service.connected = True
    assert m.release_slot_if_adopted() is True
    assert "N1.discovery.stop" in calls and "N1.api443.stop" in calls
    assert m.slot is None
    m.start(n2)  # next camera gets the slot
    assert m.slot == n2


def test_stopping_the_slot_camera_frees_the_slot(tmp_path):
    n1 = _cam(tmp_path, "N1", False)
    m, _ = _manager(tmp_path, [])
    m.start(n1)
    m.stop(n1)
    assert m.slot is None


def test_restore_starts_running_cameras_adopted_first(tmp_path):
    calls, store = [], Store()
    a, n = _cam(tmp_path, "A", True), _cam(tmp_path, "N", False)
    m, _ = _manager(tmp_path, calls, store)
    m.start(n)
    m.start(a)
    m2, _ = _manager(tmp_path, [], store)
    assert m2.restore() == [a, n]


def test_bad_filename_is_refused(tmp_path):
    m, _ = _manager(tmp_path, [])
    for bad in ("../x_Settings.json", "x.json", "missing_Settings.json"):
        with pytest.raises(CameraManagerError):
            m.start(bad)


def test_list_shows_stopped_cameras_with_last_error(tmp_path):
    store = Store()
    a, n = _cam(tmp_path, "A", True), _cam(tmp_path, "N", False)
    m, _ = _manager(tmp_path, [], store)
    m.start(a)
    store.update({f"manager.{n}.last_error": "boom"})
    items = {c["settings"]: c for c in m.list()}
    assert items[a]["running"] is True and items[a]["adopted"] is True
    assert items[n]["running"] is False and items[n]["adopted"] is False
    assert items[n]["last_error"] == "boom"


def test_list_prefers_the_protect_name(tmp_path):
    (tmp_path / "X_Settings.json").write_text(json.dumps({"name": "Test Camera", "device": {"name": "G4 Dome", "mac": "X"}}))
    m, _ = _manager(tmp_path, [])
    assert m.list()[0]["name"] == "Test Camera"
    m.start("X_Settings.json")
    assert m.list()[0]["name"] == "Test Camera"


def test_start_reports_the_bridge_ip_as_camera_host(tmp_path):
    data = {"device": {"mac": "M", "host": "192.0.2.5"},
            "management": {"token": "t", "connectionHost": "192.0.2.1:7442"}}
    (tmp_path / "M_Settings.json").write_text(json.dumps(data))
    seen = []
    m = CameraManager(tmp_path, lambda p: FakeRuntime(p, []), None,
                      host_ip_resolver=lambda host: seen.append(host) or "192.0.2.3")
    m._ensure_watcher = lambda: None
    m.start("M_Settings.json")
    assert seen == ["192.0.2.1"]
    assert m.runtimes["M_Settings.json"].settings["device.host"] == "192.0.2.3"


def test_restart_reconnects_a_running_camera(tmp_path):
    calls = []
    a = _cam(tmp_path, "A", True)
    m, _ = _manager(tmp_path, calls)
    m.start(a)
    calls.clear()
    out = m.restart(a)
    assert "stop_all" in calls and "A.wss.start" in calls  # old connection closed, new one opened
    assert out["running"] is True
