"""Doorbell module API (docs/modules.md): a camera's doorbell switch and one test ring.

The app guards these routes with require_module(), so they answer 409 while the module is off.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, Tuple

from fastapi import APIRouter, Body, HTTPException

from Modules.doorbell import doorbell_enabled, send_ring
from Unifi.wss_manager import NotConnectedError
from Web.camera_manager import CameraManager, CameraManagerError

log = logging.getLogger("uvicorn.error")


def build_router(camera_manager: CameraManager) -> APIRouter:
    router = APIRouter()

    def _load(filename: str) -> Tuple[Path, Dict]:
        try:
            path = camera_manager._path(filename)
        except CameraManagerError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        try:
            return path, json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"could not read {filename}: {exc}")

    @router.post("/api/cameras/{filename}/doorbell")
    def set_doorbell(filename: str, body: Dict[str, Any] = Body(...)):
        """Declare a camera as a doorbell, or not. Body: {"enabled": bool}. A running camera
        reconnects so Protect learns the new feature."""
        path, data = _load(filename)
        cfg = dict(data.get("doorbell") or {})
        cfg["enabled"] = bool(body.get("enabled"))
        runtime = camera_manager.runtimes.get(filename)
        if runtime is not None:
            runtime.settings.update({"doorbell": cfg})
        else:
            data["doorbell"] = cfg
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            tmp.replace(path)
        restarted = False
        if runtime is not None:
            try:
                camera_manager.restart(filename)
                restarted = True
            except CameraManagerError as exc:
                raise HTTPException(status_code=409, detail=str(exc))
        return {"doorbell": cfg, "restarted": restarted}

    @router.post("/api/doorbell/ring")
    def ring(camera: str):
        """Send one ring as this camera (`camera` = settings file)."""
        _, data = _load(camera)
        runtime = camera_manager.runtimes.get(camera)
        if not doorbell_enabled(runtime.settings if runtime is not None else data):
            raise HTTPException(status_code=409, detail=f"The doorbell is off for {camera}")
        if runtime is None:
            raise HTTPException(status_code=409, detail=f"{camera} is not connected")
        try:
            sent = send_ring(runtime.wss_service)
        except NotConnectedError:
            raise HTTPException(status_code=409, detail=f"{camera} is not connected")
        except Exception as exc:
            log.exception("doorbell ring for %s failed", camera)
            raise HTTPException(status_code=502, detail=f"ring failed: {str(exc) or type(exc).__name__}")
        return {"sent": sent}

    return router
