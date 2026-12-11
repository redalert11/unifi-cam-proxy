"""Video player API (docs/simulation.md, "Video player"): clip store, player on/off per camera,
play / stop / status. The logic is in Unifi/sim/player.py; the feeds in Unifi/sim/player_feed.py.

`camera` everywhere is the settings file (00005E005301_Settings.json), the MAC, or the camera's
name in Protect (Test Camera).
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Body, HTTPException, Query, Request

from Unifi.sim import player as pl
from Web.camera_manager import CameraManager, CameraManagerError

log = logging.getLogger("sim_player")


def _apply_dotted(data: Dict[str, Any], updates: Dict[str, Any]) -> None:
    for key, value in updates.items():
        node = data
        parts = key.split(".")
        for part in parts[:-1]:
            if not isinstance(node.get(part), dict):
                node[part] = {}
            node = node[part]
        node[parts[-1]] = value


def _channels_arg(value: Any, available: List[int]) -> Optional[List[int]]:
    """None (all channels) or a sorted list of channel numbers the camera has. Raises ValueError."""
    if value is None or value == "all" or value == []:
        return None
    items = value if isinstance(value, list) else [value]
    out = set()
    for item in items:
        if isinstance(item, bool):
            raise ValueError("channel must be 0, 1, 2, a list of them, or \"all\"")
        try:
            ch = int(item)
        except (TypeError, ValueError):
            raise ValueError("channel must be 0, 1, 2, a list of them, or \"all\"")
        if ch not in available:
            raise ValueError(f"camera has no channel {ch} (channels: {available})")
        out.add(ch)
    return sorted(out)


def build_router(camera_manager: CameraManager, go2rtc: Any, settings_dir: Path,
                 store: Optional[pl.ClipStore] = None, control: Optional[pl.PlayerControl] = None,
                 media_root: Optional[Path] = None) -> APIRouter:
    router = APIRouter()
    root = Path(media_root) if media_root else pl.media_dir()
    store = store or pl.ClipStore(root)
    control = control or pl.PlayerControl(root)
    settings_dir = Path(settings_dir)

    # --- helpers -------------------------------------------------------------
    def _resolve(camera: Any) -> Tuple[str, Path, Dict[str, Any]]:
        ref = str(camera or "").strip()
        if not ref:
            raise HTTPException(status_code=400, detail="camera is required (settings file, MAC or name)")
        candidates: List[str] = []
        if ref.endswith("_Settings.json"):
            candidates = [ref]
        elif re.fullmatch(r"[0-9A-Fa-f]{12}|([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}", ref):
            candidates = [f"{pl.normalize_mac(ref)}_Settings.json"]
        else:
            for p in sorted(settings_dir.glob("*_Settings.json")):
                try:
                    d = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                names = {str(d.get("name") or ""), str((d.get("device") or {}).get("name") or "")}
                if ref.lower() in {n.lower() for n in names if n}:
                    candidates.append(p.name)
        for filename in candidates:
            try:
                path = camera_manager._path(filename)
            except CameraManagerError:
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:
                raise HTTPException(status_code=500, detail=f"could not read {filename}: {exc}")
            return filename, path, data
        raise HTTPException(status_code=404, detail=f"camera not found: {ref}")

    def _save(filename: str, path: Path, data: Dict[str, Any], updates: Dict[str, Any]) -> None:
        runtime = getattr(camera_manager, "runtimes", {}).get(filename)
        if runtime is not None:
            runtime.settings.update(updates)
            return
        _apply_dotted(data, updates)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(path)

    def _mac(data: Dict[str, Any]) -> str:
        return pl.normalize_mac((data.get("device") or {}).get("mac") or data.get("mac"))

    def _player_info(filename: str, data: Dict[str, Any]) -> Dict[str, Any]:
        cfg = pl.player_cfg(data)
        mac = _mac(data)
        enabled = pl.player_enabled(data)
        channels = cfg.get("channels") if enabled and isinstance(cfg.get("channels"), list) else pl.channel_params(data)
        out = {"settings": filename, "name": data.get("name") or (data.get("device") or {}).get("name"),
               "mac": mac, "enabled": enabled, "audio": pl.player_audio(data), "idleClip": cfg.get("idleClip") or None,
               "channels": channels,
               "streams": [pl.stream_name(mac, c["channel"]) for c in channels] if enabled else []}
        if enabled:
            out["status"] = control.status(mac, [c["channel"] for c in channels])
        return out

    def _refresh_go2rtc() -> bool:
        changed = pl.refresh_go2rtc_config(settings_dir, root)
        if changed:
            try:
                go2rtc.reload()
            except Exception as exc:
                log.warning("go2rtc reload after player change failed: %s", exc)
        return changed

    # --- clips ---------------------------------------------------------------
    @router.get("/api/sim/clips")
    def clips_list():
        return {"clips": store.list(), "maxBytes": store.max_bytes, "extensions": list(pl.CLIP_EXTENSIONS)}

    @router.put("/api/sim/clips/{name}", status_code=201)
    async def clips_upload(name: str, request: Request, overwrite: bool = Query(False)):
        """Upload a clip: the request body is the file. 400 bad name/type, 409 exists, 413 too large."""
        try:
            length = int(request.headers.get("content-length") or 0)
        except ValueError:
            length = 0
        if length > store.max_bytes:
            raise HTTPException(status_code=413, detail=f"clip is larger than {store.max_bytes // (1024 * 1024)} MB")
        try:
            up = store.upload(name, overwrite=overwrite)
        except pl.ClipError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        try:
            async for chunk in request.stream():
                if chunk:
                    up.write(chunk)
            info = up.commit()
        except pl.ClipTooLarge as exc:
            raise HTTPException(status_code=413, detail=str(exc))
        except pl.ClipError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        finally:
            up.abort()
        if not info.get("hasVideo", True):
            store.delete(info["name"])
            raise HTTPException(status_code=400, detail="the file has no video stream")
        return info

    @router.delete("/api/sim/clips/{name}")
    def clips_delete(name: str):
        try:
            store.path(name)
        except pl.ClipError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except pl.ClipNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        for p in sorted(settings_dir.glob("*_Settings.json")):
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not pl.player_enabled(d):
                continue
            if pl.player_cfg(d).get("idleClip") == name:
                raise HTTPException(status_code=409, detail=f"{name} is the idle clip of {p.name}; change that first")
            if control.status(_mac(d), []).get("requested") == name:
                raise HTTPException(status_code=409, detail=f"{name} is playing on {p.name}; stop it first")
        return store.delete(name)

    # --- player on/off -------------------------------------------------------
    @router.get("/api/sim/player")
    def player_get(camera: Optional[str] = None):
        if camera:
            filename, _, data = _resolve(camera)
            return _player_info(filename, data)
        out = []
        for p in sorted(settings_dir.glob("*_Settings.json")):
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            out.append(_player_info(p.name, d))
        return {"cameras": out}

    @router.post("/api/sim/player")
    def player_set(body: Dict[str, Any] = Body(...)):
        """Turn the player on/off for a camera. Body: {"camera", "enabled": bool, "audio": optional
        bool, "idleClip": optional clip name ("" = test pattern)}. A running camera reconnects to
        Protect on its new streams; go2rtc restarts when its stream list changed."""
        filename, path, data = _resolve(body.get("camera"))
        if "enabled" not in body or not isinstance(body.get("enabled"), bool):
            raise HTTPException(status_code=400, detail="enabled (true/false) is required")
        audio = body.get("audio")
        if audio is not None and not isinstance(audio, bool):
            raise HTTPException(status_code=400, detail="audio must be true or false")
        idle_clip = body.get("idleClip")
        if idle_clip:
            try:
                store.path(idle_clip)
            except (pl.ClipError, pl.ClipNotFound) as exc:
                raise HTTPException(status_code=404, detail=f"idle clip: {exc}")
        try:
            if body["enabled"]:
                updates = pl.enable_updates(data, audio=audio, idle_clip=idle_clip)
            else:
                updates = pl.disable_updates(data)
                if pl.player_enabled(data):
                    control.stop(_mac(data))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        was = (pl.player_enabled(data), json.dumps(data.get("streams"), sort_keys=True))
        _save(filename, path, data, updates)
        new_data = json.loads(path.read_text(encoding="utf-8"))
        go2rtc_changed = _refresh_go2rtc()
        restarted = False
        if filename in getattr(camera_manager, "runtimes", {}) and (
                was != (pl.player_enabled(new_data), json.dumps(new_data.get("streams"), sort_keys=True)) or go2rtc_changed):
            try:
                camera_manager.restart(filename)
                restarted = True
            except CameraManagerError as exc:
                raise HTTPException(status_code=409, detail=str(exc))
        return {**_player_info(filename, new_data), "go2rtcReloaded": go2rtc_changed, "restarted": restarted}

    # --- play / stop ---------------------------------------------------------
    def _enabled_camera(camera: Any) -> Tuple[str, Dict[str, Any], List[int]]:
        filename, _, data = _resolve(camera)
        if not pl.player_enabled(data):
            raise HTTPException(status_code=409, detail=f"the video player is off for {filename}; "
                                "turn it on first (POST /api/sim/player {\"camera\": ..., \"enabled\": true})")
        cfg = pl.player_cfg(data)
        chans = [c["channel"] for c in (cfg.get("channels") or pl.channel_params(data))]
        return filename, data, chans

    @router.get("/api/sim/play")
    def play_status(camera: str = Query(...)):
        filename, data, chans = _enabled_camera(camera)
        return {"settings": filename, **control.status(_mac(data), chans)}

    @router.post("/api/sim/play")
    def play(body: Dict[str, Any] = Body(...)):
        """Play a clip. Body: {"camera", "clip", "loop": false, "channel": "all" | 0 | 1 | 2 | [..],
        "hold": 3}. The clip replaces the idle picture on those channels and ends (back to idle) or
        loops. hold: seconds its first frame stays frozen before it plays (default 3, rounded up to
        whole seconds, 0 = none, at most 30), so Frigate's motion detection settles first."""
        filename, data, chans = _enabled_camera(body.get("camera"))
        clip = body.get("clip")
        if not clip:
            raise HTTPException(status_code=400, detail="clip is required")
        try:
            info = store.info(str(clip))
        except pl.ClipError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except pl.ClipNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        if info.get("hasVideo") is False:
            raise HTTPException(status_code=400, detail=f"{clip} has no video stream")
        loop = body.get("loop", False)
        if not isinstance(loop, bool):
            raise HTTPException(status_code=400, detail="loop must be true or false")
        try:
            channels = _channels_arg(body.get("channel", body.get("channels")), chans)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        hold = body.get("hold", pl.feed.DEFAULT_HOLD_S)
        if hold is None:
            hold = pl.feed.DEFAULT_HOLD_S
        if isinstance(hold, bool) or not isinstance(hold, (int, float)) or not 0 <= hold <= pl.feed.MAX_HOLD_S:
            raise HTTPException(status_code=400, detail=f"hold must be 0..{pl.feed.MAX_HOLD_S} seconds")
        mac = _mac(data)
        control.play(mac, info["name"], loop=loop, channels=channels, duration=info.get("duration"), hold=hold)
        return {"settings": filename, **control.status(mac, chans)}

    @router.post("/api/sim/play/stop")
    def play_stop(body: Dict[str, Any] = Body(...)):
        filename, data, chans = _enabled_camera(body.get("camera"))
        mac = _mac(data)
        control.stop(mac)
        return {"settings": filename, **control.status(mac, chans)}

    return router
