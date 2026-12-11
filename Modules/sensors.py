"""The `sensors` module: ESPHome devices and the Alarm Manager triggers (docs/modules.md).

It owns one EsphomeBridge (Web/esphome_bridge.py) and one ProtectAlarms (Web/protect_alarms.py) and starts and
stops their threads. Creating the module only reads their files: no thread and no connection until start().
Their HTTP routes are wired in Web/app.py, behind the module's switch.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from Modules.registry import SCOPE_BRIDGE, Module
from Web.esphome_bridge import DEVICES_FILE, DeviceStore, EsphomeBridge
from Web.protect_alarms import ALARMS_FILE, ProtectAlarms, SettingsStore

log = logging.getLogger("modules")


class SensorsModule(Module):
    id = "sensors"
    name = "Sensors"
    description = "ESPHome devices and alarm triggers"
    scope = SCOPE_BRIDGE

    def __init__(self, devices_file: Path = DEVICES_FILE, alarms_file: Path = ALARMS_FILE,
                 esphome: Optional[EsphomeBridge] = None, alarms: Optional[ProtectAlarms] = None) -> None:
        self.devices_file = Path(devices_file)
        self.alarms_file = Path(alarms_file)
        # Each half works without the other: a broken file must not take both away.
        self.esphome = esphome
        if self.esphome is None:
            try:
                self.esphome = EsphomeBridge(self.devices_file)
            except Exception:
                log.exception("ESPHome support unavailable")
        self.alarms = alarms
        try:
            if self.alarms is None:
                self.alarms = ProtectAlarms(self.alarms_file)
            if self.esphome is not None:
                self.esphome.add_listener(self.alarms.on_state, self.alarms.on_device_removed)
        except Exception:
            log.exception("Protect alarm webhooks unavailable")
            self.alarms = None

    def default_enabled(self) -> bool:
        """On for an installation that already has ESPHome devices or alarm rules."""
        for what, stored in (("ESPHome devices", lambda: DeviceStore(self.devices_file).load()),
                             ("alarm rules", lambda: SettingsStore(self.alarms_file).load().get("rules"))):
            try:
                if stored():
                    return True
            except Exception:
                log.exception("Cannot read the %s", what)
        return False

    def start(self) -> None:
        # Alarms first, so the first ESPHome states already have a sender.
        self._each("start", (("alarm triggers", self.alarms), ("ESPHome", self.esphome)))

    def stop(self) -> None:
        # ESPHome first, so nothing new is queued while the sender stops.
        self._each("stop", (("ESPHome", self.esphome), ("alarm triggers", self.alarms)))

    @staticmethod
    def _each(action: str, parts) -> None:
        """`action` on both halves, even when the first one fails; then report what failed."""
        failed = []
        for label, part in parts:
            if part is None:
                if action == "start":
                    failed.append(f"{label} not available (see the log)")
                continue
            try:
                getattr(part, action)()
            except Exception as exc:
                log.exception("Sensors: %s %s", label, action)
                failed.append(f"{label}: {str(exc) or type(exc).__name__}")
        if failed:
            raise RuntimeError("; ".join(failed))
