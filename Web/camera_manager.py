"""Many emulated cameras in one container on ONE IP (Bridge, docs/roadmap.md Phase 1).

Protect tells cameras apart by the Camera-Mac header and each camera's adoption token, not by IP,
so every camera can run its controller connection (WSS) and video from the container's single IP.
Only two things are per-IP and therefore one-at-a-time:
  * discovery (UDP 10001) and the adoption HTTPS server (443).
The manager gives that "adoption slot" to one not-yet-adopted camera at a time. When Protect has
adopted it (token stored, connection up), the slot is released and the next camera can be adopted.
Adopted cameras run WSS + video only.
"""
from __future__ import annotations

import json
import logging
import re
import socket
import threading
import time
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

log = logging.getLogger("camera_manager")


_ACRONYMS = re.compile(r"^(G\d|AI|PTZ|LPR|POE|DSLR|AFI|VC|UVC|UP|UFP)$")


def display_model(device: Dict) -> Optional[str]:
    """Readable model name: "G4 Dome" rather than "UVC_G4_DOME" or "UVC G4 DOME"."""
    values = [str(v) for v in (device.get(k) for k in ("marketName", "name", "model")) if v]
    if not values:
        return None
    nice = next((v for v in values if "_" not in v and not v.isupper()), None)
    if nice:
        return nice
    words = re.sub(r"^UVC[ _]", "", values[0]).replace("_", " ").split()
    return " ".join(w if _ACRONYMS.match(w) else w[:1] + w[1:].lower() for w in words)


