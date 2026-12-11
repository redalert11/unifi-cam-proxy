"""Optional modules on top of the camera core: the interface every module implements (docs/modules.md).

The core (Unifi/) never needs a module to run. ModuleRegistry holds the switches and states and guards every call
into a module. This file must stay light: the web app imports it at startup.
"""
from __future__ import annotations

import copy
import json
import logging
import threading
from typing import Any, Dict, List, Optional

log = logging.getLogger("modules")

SCOPE_BRIDGE = "bridge"  # one switch for the whole Bridge
SCOPE_CAMERA = "camera"  # the module's switch, then one per camera

STATE_OFF = "off"
STATE_RUNNING = "running"
STATE_ERROR = "error"

# A module must not take the process down, and some code here reports errors with sys.exit().
_GUARDED = (Exception, SystemExit)


class Module:
    """One optional module. A module that is off runs nothing and changes nothing a camera tells Protect."""

    id: str = ""
    name: str = ""
    description: str = ""
    scope: str = SCOPE_BRIDGE

    def default_enabled(self) -> bool:
        """The switch when nothing is stored yet."""
        return False

    def start(self) -> None:
        """Switched on, or the Bridge started with it on. May raise: the registry logs it and shows the error."""

    def stop(self) -> None:
        """Switched off: end every thread and connection. Safe to call twice."""

    def camera_features(self, settings: Dict[str, Any], features: Dict[str, Any]) -> Dict[str, Any]:
        """The features a camera declares to Protect, with this module's additions. Returns a new dict."""
        return features


def _sentence(name: str, what: str, exc: BaseException) -> str:
    """One plain line for the GUI."""
    lines = str(exc).strip().splitlines()
    reason = (lines[0] if lines else type(exc).__name__)[:160].rstrip(" .")
    return f"{name} {what}: {reason}."


class _Slot:
    def __init__(self, module: Module) -> None:
        self.module = module
        self.enabled: Optional[bool] = None  # the switch; None until read
        self.started = False  # start() succeeded and no stop() since
        self.state = STATE_OFF
        self.error: Optional[str] = None
        self.lock = threading.RLock()  # serialises switching this module


class ModuleRegistry:
    """The modules of this Bridge. `store` is the web settings (get/set with dotted keys); the switch of a module
    is `modules.<id>.enabled`.

    No method raises because of a module: an exception is logged and the module's state becomes `error`.
    """

    def __init__(self, store: Any) -> None:
        self.store = store
        self._slots: Dict[str, _Slot] = {}
        self._state_lock = threading.Lock()  # short; never held while calling a module

    def register(self, module: Module) -> Module:
        if not module.id or "." in module.id:
            raise ValueError(f"bad module id {module.id!r}")
        if module.id in self._slots:
            raise ValueError(f"module {module.id!r} is already registered")
        self._slots[module.id] = _Slot(module)
        return module

    def get(self, module_id: str) -> Optional[Module]:
        slot = self._slots.get(module_id)
        return slot.module if slot else None

    # ----- switches -----
    def is_enabled(self, module_id: str) -> bool:
        """The switch (not the state: a module that failed to start is still switched on). False if unknown."""
        slot = self._slots.get(module_id)
        return self._enabled(slot) if slot else False

    def _enabled(self, slot: _Slot) -> bool:
        if slot.enabled is None:
            with slot.lock:
                if slot.enabled is None:
                    slot.enabled = self._read_switch(slot)
        return slot.enabled

    def _read_switch(self, slot: _Slot) -> bool:
        key = f"modules.{slot.module.id}.enabled"
        try:
            stored = self.store.get(key)
        except Exception:  # noqa: BLE001
            log.exception("Cannot read %s", key)
            stored = None
        if isinstance(stored, bool):
            return stored
        try:
            enabled = bool(slot.module.default_enabled())
        except _GUARDED as exc:
            self._failed(slot, "could not decide whether to be on", exc)
            return False
        if enabled:
            # An installation that already uses the module keeps it on, whatever its data says later.
            try:
                self.store.set(key, True)
            except Exception:  # noqa: BLE001 - the default is decided again at the next start
                log.exception("Cannot store %s", key)
        return enabled

    def set_enabled(self, module_id: str, enabled: bool) -> Dict[str, Any]:
        """Store the switch and start or stop the module. Raises KeyError for an unknown id."""
        slot = self._slots[module_id]
        with slot.lock:
            self.store.set(f"modules.{module_id}.enabled", bool(enabled))  # first: if it fails, nothing changes
            slot.enabled = bool(enabled)
            if enabled:
                if not (slot.started and slot.state == STATE_RUNNING):
                    if slot.state == STATE_ERROR:
                        self._stop(slot)  # clear up what the failed run left before trying again
                    self._start(slot)
            elif slot.started or slot.state != STATE_OFF:
                self._stop(slot)
        return self.entry(module_id)

    # ----- lifecycle -----
    def start_all(self) -> None:
        """At Bridge start: start every module whose switch is on."""
        for slot in list(self._slots.values()):
            with slot.lock:
                if self._enabled(slot) and not slot.started:
                    self._start(slot)

    def _start(self, slot: _Slot) -> None:
        try:
            slot.module.start()
        except _GUARDED as exc:
            self._failed(slot, "could not start", exc)
            return
        with self._state_lock:
            slot.started, slot.state, slot.error = True, STATE_RUNNING, None

    def _stop(self, slot: _Slot) -> None:
        with self._state_lock:
            slot.started = False  # cameras stop getting its features right away
        try:
            slot.module.stop()
        except _GUARDED as exc:
            self._failed(slot, "did not stop cleanly", exc)
            return
        with self._state_lock:
            slot.state, slot.error = STATE_OFF, None

    def _failed(self, slot: _Slot, what: str, exc: BaseException) -> None:
        log.error("Module %s %s", slot.module.id, what, exc_info=exc)
        with self._state_lock:
            slot.state, slot.error = STATE_ERROR, _sentence(slot.module.name or slot.module.id, what, exc)

    # ----- what the web app and the core ask -----
    def entry(self, module_id: str) -> Dict[str, Any]:
        """One module as GET /api/modules shows it. Raises KeyError for an unknown id."""
        slot = self._slots[module_id]
        enabled = self._enabled(slot)
        module = slot.module
        with self._state_lock:
            return {"id": module.id, "name": module.name, "description": module.description, "scope": module.scope,
                    "enabled": enabled, "state": slot.state, "error": slot.error}

    def entries(self) -> List[Dict[str, Any]]:
        return [self.entry(module_id) for module_id in list(self._slots)]

    def camera_features(self, settings: Any, features: Dict[str, Any]) -> Dict[str, Any]:
        """The feature hook of Unifi/wss_manager.py: every running module may add to a camera's features.
        A module that raises (or answers with something that can't be sent) is skipped."""
        for slot in list(self._slots.values()):
            if not slot.started:
                continue
            try:
                added = slot.module.camera_features(settings, copy.deepcopy(features))
                if not isinstance(added, dict):
                    raise TypeError("camera_features() did not return a dict")
                json.dumps(added)
            except _GUARDED as exc:
                if slot.started:  # not switched off in the meantime
                    self._failed(slot, "could not add its camera features", exc)
                continue
            features = added
        return features
