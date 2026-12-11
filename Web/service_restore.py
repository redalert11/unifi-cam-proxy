"""Restore the UniFi services that were running before the web app restarted.

The web app records what the operator started in ``Web/data/process_state.json`` through
``SettingsManager`` dotted keys (``cameras.<file>.status``, ``cameras.<file>.wss``,
``discovery.running``). SettingsManager splits keys on every dot, so a settings file name ends up
nested on disk:

    {"discovery": {"running": true, "camera": "X_Settings.json", ...},
     "cameras": {"X_Settings": {"json": {"status": "running", "wss": "running"}}}}

On startup :func:`restore_services` turns that record back into running services by calling the
same start functions the HTTP endpoints use. It never raises: a failing entry is logged and
reported through ``record_error`` so the next entry (and the web UI) still start, and the recorded
intent is left in place so the next restart tries again.

This module has no FastAPI or service imports so it can be unit-tested on its own.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

CAMERA = "camera"
WSS = "wss"
DISCOVERY = "discovery"


@dataclass(frozen=True)
class RestoreStep:
    kind: str  # CAMERA, WSS or DISCOVERY
    filename: str  # settings file name; "" means discovery with the default settings


@dataclass
class RestoreResult:
    step: RestoreStep
    outcome: str  # "started", "skipped" or "failed"
    error: str = ""


def _label(step: RestoreStep) -> str:
    return f"{step.kind} ({step.filename or 'default settings'})"


def _describe(exc: Exception) -> str:
    detail = getattr(exc, "detail", None)  # fastapi.HTTPException
    return str(detail or exc) or type(exc).__name__


_ENTRY_KEYS = ("status", "wss")


def _camera_entries(node: Mapping, prefix: str = ""):
    """Yield (settings file name, entry) pairs, re-joining names SettingsManager split on dots."""
    for key, value in node.items():
        if not isinstance(value, Mapping):
            continue
        name = f"{prefix}.{key}" if prefix else str(key)
        if any(k in value for k in _ENTRY_KEYS):
            yield name, value
        else:
            yield from _camera_entries(value, name)


def plan_restore(state: Mapping) -> list[RestoreStep]:
    """Steps to run for a process_state snapshot: cameras, then WSS, then discovery."""
    cameras = state.get("cameras")
    if not isinstance(cameras, Mapping):
        cameras = {}
    entries = sorted(_camera_entries(cameras))

    steps = [RestoreStep(CAMERA, name) for name, entry in entries if entry.get("status") == "running"]
    # A camera runtime already runs its own WSS manager. Starting a separate WSS runtime for the same
    # settings file opens a second connection for the same MAC, and Protect keeps closing one of them
    # ("1008 superseded by newer connection for same device").
    with_camera = {step.filename for step in steps}
    steps += [
        RestoreStep(WSS, name)
        for name, entry in entries
        if entry.get("wss") == "running" and name not in with_camera
    ]

    discovery = state.get("discovery")
    if isinstance(discovery, Mapping) and discovery.get("running"):
        steps.append(RestoreStep(DISCOVERY, str(discovery.get("camera") or "")))
    return steps


def restore_services(
    state: Mapping,
    *,
    enabled: bool,
    settings_dir: Path,
    starters: Mapping[str, Callable[[str], object]],
    discovery_running: Callable[[], bool],
    record_error: Callable[[RestoreStep, str], None],
    logger: logging.Logger,
) -> list[RestoreResult]:
    """Start everything ``state`` marks as running, in a safe order. Never raises."""
    if not enabled:
        logger.info("Service restore disabled (autostart_services is off); services stay stopped")
        return []

    steps = plan_restore(state)
    if steps:
        logger.info("Restoring %d service(s) from the saved process state", len(steps))
    results = [
        _run_step(step, settings_dir, starters, discovery_running, record_error, logger) for step in steps
    ]
    failed = [r for r in results if r.outcome == "failed"]
    if failed:
        logger.warning("Service restore finished with %d failure(s)", len(failed))
    return results


def _run_step(
    step: RestoreStep,
    settings_dir: Path,
    starters: Mapping[str, Callable[[str], object]],
    discovery_running: Callable[[], bool],
    record_error: Callable[[RestoreStep, str], None],
    logger: logging.Logger,
) -> RestoreResult:
    label = _label(step)
    try:
        if step.filename and not (Path(settings_dir) / step.filename).is_file():
            message = f"settings file {step.filename} no longer exists"
            logger.warning("Restore of %s skipped: %s", label, message)
            _record(record_error, step, message, logger)
            return RestoreResult(step, "skipped", message)

        # A restored camera runtime starts discovery itself when the camera can still be adopted.
        if step.kind == DISCOVERY and discovery_running():
            logger.info("Restore of %s skipped: discovery is already running", label)
            return RestoreResult(step, "skipped")

        starters[step.kind](step.filename)
    except Exception as exc:
        message = _describe(exc)
        logger.error("Restore of %s failed: %s", label, message, exc_info=True)
        _record(record_error, step, message, logger)
        return RestoreResult(step, "failed", message)

    logger.info("Restored %s", label)
    return RestoreResult(step, "started")


def _record(record_error, step: RestoreStep, message: str, logger: logging.Logger) -> None:
    try:
        record_error(step, message)
    except Exception:
        logger.exception("Could not record the restore error for %s", _label(step))
