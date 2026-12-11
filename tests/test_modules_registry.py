"""Optional modules: the interface and the registry in Modules/registry.py, and the feature hook (docs/modules.md)."""
import logging
import threading

import pytest

from Modules.registry import SCOPE_BRIDGE, SCOPE_CAMERA, Module, ModuleRegistry
from Unifi import wss_manager
from Unifi.utils.settings_manager import SettingsManager


def test_a_plain_module_is_off_and_changes_nothing():
    m = Module()
    features = {"smartDetect": ["person"]}
    assert m.default_enabled() is False and m.scope == SCOPE_BRIDGE
    m.start()
    m.stop()
    m.stop()
    assert m.camera_features({}, features) == {"smartDetect": ["person"]}


class Fake(Module):
    id = "fake"
    name = "Fake"
    description = "For tests"
    scope = SCOPE_CAMERA

    def __init__(self, default=False, fail=()):
        self.default = default
        self.fail = set(fail)  # method names that raise
        self.calls = []

    def _call(self, name):
        self.calls.append(name)
        if name in self.fail:
            raise RuntimeError(f"{name} boom.\nsecond line")

    def default_enabled(self):
        self._call("default_enabled")
        return self.default

    def start(self):
        self._call("start")

    def stop(self):
        self._call("stop")

    def camera_features(self, settings, features):
        self._call("camera_features")
        features["fake"] = settings.get("fake", True)
        return features


@pytest.fixture
def store(tmp_path):
    return SettingsManager(tmp_path / "web_settings.json", defaults={"autostart_services": True})


def make(store, **kw):
    registry = ModuleRegistry(store)
    module = registry.register(Fake(**kw))
    return registry, module


def test_off_by_default_runs_nothing_and_stores_nothing(store):
    registry, module = make(store)
    registry.start_all()
    assert registry.entry("fake") == {"id": "fake", "name": "Fake", "description": "For tests", "scope": "camera",
                                      "enabled": False, "state": "off", "error": None}
    features = {"mic": True}
    assert registry.camera_features({}, features) is features
    assert module.calls == ["default_enabled"]
    assert store.get("modules") is None


def test_a_true_default_starts_and_is_stored(store):
    registry, module = make(store, default=True)
    registry.start_all()
    assert registry.entries()[0]["state"] == "running" and registry.is_enabled("fake")
    assert store.get("modules.fake.enabled") is True
    # the next start uses the stored switch, even if the module's data is gone by then
    registry, module = make(SettingsManager(store.settings_path), default=False)
    registry.start_all()
    assert module.calls == ["start"] and registry.is_enabled("fake")


def test_a_stored_off_beats_a_true_default(store):
    store.set("modules.fake.enabled", False)
    registry, module = make(store, default=True)
    registry.start_all()
    assert module.calls == [] and registry.entry("fake")["state"] == "off"


def test_switch_on_off_on(store):
    registry, module = make(store)
    registry.start_all()
    assert registry.set_enabled("fake", True)["state"] == "running"
    assert registry.camera_features({}, {})["fake"] is True
    registry.set_enabled("fake", True)  # already running: no second start
    entry = registry.set_enabled("fake", False)
    assert entry["enabled"] is False and entry["state"] == "off"
    assert registry.camera_features({}, {"mic": True}) == {"mic": True}
    registry.set_enabled("fake", False)
    assert registry.set_enabled("fake", True)["state"] == "running"
    assert [c for c in module.calls if c in ("start", "stop")] == ["start", "stop", "start"]
    assert store.get("modules.fake.enabled") is True


def test_unknown_module(store):
    registry, _ = make(store)
    assert registry.get("nope") is None and registry.is_enabled("nope") is False
    with pytest.raises(KeyError):
        registry.set_enabled("nope", True)
    with pytest.raises(ValueError):
        registry.register(Fake())


def test_start_raises(store, caplog):
    registry, module = make(store, default=True, fail={"start"})
    with caplog.at_level(logging.ERROR, logger="modules"):
        registry.start_all()
    entry = registry.entry("fake")
    assert entry["enabled"] is True and entry["state"] == "error"
    assert entry["error"] == "Fake could not start: start boom."
    assert "could not start" in caplog.text
    assert registry.camera_features({}, {"mic": True}) == {"mic": True}  # never started: adds nothing
    module.fail.clear()
    assert registry.set_enabled("fake", True)["state"] == "running"  # switching on again retries
    assert module.calls[-2:] == ["stop", "start"]