def local_ip_towards(host: str) -> Optional[str]:
    """This container's own address on the route to `host` (a UDP connect sends no packets)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((host, 7442))
            return s.getsockname()[0]
    except OSError:
        return None


class CameraManagerError(Exception):
    pass


def _token(settings: Any) -> str:
    for key in ("management.token", "mgmt.token"):
        try:
            value = settings.get(key)
        except Exception:
            value = None
        if value:
            return str(value)
    return ""


class CameraManager:
    def __init__(
        self,
        settings_dir: Path,
        runtime_factory: Callable[[Path], Any],
        state_store: Any = None,
        upload_service_factory: Optional[Callable[[], Any]] = None,
        poll_seconds: float = 2.0,
        host_ip_resolver: Optional[Callable[[str], Optional[str]]] = local_ip_towards,
    ) -> None:
        self.settings_dir = Path(settings_dir)
        self.runtime_factory = runtime_factory
        self.state = state_store
        self.upload_service_factory = upload_service_factory
        self.poll_seconds = poll_seconds
        self.host_ip_resolver = host_ip_resolver
        self.runtimes: Dict[str, Any] = {}
        self.slot: Optional[str] = None  # camera holding discovery + 443
        self._upload = None
        self._lock = threading.RLock()
        self._watcher: Optional[threading.Thread] = None

    # --- helpers ---------------------------------------------------------------
    def _path(self, filename: str) -> Path:
        if not filename.endswith("_Settings.json") or "/" in filename or ".." in filename:
            raise CameraManagerError(f"invalid settings file {filename!r}")
        path = (self.settings_dir / filename).resolve()
        if not path.is_file():
            raise CameraManagerError(f"settings file not found: {filename}")
        return path

    def _record(self, filename: str, running: bool, error: str = "") -> None:
        if self.state is None:
            return
        try:
            self.state.update({f"manager.{filename}.running": running, f"manager.{filename}.last_error": error})
        except Exception:
            log.exception("could not record camera state")

    def _ensure_upload(self) -> None:
        """One snapshot upload server (7444) for the whole container, shared by all cameras."""
        if self._upload is None and self.upload_service_factory is not None:
            self._upload = self.upload_service_factory()
            try:
                self._upload.start()
            except Exception:
                log.exception("upload server failed to start")

    def _ensure_watcher(self) -> None:
        if self._watcher and self._watcher.is_alive():
            return
        self._watcher = threading.Thread(target=self._watch_slot, daemon=True, name="AdoptionSlotWatcher")
        self._watcher.start()

    def _watch_slot(self) -> None:
        while True:
            time.sleep(self.poll_seconds)
            try:
                self.release_slot_if_adopted()
            except Exception:
                log.exception("adoption slot watcher")

    # --- adoption slot -----------------------------------------------------------
    def release_slot_if_adopted(self) -> bool:
        """Free discovery + 443 once the slot camera is adopted and connected."""
        with self._lock:
            name = self.slot
            runtime = self.runtimes.get(name) if name else None
            if runtime is None:
                self.slot = None if name else self.slot
                return False
            manager = getattr(runtime.wss_service, "_manager", None)
            connected = bool(manager and manager.is_connected())
            if not (_token(runtime.settings) and connected):
                return False
            runtime.discovery_service.stop()
            runtime.api_service.stop()
            self.slot = None
            log.info("camera %s adopted; adoption slot released", name)
            return True

    def _sync_host(self, settings: Any) -> None:
        """Every camera reports the Bridge's one IP to Protect (hello `ip`), not the address it had
        before it moved into the Bridge."""
        if self.host_ip_resolver is None:
            return
        mgmt = settings.get("management.connectionHost") or ""
        target = str(mgmt).rsplit(":", 1)[0] if mgmt else ""
        if not target:
            return
        ip = self.host_ip_resolver(target)
        if ip and ip != settings.get("device.host"):
            log.info("camera host %s -> %s (Bridge IP)", settings.get("device.host"), ip)
            settings.update({"device.host": ip})

    # --- API -------------------------------------------------------------------
    def start(self, filename: str) -> Dict[str, Any]:
        with self._lock:
            path = self._path(filename)
            old = self.runtimes.pop(filename, None)
            if old is not None:
                old.stop_all()
                if self.slot == filename:
                    self.slot = None
            runtime = self.runtime_factory(path)
            self._sync_host(runtime.settings)
            adopted = bool(_token(runtime.settings))
            if not adopted and self.slot and self.slot != filename:
                raise CameraManagerError(
                    f"adoption slot is busy with {self.slot}: adopt that camera (or stop it) first"
                )
            try:
                self._ensure_upload()
                runtime._start_uptime()
                if not adopted:
                    runtime.settings.update({"canAdopt": True})
                    runtime.discovery_service.start()
                    runtime.api_service.start()
                    self.slot = filename
                runtime.wss_service.start()
            except Exception as exc:
                self._record(filename, False, str(exc))
                runtime.stop_all()
                if self.slot == filename:
                    self.slot = None
                raise
            self.runtimes[filename] = runtime
            self._record(filename, True)
            self._ensure_watcher()
            log.info("camera %s started (%s)", filename, "connection only" if adopted else "adoption slot")
            return self.status(filename)

    def restart(self, filename: str) -> Dict[str, Any]:
        """Reconnect the camera to Protect. Protect re-sends every setting (video, image,
        overlay, motion, smart detect, ...) when a camera connects, so this re-syncs the Bridge
        with Protect, e.g. after a change Protect only delivers at the next connect."""
        log.info("camera %s restart requested (re-sync settings with Protect)", filename)
        return self.start(filename)

    def stop(self, filename: str) -> Dict[str, Any]:
        with self._lock:
            runtime = self.runtimes.pop(filename, None)
            if runtime is not None:
                runtime.stop_all()
            if self.slot == filename:
                self.slot = None
            self._record(filename, False)
            log.info("camera %s stopped", filename)
            return {"settings": filename, "running": False}

    def status(self, filename: str) -> Dict[str, Any]:
        runtime = self.runtimes.get(filename)
        if runtime is None:
            return {"settings": filename, "running": False}
        st = runtime.status()
        settings = runtime.settings
        manager = getattr(runtime.wss_service, "_manager", None)
        source_status = getattr(runtime.wss_service, "source_status", None)
        return {
            **({"source": source_status()} if source_status else {}),
            "settings": filename,
            "running": True,
            "name": settings.get("name") or settings.get("device.name"),  # Protect name first ("Test Camera")
            "mac": settings.get("device.mac") or settings.get("mac"),
            "model": display_model(settings.get("device") or {}),
            "adopted": bool(_token(settings)),
            "adoption_slot": self.slot == filename,
            "connected": bool(manager and manager.is_connected()),
            "services": {k: (asdict(v) if is_dataclass(v) else dict(vars(v))) for k, v in vars(st).items()},
        }

    def list(self) -> List[Dict[str, Any]]:
        """Every camera settings file, running or not."""
        out = []
        for path in sorted(self.settings_dir.glob("*_Settings.json")):
            if path.name in self.runtimes:
                out.append(self.status(path.name))
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            dev = data.get("device") or {}
            mgmt = data.get("management") or data.get("mgmt") or {}
            out.append({
                "settings": path.name, "running": False, "name": data.get("name") or dev.get("name"),
                "mac": dev.get("mac") or data.get("mac"),
                "model": display_model(dev),
                "adopted": bool(mgmt.get("token")),
                "last_error": self._last_error(path.name),
            })
        return out

    def _last_error(self, filename: str) -> str:
        if self.state is None:
            return ""
        try:
            return self.state.get(f"manager.{filename}.last_error", "") or ""
        except Exception:
            return ""

    def restore(self) -> List[str]:
        """Start the cameras that were running before the restart (adopted ones first)."""
        if self.state is None:
            return []
        wanted = [c for c in self.list() if self.state.get(f"manager.{c['settings']}.running", False)]
        wanted.sort(key=lambda c: not c.get("adopted"))
        started = []
        for item in wanted:
            try:
                self.start(item["settings"])
                started.append(item["settings"])
            except Exception as exc:
                log.warning("restore %s failed: %s", item["settings"], exc)
        return started
