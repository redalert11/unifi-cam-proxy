"""The doorbell module: declares a camera as a doorbell and sends the ring (docs/modules.md).

Protect 7.3.74 takes the ring (live check, 2026-12-09). There is no button source yet; the ring is sent
by hand (Web/doorbell_api.py).
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Dict, List

from Modules.registry import SCOPE_CAMERA, Module

log = logging.getLogger("modules")

RUNNING_WAIT_S = 5.0  # how long a reconnect waits for the registry to mark the module as running

# The message a camera sends for a button press (docs/modules.md, "what is known about the ring").
RING_FUNCTION_NAME = "MCUEventMessage"
RING_EVENT_TYPE = "EventRingButtonPressed"


def doorbell_enabled(settings: Any) -> bool:
    """The camera's own switch, `doorbell.enabled`. `settings` is a settings dict or CameraSettings."""
    cfg = settings.get("doorbell") if settings is not None else None
    return isinstance(cfg, dict) and bool(cfg.get("enabled"))


def ring_payload() -> Dict[str, Any]:
    return {"eventType": RING_EVENT_TYPE}


def send_ring(wss: Any) -> Dict[str, Any]:
    """Send one ring on the camera's live connection (`wss`: its WssService). Returns the payload.
    Raises Unifi.wss_manager.NotConnectedError when the camera is not connected."""
    payload = ring_payload()
    wss.ring(RING_FUNCTION_NAME, payload)
    return payload


class DoorbellModule(Module):
    """Switching it reconnects the running cameras that have their doorbell on, so Protect learns the change at
    once. `camera_manager`: the Bridge's cameras. `is_running`: whether the registry has marked this module as
    running, which is when it starts asking for camera_features()."""

    id = "doorbell"
    name = "Doorbell"
    description = "Lets a camera ring in Protect"
    scope = SCOPE_CAMERA

    def __init__(self, camera_manager: Any = None, is_running: Callable[[], bool] = lambda: True) -> None:
        self.camera_manager = camera_manager
        self.is_running = is_running
        self._stopped = threading.Event()  # ends a reconnect that still waits when the module is switched off

    def start(self) -> None:
        self._stopped = stopped = threading.Event()
        # Chosen now: at Bridge start no camera runs yet, so cameras restored later are not reconnected.
        cameras = self._doorbell_cameras()
        if cameras:
            # In a thread: the registry asks for camera_features() only after start() has returned, and a
            # camera that reconnected before that would not declare the doorbell.
            threading.Thread(target=self._reconnect_when_running, args=(cameras, stopped),
                             daemon=True, name="DoorbellReconnect").start()

    def stop(self) -> None:
        self._stopped.set()
        self._reconnect(self._doorbell_cameras())  # the registry has already stopped asking for features

    def _doorbell_cameras(self) -> List[str]:
        """The running cameras with their doorbell on."""
        if self.camera_manager is None:
            return []
        with self.camera_manager._lock:  # a camera in the middle of a restart is missing from runtimes
            running = list(self.camera_manager.runtimes.items())
        out = []
        for filename, runtime in running:
            try:
                if doorbell_enabled(runtime.settings):
                    out.append(filename)
            except Exception:
                log.exception("Doorbell: cannot read the settings of %s", filename)
        return out

    def _reconnect_when_running(self, cameras: List[str], stopped: threading.Event) -> None:
        deadline = time.monotonic() + RUNNING_WAIT_S
        while not self.is_running():
            if time.monotonic() > deadline:
                log.warning("Doorbell: not marked as running, cameras not reconnected: %s", ", ".join(cameras))
                return
            if stopped.wait(0.05):
                return
        if not stopped.is_set():
            self._reconnect(cameras)

    def _reconnect(self, cameras: List[str]) -> None:
        for filename in cameras:
            try:
                with self.camera_manager._lock:  # restart() would also start a camera stopped meanwhile
                    if filename in self.camera_manager.runtimes:
                        self.camera_manager.restart(filename)
            except (Exception, SystemExit):  # one camera must not stop the switch or the other cameras
                log.exception("Doorbell: could not reconnect %s", filename)

    def camera_features(self, settings: Dict[str, Any], features: Dict[str, Any]) -> Dict[str, Any]:
        """Called only while the module is on: `doorbell: true` for a camera that has its switch on."""
        if not doorbell_enabled(settings):
            return features
        return {**features, "doorbell": True}
