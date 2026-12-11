"""API for the Bridge GUI (Web/static/bridge/): camera detail, snapshot, system status (with the Bridge version),
removal.

Everything returned here is safe to show in a browser: no passwords, tokens or stream URLs with
credentials. Snapshots are fetched server-side because Frigate's go2rtc API only listens inside
the container.
"""
from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Optional

import requests
import yaml
from fastapi import APIRouter, Body, HTTPException, Response

from Unifi.drivers.talkback import speaker_feature
from Unifi.sim.player import player_enabled
from Web.camera_manager import CameraManager, CameraManagerError, display_model, local_ip_towards
from Web.onboarding import stream_sources
from Web.version import BRIDGE_VERSION, TESTED_PROTECT

GO2RTC_API = "http://127.0.0.1:1984"
FRIGATE_API = "http://127.0.0.1:5000"
CHANNEL_LABELS = ("High", "Medium", "Low")


def _dig(data: Dict, path: str, default: Any = None) -> Any:
    node: Any = data
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def protect_host(settings_dir: Path) -> Optional[str]:
    """The console's address as the adopted cameras know it (management.connectionHost, without the
    port): the first settings file that has one. None before the first adoption."""
    for path in sorted(Path(settings_dir).glob("*_Settings.json")):
        try:
            value = _dig(json.loads(path.read_text(encoding="utf-8")), "management.connectionHost")
        except Exception:
            continue
        if value:
            return str(value).rsplit(":", 1)[0]
    return None


def talkback_state(data: Dict, features: Dict) -> str:
    """Talk-back for this settings file, as the Bridge decides it (Unifi/drivers/talkback.py, docs/talkback.md):
    "available" (the go2rtc source has a talk-back track the Bridge can feed: Protect shows the talk button),
    "none" (no such track), "off" (talkback.enabled is false) or "unknown" (not checked yet: the Bridge looks
    when the camera connects to Protect)."""
    if _dig(data, "talkback.enabled") is False:
        return "off"
    speaker = speaker_feature(SimpleNamespace(get=lambda key: _dig(data, key)))
    if speaker is None:
        return "available" if features.get("speaker") else "unknown"
    return "available" if speaker else "none"


def camera_detail(data: Dict, status: Dict) -> Dict:
    """Browser-safe summary of one camera settings file."""
    device = data.get("device") or {}
    channels = []
    for idx, label in enumerate(CHANNEL_LABELS):
        stream = _dig(data, f"streams.stream{idx}") or {}
        video = _dig(data, f"videoSettings.video.video{idx + 1}") or {}
        if not stream and not video:
            continue
        channels.append({
            "channel": idx,
            "label": label,
            "source": stream.get("go2rtcChannel"),
            "width": video.get("width") or stream.get("width"),
            "height": video.get("height") or stream.get("height"),
            "fps": video.get("fps") or stream.get("fps"),
            "bitrate": video.get("bitRateVbrMax") or stream.get("bitrate"),
            "codec": stream.get("codec"),
        })
    ptz = data.get("ptz") or {}
    features = device.get("features") or {}
    talkback = talkback_state(data, features)
    doorbell = data.get("doorbell")
    return {
        **status,
        "name": data.get("name") or device.get("name"),
        "model": display_model(device),
        "mac": device.get("mac"),
        "host": device.get("host"),
        "firmware": device.get("firmwareVersion"),
        "channels": channels,
        "ptz": {
            "enabled": bool(ptz.get("backend")),
            "backend": ptz.get("backend"),
            "host": ptz.get("host"),
            "profile": ptz.get("profile"),
        },
        "audio": {"mic": bool(features.get("mic")), "speaker": talkback == "available", "talkback": talkback},
        "frigate": {"enabled": bool((data.get("frigate") or {}).get("enabled")),
                    "detectStream": (data.get("frigate") or {}).get("detectStream")},
        "doorbell": {"enabled": isinstance(doorbell, dict) and bool(doorbell.get("enabled"))},
    }


