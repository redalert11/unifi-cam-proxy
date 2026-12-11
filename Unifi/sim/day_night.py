"""Simulated day/night state, light level and IR zones.

What Protect 7.3.74 does:
- camera -> NVR  EventIspSceneStatus {"scene": "DAY"|"NIGHT"} -> Protect's day/night state.
- NVR -> camera  GetIlluminance {} -> reply {"illuminance": <lux>} (Protect uses -1 if missing).
- NVR -> camera  GetIRZoneSettings {} -> reply {"mode", "irZone1".."irZone4"} (asked at adoption when
                 the camera has hasOptimizeIr).
- NVR -> camera  TurnOnOptimizeIR {"enable": 0|1, "enableMode": "auto"|"manual"} and
                 SetIRZonePct {"irZone1".."irZone4"} (0-100) when the user changes IR zones.
"""
from __future__ import annotations

import threading
from typing import Any, Dict

SCENES = ("DAY", "NIGHT")
LUX = {"DAY": 400, "NIGHT": 2}


class DayNightSimulator:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.scene = "DAY"
        self.lux = LUX["DAY"]
        self.ir = {"mode": "auto", "irZone1": 50, "irZone2": 50, "irZone3": 50, "irZone4": 50}
        self.optimize_ir = {"enable": 0, "enableMode": "auto"}

    def set_scene(self, scene: str, lux: int | None = None) -> Dict[str, Any]:
        scene = str(scene).upper()
        if scene not in SCENES:
            raise ValueError("scene must be DAY or NIGHT")
        if lux is not None and not 0 <= int(lux) <= 100000:
            raise ValueError("lux must be 0-100000")
        with self._lock:
            self.scene = scene
            self.lux = LUX[scene] if lux is None else int(lux)
            return {"scene": scene}

    def illuminance(self) -> Dict[str, Any]:
        with self._lock:
            return {"illuminance": self.lux}

    def ir_zone_settings(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self.ir)

    def set_ir_zones(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            for key in ("irZone1", "irZone2", "irZone3", "irZone4"):
                if key in payload:
                    self.ir[key] = max(0, min(100, int(payload[key])))
            self.ir["mode"] = "manual"
            return dict(self.ir)

    def turn_on_optimize_ir(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self.optimize_ir = {
                "enable": 1 if payload.get("enable") else 0,
                "enableMode": str(payload.get("enableMode") or "auto"),
            }
            self.ir["mode"] = self.optimize_ir["enableMode"]
            return dict(self.optimize_ir)

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {"scene": self.scene, "lux": self.lux, "ir": dict(self.ir), "optimizeIr": dict(self.optimize_ir)}
