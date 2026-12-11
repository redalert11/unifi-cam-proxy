"""Protect PTZ commands -> a real pan/tilt camera (ONVIF backend).

Protect 7.3.74 (see docs/ptz.md) drives PTZ with:
  ContinuousMove {x,y,z} -1000..1000 (0,0,0 = stop)      arrows
  RelativePosition {panPos,tiltPos} -4095..4095 (steps)  relative moves
  Center {x,y} 0..1000 (point in the image)              click to center
  GetCurrentPosition -> {steps:{pan,tilt,zoom,focus}, degree:{pan,tilt,zoom}}
  Preset config {items:[{index,pan,tilt,...}]} then go {index}  presets and Home (stored by Protect)
Positions are "motor steps" Protect stores and sends back verbatim. We use pan/tilt steps
0..STEPS_MAX with STEPS_MID = ONVIF 0, so a saved position always maps back to the same place.

Settings (camera settings["ptz"]):
  backend "onvif", host, port, username, password, profile
  contPanSign/contTiltSign  multiply ContinuousMove x/y
  relPanSign/relTiltSign    multiply RelativePosition/Center offsets
  fovH/fovV                 field of view in degrees (Center scaling), panDegrees/tiltDegrees ranges
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Optional, Tuple

STEPS_MAX = 8190
STEPS_MID = 4095
CONT_MAX = 1000.0
CENTER_MAX = 1000.0
ZOOM_STEPS_MAX = 100  # Protect divides by zoom.steps.max; must not be 0 even without zoom
CONTINUOUS_SAFETY_STOP_S = 25.0  # Protect itself sends a stop after 20 s


def onvif_to_steps(v: float) -> int:
    return int(round((max(-1.0, min(1.0, v)) + 1.0) * STEPS_MID))


def steps_to_onvif(s: float) -> float:
    return max(-1.0, min(1.0, float(s) / STEPS_MID - 1.0))


class PtzMapping:
    def __init__(self, cfg: Dict[str, Any]):
        # Defaults: Tapo C210, calibrated with the owner in Protect's live view (2026-11-27):
        # Center/relative pan reversed, tilt as-is. ContinuousMove pan +1 follows from the C210's
        # continuous direction being opposite to its position axis; continuous tilt is not verified
        # yet (Protect's UI arrows sent Center, not ContinuousMove).
        self.cont_pan = float(cfg.get("contPanSign", 1))
        self.cont_tilt = float(cfg.get("contTiltSign", -1))
        self.rel_pan = float(cfg.get("relPanSign", -1))
        self.rel_tilt = float(cfg.get("relTiltSign", 1))
        self.pan_degrees = float(cfg.get("panDegrees", 360.0))
        self.tilt_degrees = float(cfg.get("tiltDegrees", 114.0))
        self.fov_h = float(cfg.get("fovH", 90.0))
        self.fov_v = float(cfg.get("fovV", 52.0))

    def features(self) -> Dict[str, Any]:
        """Camera features that make Protect treat this as a pan/tilt camera."""
        half_tilt = self.tilt_degrees / 2
        return {
            "ptz": True,
            "opticalZoom": False,
            "presetTour": False,
            "pan": {"steps": {"min": 0, "max": STEPS_MAX, "step": 1}, "degrees": {"min": 0, "max": self.pan_degrees, "step": 0.1}},
            "tilt": {"steps": {"min": 0, "max": STEPS_MAX, "step": 1}, "degrees": {"min": -half_tilt, "max": half_tilt, "step": 0.1}},
            "zoom": {"ratio": 1, "steps": {"min": 0, "max": ZOOM_STEPS_MAX, "step": 1}, "degrees": {"min": 0, "max": 0, "step": 0}},
            "focus": {"steps": {"min": 0, "max": 100, "step": 1}, "degrees": {"min": 0, "max": 0, "step": 0}},
        }

    def continuous(self, x: float, y: float) -> Tuple[float, float]:
        return (self.cont_pan * float(x or 0) / CONT_MAX, self.cont_tilt * float(y or 0) / CONT_MAX)

    def relative(self, pan_pos: float, tilt_pos: float) -> Tuple[float, float]:
        return (self.rel_pan * float(pan_pos or 0) / STEPS_MID, self.rel_tilt * float(tilt_pos or 0) / STEPS_MID)

    def center(self, x: float, y: float) -> Tuple[float, float]:
        """ONVIF translation that brings image point (x,y) 0..1000 to the middle."""
        half = CENTER_MAX / 2
        # 1 ONVIF unit = half the pan/tilt range in degrees
        d_pan = (float(x) - half) / half * (self.fov_h / 2) / (self.pan_degrees / 2)
        d_tilt = (half - float(y)) / half * (self.fov_v / 2) / (self.tilt_degrees / 2)
        return (self.rel_pan * d_pan, self.rel_tilt * d_tilt)

    def position(self, pan: float, tilt: float) -> Dict[str, Any]:
        """GetCurrentPosition reply from an ONVIF position."""
        return {
            "steps": {"pan": onvif_to_steps(pan), "tilt": onvif_to_steps(tilt), "zoom": 0, "focus": 0},
            "degree": {
                "pan": round((pan + 1.0) / 2 * self.pan_degrees, 1),
                "tilt": round(tilt * self.tilt_degrees / 2, 1),
                "zoom": 0,
            },
        }


class PtzController:
    """Runs PTZ commands against the backend (blocking client, executed off the event loop)."""

    def __init__(self, cfg: Dict[str, Any], log: logging.Logger, client: Any = None):
        self.cfg = cfg
        self.log = log
        self.map = PtzMapping(cfg)
        if client is None:
            from Unifi.drivers.onvif_ptz import OnvifPtz
            client = OnvifPtz.from_settings(cfg)
        self.client = client
        self.presets: Dict[int, Dict[str, Any]] = {}  # index -> item from Protect's "config"
        self._safety: Optional[asyncio.TimerHandle] = None
        self.moving = False

    async def _run(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(None, fn, *args)

    def _arm_safety(self) -> None:
        self._disarm_safety()
        loop = asyncio.get_running_loop()
        self._safety = loop.call_later(CONTINUOUS_SAFETY_STOP_S, lambda: asyncio.ensure_future(self._safety_stop()))

    def _disarm_safety(self) -> None:
        if self._safety is not None:
            self._safety.cancel()
            self._safety = None

    async def _safety_stop(self) -> None:
        self.log.warning("PTZ: continuous move ran %.0f s without a new command; stopping", CONTINUOUS_SAFETY_STOP_S)
        await self.stop()

    async def stop(self) -> None:
        self._disarm_safety()
        self.moving = False
        await self._run(self.client.stop)

    async def continuous(self, x: float, y: float) -> None:
        px, ty = self.map.continuous(x, y)
        if abs(px) < 1e-6 and abs(ty) < 1e-6:
            await self.stop()
            return
        self.moving = True
        self._arm_safety()
        await self._run(self.client.continuous_move, px, ty)

    async def relative(self, pan_pos: float, tilt_pos: float) -> None:
        await self._run(self.client.relative_move, *self.map.relative(pan_pos, tilt_pos))

    async def center(self, x: float, y: float) -> None:
        await self._run(self.client.relative_move, *self.map.center(x, y))

    async def current_position(self) -> Dict[str, Any]:
        pos, _ = await self._run(self.client.status)
        pan, tilt = pos if pos else (0.0, 0.0)
        return self.map.position(pan, tilt)

    def config_presets(self, items: Any) -> None:
        for item in items or []:
            if isinstance(item, dict) and "index" in item:
                self.presets[int(item["index"])] = item

    async def goto_preset(self, index: int) -> bool:
        item = self.presets.get(int(index))
        if not item or item.get("pan") is None or item.get("tilt") is None:
            self.log.warning("PTZ: goto preset %s but no position was configured for it", index)
            return False
        await self._run(self.client.absolute_move, steps_to_onvif(item["pan"]), steps_to_onvif(item["tilt"]))
        return True