_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")


def source_kind(data: Dict, sources: Dict[str, list]) -> Optional[str]:
    """What the camera's High stream reads, as a word for the cameras list: "player" (the video player),
    "testpattern" (SIM_*), or the scheme of its go2rtc source ("rtsp", "tapo", "exec", ...). Only the
    scheme leaves this function: go2rtc sources carry camera passwords. None when unknown."""
    if player_enabled(data):
        return "player"
    name = _dig(data, "streams.stream0.go2rtcChannel")
    if not name:
        return None
    if str(name).startswith("SIM_"):
        return "testpattern"
    for _ in range(3):  # ffmpeg:<url or other stream>#... wraps another source
        found = sources.get(str(name)) or []
        if not found:
            return None
        src = found[0].strip()
        m = _SCHEME.match(src)
        if not m:
            return None
        if m.group(1).lower() != "ffmpeg":
            return m.group(1).lower()
        name = src[len("ffmpeg:"):].split("#", 1)[0]
        if _SCHEME.match(name):
            sources = {name: [name]}
    return None


def build_router(
    camera_manager: CameraManager,
    go2rtc: Any,
    http_get: Callable[..., Any] = requests.get,
    management_host: Optional[str] = None,
    frigate: Any = None,
) -> APIRouter:
    router = APIRouter()

    def _load(filename: str) -> tuple[Path, Dict]:
        try:
            path = camera_manager._path(filename)
        except CameraManagerError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        try:
            return path, json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"could not read {filename}: {exc}")

    def _status(filename: str) -> Dict:
        for item in camera_manager.list():
            if item.get("settings") == filename:
                return {k: v for k, v in item.items() if k != "services"}
        return {"settings": filename, "running": False}

    @router.get("/api/cameras/{filename}/detail")
    def detail(filename: str):
        _, data = _load(filename)
        return camera_detail(data, _status(filename))

    @router.get("/api/bridge/cameras")
    def cameras_summary():
        """For the cameras list: per settings file what camera_detail says, plus sourceKind. The running
        state comes from GET /api/cameras, the live figures from GET /api/bridge/health."""
        try:
            sources = stream_sources(yaml.safe_load(go2rtc.read_config() or "") or {})
        except Exception:
            sources = {}
        out = []
        for path in sorted(Path(camera_manager.settings_dir).glob("*_Settings.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            out.append({**camera_detail(data, {"settings": path.name}), "sourceKind": source_kind(data, sources)})
        return {"cameras": out}

    @router.get("/api/cameras/{filename}/frame")
    def frame(filename: str, channel: int = 0):
        _, data = _load(filename)
        runtime = getattr(camera_manager, "runtimes", {}).get(filename)
        source_status = getattr(getattr(runtime, "wss_service", None), "source_status", None)
        if source_status and not source_status()["online"]:
            raise HTTPException(status_code=503, detail="the camera is not answering",
                                headers={"Cache-Control": "no-store"})
        src = _dig(data, f"streams.stream{channel}.go2rtcChannel")
        if not src:
            raise HTTPException(status_code=404, detail="no stream for that channel")
        try:
            r = http_get(f"{GO2RTC_API}/api/frame.jpeg", params={"src": src}, timeout=10)
            r.raise_for_status()
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"snapshot failed: {exc}")
        return Response(content=r.content, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @router.delete("/api/cameras/{filename}")
    def remove(filename: str):
        """Stop the camera and move its settings file to camera_data/removed/ (not deleted)."""
        path, _ = _load(filename)
        camera_manager.stop(filename)
        dest_dir = path.parent / "removed"
        dest_dir.mkdir(exist_ok=True)
        dest = dest_dir / f"{filename}.{time.strftime('%Y%m%d-%H%M%S')}"
        shutil.move(str(path), dest)
        return {"settings": filename, "removed": True, "kept_as": f"removed/{dest.name}"}

    @router.post("/api/bridge/streams")
    def add_streams(streams: Dict[str, str] = Body(..., embed=True)):
        """Add streams {name: source} to the go2rtc config and load them (wizard step 3).
        Existing names are refused so a camera's stream is never replaced by accident."""
        clean = {str(k).strip(): str(v).strip() for k, v in (streams or {}).items() if str(k).strip() and str(v).strip()}
        if not clean:
            raise HTTPException(status_code=400, detail="no streams given")
        try:
            data = yaml.safe_load(go2rtc.read_config() or "") or {}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"go2rtc config unreadable: {exc}")
        if not isinstance(data, dict):
            data = {}
        current = data.get("streams") or {}
        clash = sorted(set(clean) & set(current))
        if clash:
            raise HTTPException(status_code=409, detail=f"stream name already used: {', '.join(clash)}")
        current.update(clean)
        data["streams"] = current
        go2rtc.write_config(yaml.safe_dump(data, sort_keys=False))
        go2rtc.reload()
        return {"added": sorted(clean)}

    @router.get("/api/bridge/system")
    def system():
        host = management_host or protect_host(camera_manager.settings_dir)
        # Without a console yet, any outside address gives the default route's source address.
        out: Dict[str, Any] = {"ip": local_ip_towards(host or "192.0.2.1"), "protect": host,
                               "version": BRIDGE_VERSION, "testedProtect": TESTED_PROTECT}
        try:
            st = go2rtc.status()
            out["go2rtc"] = {"running": bool(st.running), "streams": st.streams_total, "online": st.streams_online}
        except Exception as exc:
            out["go2rtc"] = {"running": False, "error": str(exc)}
        frigate: Dict[str, Any] = {"running": False}
        try:
            frigate["version"] = http_get(f"{FRIGATE_API}/api/version", timeout=3).text.strip()
            stats = http_get(f"{FRIGATE_API}/api/stats", timeout=3).json()
            frigate["running"] = True
            frigate["detectors"] = sorted((stats.get("detectors") or {}).keys())
        except Exception:
            pass
        out["frigate"] = frigate
        upload = getattr(camera_manager, "_upload", None)
        out["upload"] = {"running": upload is not None}
        return out

    @router.get("/api/frigate/status")
    def frigate_status():
        """Detections by Frigate: websocket, config writes, and per camera the active detection."""
        if frigate is None:
            return {"available": False}
        return {"available": True, **frigate.status()}

    @router.post("/api/cameras/{filename}/frigate")
    def set_frigate(filename: str, body: Dict[str, Any] = Body(...)):
        """Turn Frigate detection on/off for a camera. Body: {"enabled": bool, "detectStream": optional
        go2rtc stream name}. A running camera reconnects so Protect learns it can do smart detection."""
        path, data = _load(filename)
        cfg = dict(data.get("frigate") or {})
        cfg["enabled"] = bool(body.get("enabled"))
        if body.get("detectStream"):
            cfg["detectStream"] = str(body["detectStream"])
        runtime = getattr(camera_manager, "runtimes", {}).get(filename)
        if runtime is not None:
            runtime.settings.update({"frigate": cfg})
        else:
            data["frigate"] = cfg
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
        return {"frigate": cfg, "restarted": restarted}

    @router.post("/api/cameras/{filename}/package")
    def set_package(filename: str, body: Dict[str, Any] = Body(...)):
        """Turn package support on the main lens on/off for a camera (Unifi/package_detect.py).
        Body: {"enabled": bool}. A running camera reconnects so Protect learns the new features."""
        path, data = _load(filename)
        cfg = dict(data.get("package") or {})
        cfg["enabled"] = bool(body.get("enabled"))
        runtime = getattr(camera_manager, "runtimes", {}).get(filename)
        if runtime is not None:
            runtime.settings.update({"package": cfg})
        else:
            data["package"] = cfg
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
        return {"package": cfg, "restarted": restarted}

    return router
