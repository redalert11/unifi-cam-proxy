"""API for the onboarding wizard (GUI "Add camera", docs/roadmap.md Phase 3). Logic in Web/onboarding.py.

  GET  /api/onboarding/discover   ONVIF WS-Discovery; marks cameras the Bridge already uses
  POST /api/onboarding/probe      ONVIF probe (read-only) or ffprobe of hand-typed URLs, plus the plan
  POST /api/onboarding/streams    add the camera's go2rtc streams (credentials added server-side)
  POST /api/onboarding/settings   write the camera settings from the measured streams

The browser measures each new stream with the existing GET /api/flightcheck/{name}?full=true between
"streams" and "settings", and starts the camera with POST /api/cameras/{file}/start (adoption slot).
Responses carry no camera passwords.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import yaml
from fastapi import APIRouter, Body, HTTPException

from Web import onboarding as ob

log = logging.getLogger("onboarding")


def _random_mac() -> str:
    from Web.flight_check import resolve_mac

    return str(resolve_mac("", mac_mode="random")["value"]).upper()


def _latest_firmware() -> str:
    from Unifi.camera_data.camera_settings import CameraSettings

    return CameraSettings.fetch_latest_firmware_version(status="GA")


def build_router(
    settings_dir: Path,
    go2rtc: Any,
    discover: Callable[..., List[Dict[str, Any]]] = ob.discover,
    probe_onvif: Callable[..., Dict[str, Any]] = ob.probe_onvif,
    probe_urls: Callable[..., Dict[str, Any]] = ob.probe_urls,
    new_mac: Callable[[], str] = _random_mac,
    firmware: Callable[[], str] = _latest_firmware,
) -> APIRouter:
    router = APIRouter()
    settings_dir = Path(settings_dir)

    def _go2rtc_config() -> Dict[str, Any]:
        try:
            data = yaml.safe_load(go2rtc.read_config() or "") or {}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"go2rtc config unreadable: {exc}")
        return data if isinstance(data, dict) else {}

    def _settings_files() -> List[tuple]:
        out = []
        for path in sorted(settings_dir.glob("*_Settings.json")):
            try:
                out.append((path.name, json.loads(path.read_text(encoding="utf-8"))))
            except Exception:
                continue
        return out

    @router.get("/api/onboarding/discover")
    def discover_cameras(timeout: float = 4.0):
        in_use = ob.hosts_in_use(_go2rtc_config(), _settings_files())
        try:
            devices = discover(max(1.0, min(timeout, 10.0)), in_use)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"discovery failed: {exc}")
        return {"devices": devices}

    @router.post("/api/onboarding/probe")
    def probe(body: Dict[str, Any] = Body(...)):
        """Body: {"address": "host[:port]" | device-service URL, "username", "password"} for ONVIF, or
        {"urls": ["rtsp://...", "tapo://..."]} for cameras without ONVIF."""
        urls = [u for u in (body.get("urls") or []) if isinstance(u, str) and u.strip()]
        try:
            if urls:
                result = probe_urls(urls[:3])
            else:
                address = str(body.get("address") or "").strip()
                if not address:
                    raise HTTPException(status_code=400, detail="give an ONVIF address or stream URLs")
                result = probe_onvif(address, str(body.get("username") or ""), str(body.get("password") or ""))
        except ob.ProbeError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        config = _go2rtc_config()
        host = (result.get("host") or "").lower()
        names = ob.streams_by_host(config).get(host, []) if host else []
        sources = ob.stream_sources(config)
        existing = ob.match_existing({n: sources.get(n, []) for n in names}, result.get("profiles") or [])
        result["inUse"] = ob.hosts_in_use(config, _settings_files()).get(host, []) if host else []
        result["plan"] = ob.make_plan(result, existing)
        return result

    @router.post("/api/onboarding/streams")
    def add_streams(body: Dict[str, Any] = Body(...)):
        """Body: {"name", "channels": [{"existing": stream} | {"uri": url, "tapo": subtype}] (High first),
        "derive": [{width, height, fps}], "username", "password", "tapoPassword"}. Adds the new streams to go2rtc (refusing a
        name already used for another source) and reloads go2rtc. Returns the stream names, no URLs."""
        try:
            plan = ob.go2rtc_streams(str(body.get("name") or ""), list(body.get("channels") or []),
                                     list(body.get("derive") or []), str(body.get("username") or ""),
                                     str(body.get("password") or ""), str(body.get("tapoPassword") or ""))
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        new = {s["name"]: s["src"] for s in plan if s.get("src")}
        known = set(ob.stream_sources(_go2rtc_config()))
        missing = [s["name"] for s in plan if not s.get("src") and s["name"] not in known]
        if missing:
            raise HTTPException(status_code=400, detail=f"unknown go2rtc stream: {', '.join(missing)}")
        added: List[str] = []
        if new:
            config = _go2rtc_config()
            before = set(ob.stream_sources(config))
            try:
                merged = ob.merge_streams(config, new)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc))
            added = sorted(set(new) - before)
            if added:
                go2rtc.write_config(yaml.safe_dump(merged, sort_keys=False, width=4096))
                go2rtc.reload()
                log.info("onboarding: added go2rtc streams %s", ", ".join(added))
        return {"streams": [{"name": s["name"], "role": s["role"], "added": s["name"] in added,
                             "derived": bool(s.get("derived"))} for s in plan]}

    @router.post("/api/onboarding/settings")
    def write_settings(body: Dict[str, Any] = Body(...)):
        """Body: {"name", "model", "streams": [{"name", "summary"}] (flight-check summaries), "mic",
        "frigate", "ptz": {host, port, path, profile, username, password} | null}. Orders the streams
        into High/Medium/Low by width and writes a new settings file (random MAC)."""
        model = str(body.get("model") or "").strip()
        streams = [s for s in (body.get("streams") or []) if isinstance(s, dict) and s.get("name")]
        if not model:
            raise HTTPException(status_code=400, detail="choose a model")
        try:
            channels, warnings = ob.order_channels(streams)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        mac = new_mac()
        filename = ob.settings_filename(mac)
        path = settings_dir / filename
        if path.exists():
            raise HTTPException(status_code=409, detail=f"{filename} already exists")
        try:
            fw = firmware() or ""
        except Exception:
            fw = ""
        try:
            data = ob.build_camera_settings(model, mac, fw, channels, name=str(body.get("name") or "").strip(),
                                            mic=bool(body.get("mic")), frigate=bool(body.get("frigate")),
                                            ptz=body.get("ptz") if isinstance(body.get("ptz"), dict) else None)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        settings_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(path)
        log.info("onboarding: wrote %s (%s)", filename, model)
        return {
            "filename": filename,
            "mac": data["device"]["mac"],
            "model": model,
            "channels": [{"label": label, "stream": c["name"],
                          "width": ((c.get("summary") or {}).get("video") or {}).get("width"),
                          "height": ((c.get("summary") or {}).get("video") or {}).get("height")}
                         for label, c in zip(ob.CHANNEL_LABELS, channels)],
            "ptz": bool(data.get("ptz")),
            "frigate": data["frigate"]["enabled"],
            "warnings": warnings,
        }

    return router
