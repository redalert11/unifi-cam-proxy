"""Runtime link between the Bridge's cameras and Frigate (roadmap Phase 2).

Two jobs, both inside the Bridge container:
  1. Config sync (thread): every few seconds, build Frigate's camera config from the settings
     Protect sent each Frigate-enabled camera (Unifi/frigate_config.py). When it differs from
     Frigate's config file, write it and apply it: live for camera sections, a Frigate restart (s6,
     restarts the container) for global ones such as the detector model. go2rtc streams in the same
     file are kept (Web/frigate_go2rtc.py owns those; both writers share CONFIG_LOCK).
     The detector model is YOLOv9-s when its file is in Frigate's config volume, else Frigate's
     bundled SSDLite model (docs/frigate.md).
  2. Events (asyncio thread): read Frigate's websocket (ws://127.0.0.1:5000/ws, no MQTT broker)
     and turn `events` into Protect EventSmartDetect messages per camera
     (Unifi/frigate_events.py), `<camera>/motion` ON/OFF into EventSmartMotion, and
     `<camera>/audio/<label>` ON/OFF into EventSmartAudio.
     With motion detection off in Protect, no motion event starts and the config sync stops a running
     one; Frigate's own motion detection stays on (its object detection builds on it).
     Thumbnails: when an object's best score improves, Frigate's current detect frame is grabbed
     (worker thread, rate-limited) and filed at `leave` under the snapshot names Protect then asks
     for, so the camera crops around the object (Unifi/snapshot_crops.py).
     Crossing lines and loiter zones (Unifi/frigate_lines.py): the same `events` also feed a line /
     loiter translator per camera with lines or loiter zones in Protect; its events are separate
     Protect events (smartDetectLine, smartDetectLoiterZone), its thumbnails the frame of the crossing
     or of the start of loitering. Lines need nothing in Frigate's config, so a line drawn in Protect
     reaches the translator at the next sync; loiter zones are Frigate zones (live `zones` update).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import threading
import itertools
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import yaml

import requests

from Unifi.frigate_config import (YOLOV9_PATH, audio_channel, audio_types_enabled, build_config, camera_config, detect_stream,
                                  detector_model, motion_enabled, plan_changes, stream_has_audio)
from Unifi.frigate_events import FUNCTION_NAME, UPDATE_INTERVAL_S, FrigateAudioTranslator, FrigateDetectionTranslator
from Unifi.frigate_lines import FrigateLineLoiterTranslator, protect_lines, protect_loiter_zones
from Unifi.sim.audio import FUNCTION_NAME as AUDIO_FUNCTION_NAME, UPDATE_INTERVAL_S as AUDIO_INTERVAL_S
from Unifi import snapshot_crops
from Unifi.package_check import OwlDetector, PackageWatcher
from Unifi.package_detect import package_enabled
from Web.frigate_go2rtc import CONFIG_LOCK, FRIGATE_CONFIG

log = logging.getLogger("frigate_bridge")

FRIGATE_WS = os.environ.get("FRIGATE_WS_URL", "ws://127.0.0.1:5000/ws")
FRIGATE_API = os.environ.get("FRIGATE_API_URL", "http://127.0.0.1:5000/api")
GO2RTC_API = os.environ.get("GO2RTC_API_URL", "http://127.0.0.1:1984/api")
S6_FRIGATE_SERVICE = os.environ.get("FRIGATE_SERVICE", "/run/service/frigate")
SYNC_SECONDS = 5.0
MODEL_MIN_BYTES = 1_000_000
MODEL_SETTLE_SECONDS = 30.0
GRAB_MIN_INTERVAL_S = 0.5  # per tracked object: at most two frame grabs a second


def model_file_ready(path: Path, settle: float = MODEL_SETTLE_SECONDS, now: Optional[float] = None) -> bool:
    """The model file is there, plausibly complete (over 1 MB) and not still being written (unchanged
    for `settle` seconds). A half-copied file would make Frigate fail to start."""
    try:
        st = Path(path).stat()
    except OSError:
        return False
    now = time.time() if now is None else now
    return st.st_size >= MODEL_MIN_BYTES and now - st.st_mtime >= settle


def _live_update(topic: str) -> bool:
    """Ask Frigate to apply one section of its (already written) config file without a restart.
    Frigate re-reads the whole file on config/set; the update itself re-sets a value that is
    already there (mqtt.enabled), the topic says which camera section to publish."""
    try:
        r = requests.put(f"{FRIGATE_API}/config/set", timeout=15,
                         json={"requires_restart": 0, "update_topic": topic, "config_data": {"mqtt": {"enabled": False}}})
        return r.status_code == 200 and bool((r.json() or {}).get("success"))
    except Exception as exc:
        log.warning("Frigate live update %s failed: %s", topic, exc)
        return False


def _go2rtc_has_audio(channel: str) -> Optional[bool]:
    """Whether a go2rtc stream's source sends audio, from go2rtc's stream info (no reader is opened).
    None while unknown (go2rtc down, or no producer running yet)."""
    try:
        r = requests.get(f"{GO2RTC_API}/streams", params={"src": channel}, timeout=3)
        return stream_has_audio(r.json()) if r.status_code == 200 else None
    except Exception:
        return None


def _frigate_frame(camera: str) -> Optional[bytes]:
    """Frigate's current detect frame of a camera (JPEG at detect size, no boxes drawn). This is the
    frame the event boxes belong to; it is served from memory in a few ms. (go2rtc's frame.jpeg of
    the High stream waits for the next keyframe, 1-2 s, and then no longer matches the box.)"""
    try:
        r = requests.get(f"{FRIGATE_API}/{camera}/latest.jpg", timeout=3)
        if r.status_code == 200 and r.content[:2] == b"\xff\xd8":
            return r.content
    except Exception as exc:
        log.debug("Frigate frame of %s not grabbed: %s", camera, exc)
    return None


def _frigate_up() -> bool:
    try:
        return requests.get(f"{FRIGATE_API}/version", timeout=3).status_code == 200
    except Exception:
        return False


def _restart_frigate() -> bool:
    """Frigate's own restart (and its s6 finish script) stops the whole container; Docker's restart
    policy brings it back. Only used when a global section (detector, model, ...) changes."""
    try:
        subprocess.run(["s6-svc", "-r", S6_FRIGATE_SERVICE], check=True, timeout=10, capture_output=True)
        return True
    except Exception as exc:
        log.warning("Frigate restart failed: %s", exc)
        return False


def _status_note(payload: Dict[str, Any]) -> str:
    """Log detail for line / loiter messages: ' (line 1 person A2B=1 B2A=0 add=1/0)' / ' (loiter zone 2)'."""
    lines = payload.get("linesStatus")
    if isinstance(lines, dict) and lines:
        parts = []
        for lid, st in lines.items():
            counts = [f"{t} A2B={c.get('crosslineA2B', 0)} B2A={c.get('crosslineB2A', 0)}"
                      f" add={c.get('crosslineA2BAdd', 0)}/{c.get('crosslineB2AAdd', 0)}"
                      for t, c in st.items() if isinstance(c, dict)]
            parts.append(f"line {lid} " + ", ".join(counts))
        return " (" + "; ".join(parts) + ")"
    loiter = payload.get("loiterZonesStatus")
    if isinstance(loiter, dict) and loiter:
        return " (loiter zone " + ", ".join(sorted(loiter)) + ")"
    return ""


class FrigateBridge:
    def __init__(self, camera_manager: Any, settings_dir: Path, frigate_config: Path = FRIGATE_CONFIG,
                 restart: Callable[[], bool] = _restart_frigate, ws_url: str = FRIGATE_WS,
                 live_update: Callable[[str], bool] = _live_update, frigate_up: Callable[[], bool] = _frigate_up,
                 model_file: Path = Path(YOLOV9_PATH),
                 audio_probe: Callable[[str], Optional[bool]] = _go2rtc_has_audio,
                 frame_grab: Callable[[str], Optional[bytes]] = _frigate_frame, grab_executor: Any = None,
                 package_detector: Any = None, full_frame: Optional[Callable[[str], Optional[bytes]]] = None,
                 package_threads: bool = True, package_options: Optional[Dict[str, Any]] = None, hardware: Any = None) -> None:
        self.hardware = hardware  # Web/hardware_api.HardwareManager: detector and decoding from the owner's choice
        self.frame_grab = frame_grab
        # Package check (Unifi/package_check.py): one detector shared by the cameras, loaded on first use.
        self.package_detector = package_detector
        self.full_frame = full_frame or self._full_frame
        self.package_threads = package_threads
        self.package_options = dict(package_options or {})  # PackageWatcher keywords (settle, dwell, sleep...)
        self.package_watchers: Dict[str, PackageWatcher] = {}
        self._grab_executor = grab_executor
        self._last_grab: Dict[Any, float] = {}
        self.crops = {"grabbed": 0, "failed": 0, "filed": 0}
        self.audio_probe = audio_probe
        self.audio_sources: Dict[str, bool] = {}  # go2rtc channel -> source has audio (once known)
        self.audio_translators: Dict[str, FrigateAudioTranslator] = {}
        self.audio_in = 0
        self.model_file = Path(model_file)
        self.model = "ssdlite"
        self.live_update = live_update
        self.frigate_up = frigate_up
        self.live_updates = 0
        self.camera_manager = camera_manager
        self.settings_dir = Path(settings_dir)
        self.frigate_config = Path(frigate_config)
        self.restart = restart
        self.ws_url = ws_url
        self.cameras: Dict[str, Dict[str, Any]] = {}  # frigate name -> {file, width, height}
        self.translators: Dict[str, FrigateDetectionTranslator] = {}
        self.line_translators: Dict[str, FrigateLineLoiterTranslator] = {}
        self._tracker_ids: Dict[str, Any] = {}  # frigate name -> trackerID counter shared by its translators
        self.ws_connected = False
        self.last_sync: Optional[str] = None
        self.last_error = ""
        self.restarts = 0
        self.events_in = 0
        self._motion_lock = threading.Lock()  # the events and the config sync both start / stop motion
        self._stop = threading.Event()
        self._threads: list = []

    # --- config ----------------------------------------------------------------
    def _camera_settings(self) -> Dict[str, Dict[str, Any]]:
        out = {}
        for path in sorted(self.settings_dir.glob("*_Settings.json")):
            try:
                out[path.name] = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
        return out

    def _audio_source(self, channel: Optional[str]) -> bool:
        """Whether the channel's source has audio; asked once go2rtc knows (the answer is kept)."""
        if not channel:
            return False
        if channel not in self.audio_sources:
            found = self.audio_probe(channel)
            if found is None:
                return False
            self.audio_sources[channel] = found
        return self.audio_sources[channel]

    def desired(self) -> Dict[str, Dict[str, Any]]:
        cams, meta = {}, {}
        for filename, settings in self._camera_settings().items():
            if not (settings.get("frigate") or {}).get("enabled"):
                continue
            built = camera_config(settings, audio_source=self._audio_source(audio_channel(settings)))
            if built is None:
                continue
            name, cfg = built
            cams[name] = cfg
            audio = cfg.get("audio") or {}
            # Only Protect's smart-detect zones (z<id>) gate zone events; loiter zones (l<id>_<s>) don't.
            smart_zones = any(str(z).startswith("z") for z in (cfg.get("zones") or {}))
            meta[name] = {"file": filename, "mac": (settings.get("device") or {}).get("mac") or filename.split("_", 1)[0],
                          "width": cfg["detect"]["width"], "height": cfg["detect"]["height"],
                          "stream": (detect_stream(settings) or {}).get("go2rtcChannel"), "zones": smart_zones,
                          "audioSource": "audio" in cfg, "audioTypes": audio_types_enabled(settings) if audio.get("enabled") else [],
                          "lines": protect_lines(settings), "loiter": protect_loiter_zones(settings)}
        self.cameras = meta
        # Lines or loiter zones changed in Protect (or the detect size): end running line / loiter
        # events, the next Frigate event builds a translator with the new settings. No Frigate restart.
        for name, t in list(self.line_translators.items()):
            m = meta.get(name)
            if m is None or t.key != (m["width"], m["height"], m["lines"], m["loiter"]):
                self.line_translators.pop(name, None)
                for p in t.end():
                    self._send_line(name, p)
        for name in [n for n in self.audio_translators if n not in meta]:
            self.audio_translators.pop(name)
        for name, t in self.audio_translators.items():
            t.types = meta[name]["audioTypes"]
        # Motion detection switched off in Protect: stop a running motion event (Frigate's OFF may be far off).
        for name in meta:
            self._motion(name)
        return cams

    def _hardware_plan(self) -> Optional[Dict[str, Any]]:
        """Detector and decoding from the hardware choice; None (the defaults) when there is no manager or
        it fails: a hardware problem must not stop the config sync."""
        if self.hardware is None:
            return None
        try:
            return self.hardware.plan()
        except Exception:
            log.exception("Hardware plan failed: keeping the default detector and decoding")
            return None

    def sync_once(self) -> bool:
        """Write Frigate's config if the Bridge's part changed and apply it: live where Frigate
        can (camera add/remove/sections), restart only for global changes. True if written."""
        cams = self.desired()
        hw_plan = self._hardware_plan()  # before the lock: the first call asks the runtimes (seconds)
        with CONFIG_LOCK:
            try:
                current = yaml.safe_load(self.frigate_config.read_text(encoding="utf-8")) if self.frigate_config.is_file() else {}
            except Exception:
                current = {}
            current = current if isinstance(current, dict) else {}
            # Switching model restarts Frigate (and the container), so switch once: the settle wait
            # applies only to a switch, not to a model Frigate already runs.
            in_use = (current.get("model") or {}).get("path") == YOLOV9_PATH
            yolov9 = model_file_ready(self.model_file, settle=0 if in_use else MODEL_SETTLE_SECONDS)
            if hw_plan and hw_plan["needsYolov9"]:
                yolov9 = True  # the ONNX detector (NVIDIA) cannot run the bundled OpenVINO model
            self.model = "yolov9" if yolov9 else "ssdlite"
            extra = {"detectors": hw_plan["detectors"], "hwaccel": hw_plan["hwaccel"]} if hw_plan else {}
            new = build_config(current, cams, detector_model(yolov9), **extra)
            if new == current:
                return False
            plan = plan_changes(current, new)
            tmp = self.frigate_config.with_suffix(".tmp")
            tmp.write_text(yaml.safe_dump(new, sort_keys=False), encoding="utf-8")
            os.replace(tmp, self.frigate_config)
        # Detect sizes or zones may have changed: start those cameras' detections afresh.
        for name in list(self.translators):
            meta = self.cameras.get(name)
            t = self.translators[name]
            if meta is None or (t.width, t.height, t.require_zone) != (meta["width"], meta["height"], meta["zones"]):
                self.translators.pop(name, None)
        self.last_sync = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if not self.frigate_up():
            log.info("Frigate config written; Frigate is not up, it reads the file when it starts")
            return True
        restart = plan["restart"]
        if not restart:
            for topic in plan["topics"]:
                if self.live_update(topic):
                    self.live_updates += 1
                else:
                    restart = True
                    break
        if restart and self.restart():
            self.restarts += 1
        log.info("Frigate config updated (%d camera(s)): %s", len(cams),
                 "restart" if restart else ", ".join(plan["topics"]) or "no camera change")
        return True

    def _sync_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.sync_once()
                self.last_error = ""
            except Exception as exc:
                self.last_error = f"sync: {exc}"
                log.exception("Frigate config sync failed")
            self._stop.wait(SYNC_SECONDS)

    # --- events ----------------------------------------------------------------
    def _wss(self, name: str):
        meta = self.cameras.get(name)
        if meta is None:
            return None
        runtime = getattr(self.camera_manager, "runtimes", {}).get(meta["file"])
        service = getattr(runtime, "wss_service", None)
        # WssService wraps the WssManager thread, which has the live connection (send_event, smart, motion).
        wss = getattr(service, "_manager", None) or service
        return wss if wss is not None and hasattr(wss, "is_connected") and wss.is_connected() else None

    def _translator(self, name: str) -> Optional[FrigateDetectionTranslator]:
        meta = self.cameras.get(name)
        if meta is None:
            return None
        t = self.translators.get(name)
        if t is None:
            next_id, clock = self._event_hooks(name)

            # Without Protect zones (not sent yet), every detection counts; with zones, only those inside one.
            def on_best(tid, coord, n=name):
                self._on_best(n, tid, coord)

            t = FrigateDetectionTranslator(meta["width"], meta["height"], require_zone=meta["zones"],
                                           next_event_id=next_id, clock=clock, on_best=on_best,
                                           next_tracker=self._next_tracker(name))
            self.translators[name] = t
        return t

    def _next_tracker(self, name: str) -> Callable[[], int]:
        """The camera's trackerID counter, shared by its zone and line / loiter translators (and kept when
        they are rebuilt), so a trackerID is never reused for another object or event."""
        if name not in self._tracker_ids:
            self._tracker_ids[name] = itertools.count(1).__next__
        return self._tracker_ids[name]

    def _event_hooks(self, name: str):
        """(next eventId, clock) of the camera: its smart-detect simulator's, so simulated and Frigate
        events share one eventId counter and the video stream clock."""
        def next_id(n=name):
            wss = self._wss(n)
            return wss.smart._next_event_id() if wss is not None else 0

        def clock(n=name):
            wss = self._wss(n)
            if wss is not None:
                return wss.smart._clock()
            now = int(time.time() * 1000)
            return {"clockMonotonic": 0, "clockStream": 0, "clockStreamRate": 1000, "clockWall": now}
        return next_id, clock

    def _line_translator(self, name: str) -> Optional[FrigateLineLoiterTranslator]:
        """The camera's line / loiter translator; None when Protect has no line or loiter zone for it."""
        meta = self.cameras.get(name)
        if meta is None or not (meta.get("lines") or meta.get("loiter")):
            return None
        t = self.line_translators.get(name)
        if t is None:
            next_id, clock = self._event_hooks(name)

            def on_frame(kind, tid, coord, n=name):
                self._on_best(n, tid, coord, kind)

            t = FrigateLineLoiterTranslator(meta["width"], meta["height"], meta["lines"], meta["loiter"],
                                            next_event_id=next_id, clock=clock, next_tracker=self._next_tracker(name),
                                            on_frame=on_frame)
            self.line_translators[name] = t
            log.info("%s: %d line(s), %d loiter zone(s) from Protect", name, len(t.lines), len(t.loiter))
        return t

    def _audio_translator(self, name: str) -> Optional[FrigateAudioTranslator]:
        meta = self.cameras.get(name)
        if meta is None:
            return None
        t = self.audio_translators.get(name)
        if t is None:
            # The camera's AudioSimulator owns the eventId counter and the stream clock.
            def next_id(n=name):
                wss = self._wss(n)
                return wss.audio._next_event_id() if wss is not None else 0

            def clock(n=name):
                wss = self._wss(n)
                if wss is not None:
                    return wss.audio._clock()
                now = int(time.time() * 1000)
                return {"clockMonotonic": 0, "clockStream": 0, "clockStreamRate": 1000, "clockWall": now}

            t = FrigateAudioTranslator(meta.get("audioTypes", []), next_event_id=next_id, clock=clock)
            self.audio_translators[name] = t
        return t

    # --- thumbnails ------------------------------------------------------------
    def _crops(self, name: str) -> Optional[snapshot_crops.SnapshotCrops]:
        meta = self.cameras.get(name)
        return snapshot_crops.for_camera(meta["mac"]) if meta and meta.get("mac") else None

    def _on_best(self, name: str, tid: int, coord: List[int], kind: Optional[str] = None) -> None:
        """An object's best score improved (kind line / loiter: it crossed a line, started loitering):
        grab the frame (in a worker thread, never here)."""
        store = self._crops(name)
        if store is None:
            return
        now = time.monotonic()
        key = (name, kind, tid)
        if now - self._last_grab.get(key, -1e9) < GRAB_MIN_INTERVAL_S:
            return
        self._last_grab[key] = now
        if len(self._last_grab) > 256:
            for k in [k for k, t in self._last_grab.items() if now - t > 60]:
                self._last_grab.pop(k, None)
        if self._grab_executor is None:
            self._grab_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="FrigateGrab")
        self._grab_executor.submit(self._grab, name, store, tid, list(coord), kind)

    def _grab(self, name: str, store: snapshot_crops.SnapshotCrops, tid: int, coord: List[int],
              kind: Optional[str] = None) -> None:
        jpeg = self.frame_grab(name)
        if jpeg:
            store.put_frame(tid, jpeg, coord, kind)
            self.crops["grabbed"] += 1
        else:
            self.crops["failed"] += 1

    def _file_crops(self, name: str, leave: Dict[str, Any]) -> None:
        """Before the leave goes out: file each object's best frame under the name Protect will ask for."""
        store = self._crops(name)
        snaps = leave.get("smartDetectSnapshots") or []
        if store is None or not snaps:
            return
        kind = "line" if "linesStatus" in leave else "loiter" if "loiterZonesStatus" in leave else None
        n = store.file_leave(snaps, leave.get("smartDetectSnapshotFullFoV") or "", snaps[0].get("trackerID"), kind)
        self.crops["filed"] += n
        log.info("%s: %d thumbnail(s) filed (crop around the object) for %d object(s)", name, n, len(snaps))

    def _send(self, name: str, payload: Dict[str, Any], function: str = FUNCTION_NAME) -> None:
        wss = self._wss(name)
        if wss is None:
            return
        try:
            wss.send_event(function, payload)
            log.info("%s: %s %s%s eventId=%s", name, function,
                     payload.get("edgeType") or ",".join(f"{k}={v}" for k, v in payload.items() if k.startswith("alrm") and v != "none"),
                     _status_note(payload), payload.get("eventId"))
        except Exception as exc:
            log.warning("%s: send failed: %s", name, exc)

    # --- package check ------------------------------------------------------------
    def _full_frame(self, name: str) -> Optional[bytes]:
        """The camera's High stream as one JPEG (go2rtc frame.jpeg waits for a keyframe, 1-2 s; fine
        here, nothing is matched to a box). Falls back to Frigate's detect frame."""
        wss = self._wss(name)
        settings = getattr(wss, "settings", None)
        channel = settings.get("streams.stream0.go2rtcChannel") if settings is not None else None
        if channel:
            try:
                r = requests.get(f"{GO2RTC_API}/frame.jpeg", params={"src": channel}, timeout=10)
                if r.status_code == 200 and r.content[:2] == b"\xff\xd8":
                    return r.content
            except Exception as exc:
                log.debug("%s: High frame not grabbed: %s", name, exc)
        return self.frame_grab(name)

    def _package_trigger(self, name: str) -> None:
        """A person event ended: look for a parcel left in a package zone (cameras with package on)."""
        wss = self._wss(name)
        if wss is None or not package_enabled(getattr(wss, "settings", None)):
            return
        w = self.package_watchers.get(name)
        if w is None:
            if self.package_detector is None:
                self.package_detector = OwlDetector()

            def settings(n=name):
                cur = self._wss(n)
                return cur.settings if cur is not None else None

            w = PackageWatcher(name, self.package_detector, grab=lambda n=name: self.full_frame(n), settings=settings,
                               report=lambda box, score, zone, jpeg, n=name: self._report_package(n, box, score, zone, jpeg),
                               **self.package_options)
            self.package_watchers[name] = w
        w.trigger(start_thread=self.package_threads)

    def _report_package(self, name: str, box: List[int], score: float, zone: int, jpeg: bytes) -> None:
        wss = self._wss(name)
        if wss is None:
            return
        payload = wss.smart.package_detected(confidence=max(1, min(100, int(round(score * 100)))), zone=zone,
                                             coord=box, tracker_id=self._next_tracker(name)())
        store = self._crops(name)
        if store is not None:
            for snap in payload.get("smartDetectSnapshots") or []:
                store.file_frame(snap["smartDetectSnapshot"], jpeg, snap.get("framingRect"))
            if payload.get("smartDetectSnapshotFullFoV"):
                store.file_frame(payload["smartDetectSnapshotFullFoV"], jpeg, None)
        self._send(name, payload)

    def _send_line(self, name: str, payload: Dict[str, Any]) -> None:
        if payload.get("edgeType") == "leave":
            self._file_crops(name, payload)
        self._send(name, payload)

    # --- motion ----------------------------------------------------------------
    def _motion_enabled(self, name: str) -> bool:
        """Protect's motion switch, read from the settings file so a change counts at once."""
        try:
            path = self.settings_dir / self.cameras[name]["file"]
            return motion_enabled(json.loads(path.read_text(encoding="utf-8")))
        except Exception as exc:
            log.warning("%s: motion switch not read, taken as on: %s", name, exc)
            return True

    def _motion(self, name: str, state: Optional[str] = None) -> None:
        """Start / stop the camera's motion event for Frigate's motion ON / OFF (None: only check the
        switch). With motion detection off in Protect: never a start, and a running event is stopped."""
        wss = self._wss(name)
        if wss is None:
            return
        try:
            with self._motion_lock:
                active = bool(wss.motion.active)
                if active and (state == "OFF" or not self._motion_enabled(name)):
                    wss.simulate_motion("stop")
                elif not active and state == "ON" and self._motion_enabled(name):
                    wss.simulate_motion("start")
        except Exception as exc:
            log.debug("%s: motion %s not sent: %s", name, state or "stop", exc)

    def handle(self, message: Dict[str, Any]) -> None:
        topic = message.get("topic") or ""
        payload = message.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                pass
        if topic == "events" and isinstance(payload, dict):
            name = (payload.get("after") or payload.get("before") or {}).get("camera")
            t = self._translator(name)
            if t is None:
                return
            self.events_in += 1
            for p in t.on_event(payload):
                if p.get("edgeType") == "leave":
                    self._file_crops(name, p)
                self._send(name, p)
            lt = self._line_translator(name)
            if lt is not None:
                for p in lt.on_event(payload):
                    self._send_line(name, p)
            if payload.get("type") == "end" and (payload.get("after") or {}).get("label") == "person":
                self._package_trigger(name)
        elif topic.count("/") == 2 and topic.split("/")[1] == "audio" and payload in ("ON", "OFF"):
            name, _, label = topic.split("/")
            t = self._audio_translator(name)
            if t is None:
                return
            self.audio_in += 1
            for p in t.on_label(label, payload):
                self._send(name, p, AUDIO_FUNCTION_NAME)
        elif topic == "audio_detections" and isinstance(payload, dict):
            for name, labels in payload.items():
                t = self.audio_translators.get(name)
                if t is not None and isinstance(labels, dict):
                    t.on_scores(labels)
        elif topic.endswith("/motion") and topic.count("/") == 1 and payload in ("ON", "OFF"):
            self._motion(topic.split("/", 1)[0], payload)

    async def _ticker(self) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(UPDATE_INTERVAL_S)
            for name, t in list(self.translators.items()):
                p = t.tick()
                if p is not None:
                    await asyncio.get_running_loop().run_in_executor(None, self._send, name, p)
            for name, lt in list(self.line_translators.items()):
                for p in lt.tick():
                    await asyncio.get_running_loop().run_in_executor(None, self._send_line, name, p)

    async def _audio_ticker(self) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(AUDIO_INTERVAL_S)
            for name, t in list(self.audio_translators.items()):
                p = t.tick()
                if p is not None:
                    await asyncio.get_running_loop().run_in_executor(None, self._send, name, p, AUDIO_FUNCTION_NAME)

    def _end_audio(self) -> None:
        """Frigate's websocket is gone, so no OFF will come: end running audio events (and line / loiter
        events: the objects' next positions won't come either)."""
        for name, t in list(self.audio_translators.items()):
            p = t.end()
            if p is not None:
                self._send(name, p, AUDIO_FUNCTION_NAME)
        for name, lt in list(self.line_translators.items()):
            for p in lt.end():
                self._send_line(name, p)

    async def _ws_loop(self) -> None:
        import websockets

        while not self._stop.is_set():
            try:
                async with websockets.connect(self.ws_url, max_size=None, open_timeout=10) as ws:
                    self.ws_connected = True
                    log.info("connected to Frigate websocket %s", self.ws_url)
                    async for raw in ws:
                        try:
                            msg = json.loads(raw)
                        except Exception:
                            continue
                        if isinstance(msg, dict):
                            await asyncio.get_running_loop().run_in_executor(None, self.handle, msg)
            except Exception as exc:
                if self.ws_connected:
                    log.warning("Frigate websocket closed: %s", exc)
            self.ws_connected = False
            await asyncio.get_running_loop().run_in_executor(None, self._end_audio)
            await asyncio.sleep(3)

    def _event_thread(self) -> None:
        async def main():
            await asyncio.gather(self._ws_loop(), self._ticker(), self._audio_ticker())
        asyncio.run(main())

    # --- lifecycle / status ------------------------------------------------------
    def start(self) -> None:
        for target, name in ((self._sync_loop, "FrigateSync"), (self._event_thread, "FrigateEvents")):
            th = threading.Thread(target=target, daemon=True, name=name)
            th.start()
            self._threads.append(th)

    def status(self) -> Dict[str, Any]:
        cams = {}
        for name, meta in self.cameras.items():
            t = self.translators.get(name)
            a = self.audio_translators.get(name)
            lt = self.line_translators.get(name)
            cams[meta["file"]] = {"frigateCamera": name, "detectStream": meta.get("stream"),
                                  "detectSize": [meta["width"], meta["height"]],
                                  "protectConnected": self._wss(name) is not None,
                                  "detection": t.status() if t else {"active": False, "objects": [], "sent": 0},
                                  "audioSource": meta.get("audioSource", False), "audioTypes": meta.get("audioTypes", []),
                                  "audio": a.status() if a else {"active": False, "types": [], "labels": [], "sent": 0},
                                  "linesLoiter": lt.status() if lt else {"lines": [x.id for x in meta.get("lines", ())],
                                                                         "loiterZones": [z.id for z in meta.get("loiter", ())],
                                                                         "lineEvent": False, "loiterEvent": False,
                                                                         "crossings": 0, "sent": 0},
                                  "package": (self.package_watchers[name].status() if name in self.package_watchers
                                              else None)}
        return {"websocket": self.ws_connected, "lastConfigWrite": self.last_sync, "restarts": self.restarts,
                "model": self.model, "hardware": dict(self.hardware.applied) if self.hardware is not None else None,
                "liveUpdates": self.live_updates,
                "eventsIn": self.events_in, "audioIn": self.audio_in, "thumbnails": dict(self.crops), "error": self.last_error,
                "packageDetector": (self.package_detector.error or "ready") if self.package_detector is not None else None,
                "cameras": cams}
