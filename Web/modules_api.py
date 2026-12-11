"""HTTP API of the module switches (contract: docs/modules.md).

- GET  /api/modules       -> {"modules": [entry, ...]}
- POST /api/modules/{id}  {"enabled": bool} -> the module's entry

`require_module` is the guard for a module's own routes: 409 while the module is off.
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Body, HTTPException

from Modules.registry import ModuleRegistry

log = logging.getLogger("modules")


def require_module(registry: ModuleRegistry, module_id: str):
    """A route dependency: `dependencies=[Depends(require_module(registry, "sensors"))]`."""

    def check() -> None:
        if not registry.is_enabled(module_id):
            module = registry.get(module_id)
            name = module.name if module else module_id
            raise HTTPException(status_code=409, detail=f"The {name} module is off")

    return check


def build_router(registry: ModuleRegistry) -> APIRouter:
    router = APIRouter()

    @router.get("/api/modules")
    def modules_list():
        return {"modules": registry.entries()}

    @router.post("/api/modules/{module_id}")
    def modules_switch(module_id: str, body: Any = Body(None)):
        if registry.get(module_id) is None:
            raise HTTPException(status_code=404, detail="no such module")
        enabled = body.get("enabled") if isinstance(body, dict) else None
        if not isinstance(enabled, bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
        try:
            return registry.set_enabled(module_id, enabled)
        except Exception:  # a module's own errors are in its entry; this is the settings file
            log.exception("Cannot store the switch of module %s", module_id)
            raise HTTPException(status_code=500, detail="the switch could not be saved")

    return router
