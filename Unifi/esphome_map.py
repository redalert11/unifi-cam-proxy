"""ESPHome entity -> Protect sensor mapping (pure helpers, no network).

The Bridge reads ESPHome devices over ESPHome's native API (Web/esphome_bridge.py). Each entity is
mapped onto the reading a Protect UFP-Sense reports, following docs/sensors-feasibility.md section 7:
Protect takes a sensor's readings as a flat object with keys `hall, pir, wdet, tamper, alrmSmoke, alrmCmonx,
temp, hum, als, button, buttonEvent`; battery comes from the peer stats. Nothing here talks to Protect
yet: delivering the readings needs an emulated BLE Bridge V2 (path A) or the Alarm Manager webhook
(path C).

Entities are described by plain values (kind, device_class, unit) so the helpers can be tested without
aioesphomeapi. `entity_kind` turns an aioesphomeapi info object (BinarySensorInfo, SensorInfo, ...) into
its kind by class name.
"""
from __future__ import annotations

import base64
import binascii
import math
import re
from typing import Any, Dict, Iterable, Optional

# (kind, device_class) -> Protect mapping. `reading` is the key in the readings object, `field` the Protect sensor
# field it ends up in, `event` the Protect event it raises.
_BINARY = {
    "door": {"reading": "hall", "field": "isOpened", "event": "sensorOpened / sensorClosed", "label": "Door/window contact"},
    "window": {"reading": "hall", "field": "isOpened", "event": "sensorOpened / sensorClosed", "label": "Door/window contact"},
    "opening": {"reading": "hall", "field": "isOpened", "event": "sensorOpened / sensorClosed", "label": "Door/window contact"},
    "garage_door": {"reading": "accYHi", "field": "isOpened", "event": "sensorOpened / sensorClosed", "label": "Garage door (mount type garage)"},
    "motion": {"reading": "pir", "field": "isMotionDetected", "event": "sensorMotion", "label": "Motion"},
    "occupancy": {"reading": "pir", "field": "isMotionDetected", "event": "sensorMotion", "label": "Motion"},
    "presence": {"reading": "pir", "field": "isMotionDetected", "event": "sensorMotion", "label": "Motion"},
    "moisture": {"reading": "wdet", "field": "leakDetectedAt", "event": "sensorWaterLeak", "label": "Water leak"},
    "tamper": {"reading": "tamper", "field": "tamperingDetectedAt", "event": "sensorTamper", "label": "Tamper"},
    "smoke": {"reading": "alrmSmoke", "field": "smokeStatus.smokeAlarm", "event": "sensorAlarm", "label": "Smoke alarm"},
    "carbon_monoxide": {"reading": "alrmCmonx", "field": "smokeStatus.coAlarm", "event": "sensorAlarm", "label": "CO alarm"},
    "battery": {"reading": "batteryLow", "field": "wirelessConnectionState.batteryStatus.isLow", "event": "sensorBatteryLow",
                "label": "Battery low", "peer": True},
}
_SENSOR = {
    "temperature": {"reading": "temp", "field": "stats.temperature.value", "event": "sensorExtremeValues", "label": "Temperature", "unit": "°C"},
    "humidity": {"reading": "hum", "field": "stats.humidity.value", "event": "sensorExtremeValues", "label": "Humidity", "unit": "%"},
    "illuminance": {"reading": "als", "field": "stats.light.value", "event": "sensorExtremeValues", "label": "Light", "unit": "lx"},
    "battery": {"reading": "battery", "field": "wirelessConnectionState.batteryStatus.percentage", "event": "sensorBatteryLow",
                "label": "Battery", "unit": "%", "peer": True},
}
_BUTTON = {"reading": "button", "field": "wirelessConnectionState.functionButtonPressedAt", "event": "sensorButtonPressed",
           "label": "Button"}
# ESPHome event types (and the HA-style names) -> Protect buttonEvent.
BUTTON_EVENTS = {"press": "press", "single_press": "press", "short_press": "press", "click": "press",
                 "double_press": "doublePress", "double_click": "doublePress",
                 "long_press": "longPress", "hold": "longPress"}

