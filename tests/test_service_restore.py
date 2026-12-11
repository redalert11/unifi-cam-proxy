"""Unit tests for Web/service_restore.py (no services, no network)."""

import logging

import pytest

from Unifi.utils.settings_manager import SettingsManager
from Web.service_restore import CAMERA, DISCOVERY, WSS, RestoreStep, plan_restore, restore_services

LOG = logging.getLogger("test.restore")


def _state(cameras=None, discovery_running=False, discovery_camera=""):
    return {
        "discovery": {"running": discovery_running, "camera": discovery_camera, "started_at": "", "last_error": ""},
        "cameras": cameras or {},
    }


class Harness:
    """Fake starters that record calls in order; individual calls can be made to raise."""

    def __init__(self, settings_dir, files=(), fail=None, camera_starts_discovery=False):
        for name in files:
            (settings_dir / name).write_text("{}", encoding="utf-8")
        self.settings_dir = settings_dir
        self.fail = fail or {}
        self.camera_starts_discovery = camera_starts_discovery
        self.calls = []
        self.errors = []
        self.discovery_on = False

    def _starter(self, kind):
        def start(filename):
            self.calls.append((kind, filename))
            exc = self.fail.get((kind, filename))
            if exc is not None:
                raise exc
            if kind == DISCOVERY or (kind == CAMERA and self.camera_starts_discovery):
                self.discovery_on = True

        return start

    def run(self, state, enabled=True):
        return restore_services(
            state,
            enabled=enabled,
            settings_dir=self.settings_dir,
            starters={CAMERA: self._starter(CAMERA), WSS: self._starter(WSS), DISCOVERY: self._starter(DISCOVERY)},
            discovery_running=lambda: self.discovery_on,
            record_error=lambda step, msg: self.errors.append((step.kind, step.filename, msg)),
            logger=LOG,
        )


def test_plan_orders_cameras_then_wss_then_discovery():
    state = _state(
        cameras={
            "B_Settings.json": {"status": "running", "wss": "running"},
            "A_Settings.json": {"status": "running", "wss": "stopped"},
            "C_Settings.json": {"status": "stopped", "wss": "running"},
            "D_Settings.json": {"status": "stopped"},
        },
        discovery_running=True,
        discovery_camera="A_Settings.json",
    )
    assert plan_restore(state) == [
        RestoreStep(CAMERA, "A_Settings.json"),
        RestoreStep(CAMERA, "B_Settings.json"),
        # no WSS step for B: its camera runtime already runs WSS (two would fight for the same MAC)
        RestoreStep(WSS, "C_Settings.json"),
        RestoreStep(DISCOVERY, "A_Settings.json"),
    ]


def test_plan_reads_the_nested_layout_settings_manager_writes(tmp_path):
    """process_state.json as the endpoints write it: file names are split on their dots."""
    store = SettingsManager(tmp_path / "process_state.json")
    store.update(
        {
            "cameras.A_Settings.json.status": "running",
            "cameras.A_Settings.json.wss": "running",
            "cameras.Cam.2_Settings.json.status": "running",
            "cameras.Old_Settings.json.status": "stopped",
            "discovery.running": True,
            "discovery.camera": "A_Settings.json",
        }
    )
    assert store.all()["cameras"]["A_Settings"]["json"]["status"] == "running"
    assert plan_restore(store.all()) == [
        RestoreStep(CAMERA, "A_Settings.json"),
        RestoreStep(CAMERA, "Cam.2_Settings.json"),
        RestoreStep(DISCOVERY, "A_Settings.json"),
    ]


@pytest.mark.parametrize("state", [{}, _state(), {"cameras": "junk", "discovery": None}, {"cameras": {"x": "y"}}])
def test_plan_nothing_running(state):
    assert plan_restore(state) == []


def test_restores_everything_in_order(tmp_path):
    h = Harness(tmp_path, files=["A_Settings.json", "B_Settings.json"])
    state = _state(
        cameras={
            "A_Settings.json": {"status": "running", "wss": "running"},
            "B_Settings.json": {"status": "stopped", "wss": "running"},
        },
        discovery_running=True,
        discovery_camera="B_Settings.json",
    )
    results = h.run(state)
    assert h.calls == [
        (CAMERA, "A_Settings.json"),
        (WSS, "B_Settings.json"),  # A's WSS runs inside its camera runtime
        (DISCOVERY, "B_Settings.json"),
    ]
    assert [r.outcome for r in results] == ["started"] * 3
    assert h.errors == []