def test_stop_raises(store):
    registry, module = make(store, default=True, fail={"stop"})
    registry.start_all()
    entry = registry.set_enabled("fake", False)
    assert entry["enabled"] is False and entry["state"] == "error"
    assert entry["error"] == "Fake did not stop cleanly: stop boom."
    assert registry.camera_features({}, {"mic": True}) == {"mic": True}
    module.fail.clear()
    assert registry.set_enabled("fake", False)["state"] == "off"


def test_camera_features_raises(store):
    registry, _ = make(store, default=True, fail={"camera_features"})
    registry.start_all()
    features = {"mic": True}
    assert registry.camera_features({}, features) == {"mic": True}
    entry = registry.entry("fake")
    assert entry["state"] == "error" and "camera features" in entry["error"]


@pytest.mark.parametrize("answer", [None, [], {"x": object()}])
def test_camera_features_answers_that_cannot_be_sent_are_dropped(store, answer):
    registry, module = make(store, default=True)
    module.camera_features = lambda settings, features: answer
    registry.start_all()
    assert registry.camera_features({}, {"mic": True}) == {"mic": True}
    assert registry.entry("fake")["state"] == "error"


def test_a_failing_module_leaves_the_others_alone(store):
    registry, _ = make(store, default=True, fail={"camera_features"})

    class Other(Fake):
        id = "other"

        def camera_features(self, settings, features):
            features["other"] = True
            return features

    registry.register(Other(default=True))
    registry.start_all()
    assert registry.camera_features({}, {}) == {"other": True}


def test_default_enabled_raises_or_exits(store):
    registry, _ = make(store, fail={"default_enabled"})
    registry.start_all()
    assert registry.entry("fake")["enabled"] is False and registry.entry("fake")["state"] == "error"

    registry, module = make(SettingsManager(store.settings_path), default=True)

    def exit_():
        raise SystemExit(1)

    module.start = exit_
    registry.start_all()
    assert registry.entry("fake")["state"] == "error"


def test_a_slow_stop_does_not_block_cameras_or_the_list(store):
    registry, module = make(store, default=True)
    registry.start_all()
    entered, release = threading.Event(), threading.Event()

    def slow_stop():
        entered.set()
        release.wait(5)

    module.stop = slow_stop
    t = threading.Thread(target=registry.set_enabled, args=("fake", False))
    t.start()
    try:
        assert entered.wait(5)
        assert registry.camera_features({}, {"mic": True}) == {"mic": True}
        assert registry.entries()[0]["enabled"] is False
    finally:
        release.set()
        t.join(5)


# ---------- the feature hook ----------
def _protocol(settings):
    p = wss_manager.WssProtocol.__new__(wss_manager.WssProtocol)
    p.settings, p.log = settings, logging.getLogger("test")
    return p


@pytest.fixture
def no_hook():
    before = wss_manager._camera_features_hook
    wss_manager.set_camera_features_hook(None)
    yield
    wss_manager.set_camera_features_hook(before)


def test_core_features_with_and_without_a_hook(store, no_hook):
    camera = _protocol({"device.features": {"mic": True}})
    plain = camera._camera_features()
    assert plain["mic"] is True and "fake" not in plain

    registry, _ = make(store)
    wss_manager.set_camera_features_hook(registry.camera_features)
    assert camera._camera_features() == plain  # module off: exactly as before
    registry.set_enabled("fake", True)
    assert camera._camera_features() == {**plain, "fake": True}


def test_a_failing_hook_does_not_reach_the_camera(no_hook):
    camera = _protocol({"device.features": {"mic": True}})
    plain = camera._camera_features()

    def broken(settings, features):
        features.clear()
        raise RuntimeError("boom")

    wss_manager.set_camera_features_hook(broken)
    assert camera._camera_features() == plain
    wss_manager.set_camera_features_hook(lambda s, f: None)
    assert camera._camera_features() == plain