# Readings Protect takes from `sense/readings`; the others come from the peer stats.
READING_KEYS = ("hall", "accYHi", "pir", "wdet", "tamper", "alrmSmoke", "alrmCmonx", "temp", "hum", "als", "button", "buttonEvent")


def entity_kind(info: Any) -> str:
    """aioesphomeapi info object -> 'binary_sensor', 'sensor', 'event', 'switch', ... (by class name)."""
    name = type(info).__name__
    if name.endswith("Info"):
        name = name[:-4]
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def map_entity(kind: str, device_class: str = "", event_types: Iterable[str] = ()) -> Optional[Dict[str, Any]]:
    """The Protect mapping for one ESPHome entity, or None when it has no Protect sensor equivalent."""
    dc = (device_class or "").lower()
    if kind == "binary_sensor" and dc in _BINARY:
        return dict(_BINARY[dc])
    if kind == "sensor" and dc in _SENSOR:
        return dict(_SENSOR[dc])
    if kind == "event" and (dc in ("button", "doorbell") or any(t in BUTTON_EVENTS for t in event_types or ())):
        return dict(_BUTTON)
    return None


def unmapped_reason(kind: str, device_class: str = "") -> str:
    if kind in ("switch", "light", "siren", "lock", "valve", "number", "select", "button", "fan", "cover"):
        return f"{kind} is an output; a UFP-Sense has none (Protect relay/siren/light emulation needed)"
    if kind in ("binary_sensor", "sensor"):
        return f"no Protect sensor reading for device class '{device_class or 'none'}'"
    return f"no Protect sensor equivalent for {kind}"


def to_celsius(value: float, unit: str) -> float:
    if (unit or "").strip().upper() in ("°F", "F", "DEGF"):
        return (value - 32.0) * 5.0 / 9.0
    return value


def state_value(kind: str, state: Any) -> Any:
    """Plain value of an aioesphomeapi state object: bool/float/str, None when the device has no state."""
    if state is None or getattr(state, "missing_state", False):
        return None
    if kind == "event":
        return getattr(state, "event_type", None) or None
    value = getattr(state, "state", None)
    if isinstance(value, float) and math.isnan(value):
        return None
    if hasattr(value, "name") and not isinstance(value, (str, bytes)):
        return value.name.lower()  # enums (lock/cover/...)
    return value


def reading_for(mapping: Optional[Dict[str, Any]], value: Any, unit: str = "") -> Dict[str, Any]:
    """The readings fragment one mapped entity contributes, e.g. {'hall': True} or {'button': True,
    'buttonEvent': 'doublePress'}. Empty when unmapped or no value."""
    if not mapping or value is None:
        return {}
    key = mapping["reading"]
    if key == "button":
        return {"button": True, "buttonEvent": BUTTON_EVENTS.get(str(value), "press")}
    if key in ("temp", "hum", "als", "battery"):
        try:
            v = float(value)
        except (TypeError, ValueError):
            return {}
        if key == "temp":
            v = to_celsius(v, unit)
        return {key: round(v, 2)}
    return {key: bool(value)}


def readings(entities: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Combine the mapped entities of one device into the flat readings object Protect would get
    (plus the peer `battery`/`batteryLow`). A button only counts while its last press is fresh
    (`fresh` set by the caller)."""
    out: Dict[str, Any] = {}
    for e in entities:
        m = e.get("mapping")
        if not m:
            continue
        if m["reading"] == "button" and not e.get("fresh"):
            continue
        frag = reading_for(m, e.get("value"), e.get("unit", ""))
        for k, v in frag.items():
            if isinstance(v, bool) and isinstance(out.get(k), bool):
                out[k] = out[k] or v  # two contacts on one board: any open -> opened
            elif k not in out:
                out[k] = v
    return out


def valid_key(key: str) -> bool:
    """ESPHome's API encryption key: base64 of exactly 32 bytes."""
    try:
        return len(base64.b64decode((key or "").strip(), validate=True)) == 32
    except (binascii.Error, ValueError):
        return False


_HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$")


def valid_host(host: str) -> bool:
    """An IPv4 address or a DNS / .local name (no scheme, no port)."""
    return bool(_HOST_RE.match((host or "").strip()))