def test_discovery_with_default_settings(tmp_path):
    h = Harness(tmp_path)
    h.run(_state(discovery_running=True, discovery_camera=""))
    assert h.calls == [(DISCOVERY, "")]


def test_discovery_skipped_when_camera_already_started_it(tmp_path):
    h = Harness(tmp_path, files=["A_Settings.json"], camera_starts_discovery=True)
    state = _state(
        cameras={"A_Settings.json": {"status": "running"}},
        discovery_running=True,
        discovery_camera="A_Settings.json",
    )
    results = h.run(state)
    assert h.calls == [(CAMERA, "A_Settings.json")]
    assert results[-1].step.kind == DISCOVERY and results[-1].outcome == "skipped"
    assert h.errors == []


def test_missing_settings_file_is_skipped_and_reported(tmp_path):
    h = Harness(tmp_path, files=["A_Settings.json"])
    state = _state(
        cameras={
            "Gone_Settings.json": {"status": "running", "wss": "running"},
            "A_Settings.json": {"status": "running"},
        },
        discovery_running=True,
        discovery_camera="Gone_Settings.json",
    )
    results = h.run(state)
    assert h.calls == [(CAMERA, "A_Settings.json")]
    outcomes = {(r.step.kind, r.step.filename): r.outcome for r in results}
    assert outcomes == {
        (CAMERA, "A_Settings.json"): "started",
        (CAMERA, "Gone_Settings.json"): "skipped",
        (DISCOVERY, "Gone_Settings.json"): "skipped",
    }
    assert {(kind, name) for kind, name, _ in h.errors} == {
        (CAMERA, "Gone_Settings.json"),
        (DISCOVERY, "Gone_Settings.json"),
    }
    assert all("no longer exists" in msg for _, _, msg in h.errors)


def test_failing_start_does_not_stop_the_others(tmp_path):
    class HTTPishError(Exception):
        def __init__(self, detail):
            super().__init__(detail)
            self.detail = detail

    h = Harness(
        tmp_path,
        files=["A_Settings.json", "B_Settings.json", "C_Settings.json"],
        fail={
            (CAMERA, "A_Settings.json"): RuntimeError("port 443 in use"),
            (WSS, "C_Settings.json"): HTTPishError("WSS failed to connect"),
        },
    )
    state = _state(
        cameras={
            "A_Settings.json": {"status": "running", "wss": "running"},
            "B_Settings.json": {"status": "running", "wss": "running"},
            "C_Settings.json": {"wss": "running"},
        },
        discovery_running=True,
    )
    results = h.run(state)  # must not raise
    assert h.calls == [
        (CAMERA, "A_Settings.json"),
        (CAMERA, "B_Settings.json"),
        (WSS, "C_Settings.json"),
        (DISCOVERY, ""),
    ]
    assert [r.outcome for r in results] == ["failed", "started", "failed", "started"]
    assert h.errors == [
        (CAMERA, "A_Settings.json", "port 443 in use"),
        (WSS, "C_Settings.json", "WSS failed to connect"),
    ]


def test_failing_record_error_is_swallowed(tmp_path):
    def boom(step, msg):
        raise OSError("disk full")

    results = restore_services(
        _state(discovery_running=True),
        enabled=True,
        settings_dir=tmp_path,
        starters={DISCOVERY: lambda f: (_ for _ in ()).throw(RuntimeError("bind failed"))},
        discovery_running=lambda: False,
        record_error=boom,
        logger=LOG,
    )
    assert [(r.outcome, r.error) for r in results] == [("failed", "bind failed")]


def test_disabled_starts_nothing(tmp_path):
    h = Harness(tmp_path, files=["A_Settings.json"])
    state = _state(
        cameras={"A_Settings.json": {"status": "running", "wss": "running"}},
        discovery_running=True,
    )
    assert h.run(state, enabled=False) == []
    assert h.calls == []
    assert h.errors == []


def test_no_second_wss_for_a_camera_that_is_restored():
    """Regression: camera runtime + separate WSS runtime for one file = two connections for one MAC;
    Protect kept closing them ("1008 superseded by newer connection for same device")."""
    state = _state(cameras={"00005E005301_Settings.json": {"status": "running", "wss": "running"}})
    assert plan_restore(state) == [RestoreStep(CAMERA, "00005E005301_Settings.json")]
