"""Frigate config from Protect's settings (roadmap Phase 2: Protect is the only place to configure).

Pure functions: each Bridge camera with `frigate.enabled` becomes one Frigate camera, built from
the settings Protect last sent that camera (stored by the Bridge as `lastReceived.<message>`):

  ChangeSmartDetectSettings  enableSmartDetect      -> objects.track (Protect type -> COCO labels)
                             zones.N {coord, sensitivity, objectTypes} -> zones zN + score filters
                             loiterZones.N {coord, loiterTriggerTimeMaps} -> zones lN_<seconds> with
                               loitering_time (one zone per trigger time; Unifi/frigate_lines.py reports them)
                             lines.N: nothing in Frigate (it has no line crossing); the Bridge detects
                               crossings from the object tracks (Unifi/frigate_lines.py)
  ChangeSmartMotionSettings / ChangeAnalyticsSettings  zones.N.level (= 100 - Protect's sensitivity)
                                                        -> motion.threshold, from the most sensitive zone
                             Only the messages of the methods the camera declares count (motion_methods).
                             enable / sendEvents: nothing in Frigate (its object detection needs its
                               motion detection); the Bridge sends no motion events (Web/frigate_bridge.py)
  ChangeIspSettings          masks.N.coord           -> motion.mask + objects.mask (privacy)
  ChangeAudioEventsSettings  enableAlrm<Type>        -> audio.listen (Frigate audio labels), only when
                                                        the source has audio (separate ?audio input)

Coordinates: Protect sends a flat 0..1000 list [x1, y1, x2, y2, ...]; Frigate takes relative
0..1 "x1,y1,x2,y2,...". With flip / mirror on, Protect sends the smart-detect zones turned; they are
turned back (zone_coords), because nothing turns the picture. Frigate only detects: recording and snapshots stay off (Protect records).
The curves are first guesses.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

from Unifi.drivers.source_audio import mic_volume
from Unifi.sim.audio import AUDIO_TYPES

# Protect's motion methods (camera feature `motionDetect`): method, the message it sends, its on switch.
MOTION_MESSAGES = (("enhanced", "ChangeSmartMotionSettings", "enable"),
                   ("stable", "ChangeAnalyticsSettings", "sendEvents"))

# Protect smart-detect type -> Frigate (COCO) labels, and back.
PROTECT_TO_LABELS: Dict[str, Tuple[str, ...]] = {
    "person": ("person",),
    "vehicle": ("car", "truck", "bus", "motorcycle", "bicycle"),
    "animal": ("dog", "cat", "bird", "horse"),
}
LABEL_TO_PROTECT: Dict[str, str] = {lab: typ for typ, labs in PROTECT_TO_LABELS.items() for lab in labs}

DETECTOR = {"ov": {"type": "openvino", "device": "GPU"}}
HWACCEL_DEFAULT = "preset-vaapi"
# Frigate's bundled OpenVINO model (SSDLite MobileNet v2, COCO): the fallback.
MODEL = {
    "width": 300,
    "height": 300,
    "input_tensor": "nhwc",
    "input_pixel_format": "bgr",
    "path": "/openvino-model/ssdlite_mobilenet_v2.xml",
    "labelmap_path": "/openvino-model/coco_91cl_bkgr.txt",
}
# YOLOv9-s 320x320 ONNX (COCO 80 classes), used when the file is in Frigate's config volume. It is
# GPL-3.0 (WongKinYiu/yolov9), so it is not in this repo: see docs/frigate.md. Settings from Frigate's
# docs for YOLOv9 on OpenVINO. Frigate's coco-80 labelmap folds bus (5) and truck (7) into car; the
# labelmap override keeps them apart so objects.track truck/bus are valid (all three are Protect vehicle).
YOLOV9_PATH = "/config/model_cache/yolov9-s-320.onnx"
YOLOV9_MODEL = {
    "model_type": "yolo-generic",
    "width": 320,
    "height": 320,
    "input_tensor": "nchw",
    "input_dtype": "float",
    "path": YOLOV9_PATH,
    "labelmap_path": "/labelmap/coco-80.txt",
    "labelmap": {5: "bus", 7: "truck"},
}
# Frigate's go2rtc RTSP server inside the container. Video only: a talk-back (sendonly) audio track in
# the offer, e.g. from a tapo:// source, stalls ffmpeg's probe; detection needs no audio.
RESTREAM = "rtsp://127.0.0.1:8554/{stream}?video"
# Audio for Frigate's audio detection: its own input, audio tracks only (never the unfiltered URL,
# whose talk-back track stalls ffmpeg).
AUDIO_RESTREAM = "rtsp://127.0.0.1:8554/{stream}?audio"
DETECT_FPS = 5
# Seconds without the sound before Frigate ends its audio event (Frigate's default is 30).
AUDIO_MAX_NOT_HEARD = 10
# Protect audio type (ChangeAudioEventsSettings enableAlrm<Type>) -> Frigate audio labels
# (/audio-labelmap.txt in Frigate 0.18, YAMNet classes). In priority order: a label in two rows
# (alarm) goes to the first type Protect enabled. Frigate has no carbon-monoxide label.
AUDIO_LABELS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("alrmSmoke", ("smoke_detector", "fire_alarm")),
    ("alrmBurglar", ("car_alarm", "alarm")),
    ("alrmCmonx", ("alarm",)),
    ("alrmSiren", ("siren", "civil_defense_siren")),
    ("alrmBabyCry", ("crying",)),
    ("alrmSpeak", ("speech",)),
    ("alrmBark", ("bark", "dog")),
    ("alrmCarHorn", ("honk", "air_horn")),
    ("alrmGlassBreak", ("glass", "shatter", "breaking")),
)
# features.smartDetect entries that turn on Protect's crossing-line UI (see smart_detect_features).
LINE_FEATURES = ("lineCrossing", "lineCrossingCounting")
# Global sections the Bridge owns: changing them needs a Frigate restart (which restarts the
# container). Camera sections are applied live (Frigate's PUT /api/config/set update topics).
GLOBAL_KEYS = ("detectors", "model", "ffmpeg", "record", "snapshots", "mqtt")
LIVE_CAMERA_FIELDS = ("detect", "ffmpeg", "motion", "objects", "zones", "record", "snapshots", "audio")


def plan_changes(current: Dict[str, Any], new: Dict[str, Any]) -> Dict[str, Any]:
    """How to apply new over current: restart (a global section changed) or live update topics."""
    restart = any((current or {}).get(k) != new.get(k) for k in GLOBAL_KEYS)
    cur = (current or {}).get("cameras") or {}
    nxt = new.get("cameras") or {}
    topics: List[str] = []
    for name in sorted(set(cur) - set(nxt)):
        topics.append(f"config/cameras/{name}/remove")
    for name in sorted(set(nxt) - set(cur)):
        topics.append(f"config/cameras/{name}/add")
    for name in sorted(set(nxt) & set(cur)):
        for field in LIVE_CAMERA_FIELDS:
            if (cur[name] or {}).get(field) != (nxt[name] or {}).get(field):
                topics.append(f"config/cameras/{name}/{field}")
    return {"restart": restart, "topics": topics}


def camera_name(mac: str) -> str:
    """Frigate camera name for a Bridge camera: ucp_<mac without colons, lower case>."""
    return "ucp_" + re.sub(r"[^0-9a-f]", "", str(mac).lower())


def mac_from_camera_name(name: str) -> Optional[str]:
    m = re.fullmatch(r"ucp_([0-9a-f]{12})", name or "")
    return m.group(1).upper() if m else None


def coords(flat: Iterable[Any]) -> Optional[str]:
    """Protect 0..1000 [x1, y1, x2, y2, ...] -> Frigate relative "x1,y1,x2,y2,..." (None if < 3 points)."""
    vals = [v for v in (flat or []) if isinstance(v, (int, float))]
    if len(vals) < 6 or len(vals) % 2:
        return None
    return ",".join(f"{max(0.0, min(1.0, v / 1000.0)):.3f}".rstrip("0").rstrip(".") or "0" for v in vals)


def zone_coords(coord: Any, settings: Any) -> Any:
    """A smart-detect zone's flat `coord` list, turned back to where the owner drew it.

    With flip on in Protect (ChangeIspSettings) the zones arrive with y as 1000 - y, with mirror on
    with x as 1000 - x (tests/fixtures/flip-mirror-probe-7.3.74.json, ispSettings.isFlippedVertical and
    isFlippedHorizontal). Not for lines, loiter zones and privacy masks: whether Protect turns those
    is not known (docs/settings-honesty.md, Q5)."""
    isp = _last(settings, "ChangeIspSettings")
    turned = [isp.get(key) == 1 for key in ("mirror", "flip")]  # x, y
    if not isinstance(coord, list) or not any(turned):
        return coord
    return [1000 - v if turned[i % 2] and isinstance(v, (int, float)) else v for i, v in enumerate(coord)]


def score_threshold(sensitivity: Any) -> float:
    """Protect sensitivity 0..100 (higher = more detections) -> Frigate threshold (0.85 .. 0.55)."""
    try:
        s = max(0, min(100, int(sensitivity)))
    except (TypeError, ValueError):
        s = 50
    return round(0.85 - 0.30 * s / 100.0, 2)


def motion_threshold(sensitivity: Any) -> int:
    """Protect motion sensitivity 0..100 (higher = more sensitive) -> Frigate motion.threshold
    (50 .. 10, lower = more sensitive; 30 at 50). Not the wire's zones.N.level: see motion_sensitivity()."""
    try:
        s = max(0, min(100, int(sensitivity)))
    except (TypeError, ValueError):
        s = 50
    return int(round(50 - 0.4 * s))


def _last(settings: Dict[str, Any], fn: str) -> Dict[str, Any]:
    lr = settings.get("lastReceived") or {}
    val = lr.get(fn) if isinstance(lr, dict) else None
    return val if isinstance(val, dict) else {}


def motion_methods(settings: Dict[str, Any]) -> List[str]:
    """Motion methods the camera declares to Protect: the feature `motionDetect` (missing = stable),
    from the same place the hello takes the features (WssProtocol._camera_features)."""
    candidates = ((settings.get("device") or {}).get("features"), settings.get("features"),
                  (settings.get("capabilities") or {}).get("features"), settings.get("capabilities"))
    features = next((f for f in candidates if f is not None), None)
    methods = features.get("motionDetect") if isinstance(features, dict) else None
    return methods if isinstance(methods, list) else ["stable"]


def _motion_messages(settings: Dict[str, Any]) -> List[Tuple[Dict[str, Any], bool]]:
    """(message, on) for each stored motion message of a declared method. Protect sends a message only for
    a declared method, so another stored one is stale. Its switch is on when motion is on AND that
    method is the chosen one."""
    declared = motion_methods(settings)
    out = []
    for method, fn, switch in MOTION_MESSAGES:
        msg = _last(settings, fn)
        if method in declared and msg:
            out.append((msg, msg.get(switch) not in (False, 0)))
    return out


def motion_sensitivity(settings: Dict[str, Any]) -> int:
    """Protect's motion sensitivity of the camera's most sensitive motion zone (50 when none is stored).
    The wire value is turned around: zones.N.level = 100 - sensitivity, in both motion messages."""
    messages = _motion_messages(settings)
    # The chosen method's message; with motion off, any current one.
    motion = next((m for m, on in messages if on), messages[0][0] if messages else {})
    zones = motion.get("zones")
    found = []
    for z in (zones.values() if isinstance(zones, dict) else []):
        try:
            found.append(100 - max(0, min(100, int(z["level"]))))
        except (KeyError, TypeError, ValueError):
            continue
    return max(found, default=50)


def motion_enabled(settings: Dict[str, Any]) -> bool:
    """Protect's motion detection switch: on if a declared method's message is on, or while none of
    them has been stored."""
    messages = _motion_messages(settings)
    return not messages or any(on for _msg, on in messages)


def detect_stream(settings: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Stream Frigate detects on: frigate.detectStream if set, else the Medium stream, else High."""
    streams = settings.get("streams") or {}
    wanted = (settings.get("frigate") or {}).get("detectStream")
    candidates = [s for s in (streams.get("stream1"), streams.get("stream0"), streams.get("stream2")) if isinstance(s, dict)]
    if wanted:
        candidates = [s for s in streams.values() if isinstance(s, dict) and s.get("go2rtcChannel") == wanted] + candidates
    for s in candidates:
        if s.get("go2rtcChannel") and s.get("width") and s.get("height"):
            return s
    return None


def tracked_labels(enabled_types: Iterable[str]) -> List[str]:
    out: List[str] = []
    for t in enabled_types or []:
        for lab in PROTECT_TO_LABELS.get(t, ()):
            if lab not in out:
                out.append(lab)
    return out


def audio_types_enabled(settings: Dict[str, Any]) -> List[str]:
    """Protect audio types enabled for the camera (ChangeAudioEventsSettings enableAlrm<Type> = 1)."""
    flags = _last(settings, "ChangeAudioEventsSettings")
    return [t for t in AUDIO_TYPES if flags.get("enableAlrm" + t[len("alrm"):]) in (1, True, "1")]


def audio_listen(types: Iterable[str]) -> List[str]:
    """Frigate audio labels to listen for, for these Protect audio types."""
    wanted = set(types or [])
    out: List[str] = []
    for typ, labels in AUDIO_LABELS:
        if typ in wanted:
            out += [lab for lab in labels if lab not in out]
    return out


def audio_label_type(label: str, types: Iterable[str]) -> Optional[str]:
    """Protect audio type for a Frigate audio label, among the enabled types (None: not reported)."""
    wanted = set(types or [])
    for typ, labels in AUDIO_LABELS:
        if typ in wanted and label in labels:
            return typ
    return None


def stream_has_audio(info: Any) -> Optional[bool]:
    """Whether a go2rtc stream (GET /api/streams?src=<name>) receives audio from its source:
    True / False once a producer is running, None while that isn't known yet. Only recvonly audio
    counts; sendonly audio is the camera's talk-back."""
    medias = [m for p in ((info or {}).get("producers") or []) if isinstance(p, dict) for m in (p.get("medias") or [])]
    if not medias:
        return None
    return any(isinstance(m, str) and m.startswith("audio") and "recvonly" in m for m in medias)


def audio_channel(settings: Dict[str, Any]) -> Optional[str]:
    """go2rtc stream Frigate listens to: the High stream (always read, since Protect records it),
    else the detect stream."""
    high = (settings.get("streams") or {}).get("stream0")
    if isinstance(high, dict) and high.get("go2rtcChannel"):
        return high["go2rtcChannel"]
    return (detect_stream(settings) or {}).get("go2rtcChannel")


def audio_min_volume(volume: Any) -> int:
    """Protect's microphone volume (0..100, ChangeVideoSettings.audio.volume) -> Frigate's audio
    min_volume (RMS below which no sound is classified): 100 -> 25, 50 -> 262, 0 -> 500.

    Protect has no audio-detection sensitivity of its own, so its mic volume stands in for it.
    Frigate's default (500) is too strict for a real indoor camera mic: music at talking volume
    next to the Tapo C210 measured RMS 27-228 (-58..-43 dBFS) and was never classified; the quiet room
    measured RMS 8-12 (-72 dBFS mean). 25 at full volume sits about twice above the room's noise."""
    try:
        vol = max(0, min(100, int(volume)))
    except (TypeError, ValueError):
        vol = 100
    return int(round(500 - 4.75 * vol))


# Protect loiter trigger time: ms, 1..300000 (smartDetectLoiterZoneTrigger.loiterTriggerTime, default 5000;
# Protect's UI offers 10 s by default and 15 s .. 5 min). Frigate's loitering_time is whole seconds.
LOITER_ZONE_RE = re.compile(r"l(\d+)_(\d+)")


def loiter_seconds(ms: Any) -> int:
    try:
        return max(1, int(round(float(ms) / 1000.0)))
    except (TypeError, ValueError):
        return 5


def loiter_triggers(zone: Dict[str, Any]) -> Dict[str, int]:
    """Protect type -> loiter seconds, from a ChangeSmartDetectSettings loiterZones.N entry.

    Protect sends `loiterTriggerTimeMaps` as {"0": {objectType, loiterTriggerTime}, ...} (Object.assign of
    the trigger list) and `objectTypes` as the trigger types. No triggers: the zone does not loiter-detect
    (Protect's UI marks a zone as a loiter zone only when it has triggers)."""
    maps = zone.get("loiterTriggerTimeMaps")
    items = maps.values() if isinstance(maps, dict) else (maps if isinstance(maps, list) else [])
    out: Dict[str, int] = {}
    for t in items:
        if isinstance(t, dict) and t.get("objectType") in PROTECT_TO_LABELS:
            out[t["objectType"]] = loiter_seconds(t.get("loiterTriggerTime", 5000))
    return out


def loiter_zones(loiter: Any, labels: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    """Frigate zones for Protect's loiter zones: `l<id>_<seconds>` per distinct trigger time, with
    loitering_time and the labels of the types that use that time (only tracked labels). Frigate puts
    the zone in an object's current_zones once the object has been in it that long."""
    tracked = set(labels or [])
    out: Dict[str, Dict[str, Any]] = {}
    for zid, z in sorted((loiter or {}).items(), key=lambda kv: str(kv[0])) if isinstance(loiter, dict) else []:
        if not isinstance(z, dict) or not str(zid).isdigit():
            continue
        poly = coords(z.get("coord"))
        if poly is None:
            continue
        by_secs: Dict[int, List[str]] = {}
        for typ, secs in loiter_triggers(z).items():
            by_secs.setdefault(secs, []).extend(lab for lab in PROTECT_TO_LABELS[typ] if lab in tracked)
        for secs, labs in sorted(by_secs.items()):
            if labs:
                out[f"l{int(zid)}_{secs}"] = {"coordinates": poly, "objects": labs, "loitering_time": secs}
    return out


def loiter_zone_id(name: str) -> Optional[int]:
    """Protect loiter zone id of a Frigate zone name written by loiter_zones (None for other zones)."""
    m = LOITER_ZONE_RE.fullmatch(name or "")
    return int(m.group(1)) if m else None


def camera_config(settings: Dict[str, Any], audio_source: bool = False) -> Optional[Tuple[str, Dict[str, Any]]]:
    """(frigate camera name, camera config) for one Bridge camera, or None if it isn't Frigate-enabled.
    audio_source: audio_channel() has audio (the caller asks go2rtc); adds the audio input and
    Frigate's audio detection for the audio types Protect enabled. The input stays while the source
    has audio, so Protect turning types on/off only changes the `audio` section."""
    if not (settings.get("frigate") or {}).get("enabled"):
        return None
    mac = (settings.get("device") or {}).get("mac")
    stream = detect_stream(settings)
    if not mac or stream is None:
        return None
    smart = _last(settings, "ChangeSmartDetectSettings")
    enabled = smart.get("enableSmartDetect")
    if not isinstance(enabled, list):
        enabled = ["person", "vehicle", "animal"]  # Protect hasn't sent smart-detect settings yet
    labels = tracked_labels(enabled)

    zones: Dict[str, Any] = {}
    best: Dict[str, int] = {}  # label -> highest zone sensitivity
    for zid, z in sorted((smart.get("zones") or {}).items(), key=lambda kv: str(kv[0])):
        if not isinstance(z, dict):
            continue
        poly = coords(zone_coords(z.get("coord"), settings))
        if poly is None:
            continue
        # Only tracked labels: Frigate refuses a zone object that objects.track lacks.
        zlabels = [lab for lab in tracked_labels(z.get("objectTypes") or enabled) if lab in labels]
        if not zlabels:
            continue
        sens = z.get("sensitivity", 50)
        zones[f"z{zid}"] = {"coordinates": poly, "objects": zlabels}
        for lab in zlabels:
            best[lab] = max(best.get(lab, 0), int(sens) if isinstance(sens, (int, float)) else 50)
    zones.update(loiter_zones(smart.get("loiterZones"), labels))
    filters = {}
    for lab in labels:
        thr = score_threshold(best.get(lab, 50))
        filters[lab] = {"threshold": thr, "min_score": round(max(0.3, thr - 0.15), 2)}

    masks = []
    isp = _last(settings, "ChangeIspSettings")
    for m in (isp.get("masks") or {}).values():
        poly = coords(m.get("coord")) if isinstance(m, dict) else None
        if poly:
            masks.append(poly)

    cfg: Dict[str, Any] = {
        "ffmpeg": {"inputs": [{"path": RESTREAM.format(stream=stream["go2rtcChannel"]),
                               "input_args": "preset-rtsp-restream", "roles": ["detect"]}]},
        "detect": {"enabled": True, "width": int(stream["width"]), "height": int(stream["height"]), "fps": DETECT_FPS},
        "objects": {"track": labels, "filters": filters},
        "motion": {"threshold": motion_threshold(motion_sensitivity(settings))},
        "record": {"enabled": False},
        "snapshots": {"enabled": False},
    }
    if audio_source:
        cfg["ffmpeg"]["inputs"].append({"path": AUDIO_RESTREAM.format(stream=audio_channel(settings)),
                                        "input_args": "preset-rtsp-restream", "roles": ["audio"]})
        listen = audio_listen(audio_types_enabled(settings))
        volume = mic_volume(settings)  # 0 = microphone off in Protect: no audio detection at all
        cfg["audio"] = {"enabled": bool(listen) and volume > 0, "listen": listen,
                        "max_not_heard": AUDIO_MAX_NOT_HEARD, "min_volume": audio_min_volume(volume)}
    if zones:
        cfg["zones"] = zones
    if masks:
        cfg["motion"]["mask"] = masks
        cfg["objects"]["mask"] = masks
    return camera_name(mac), cfg


def detector_model(yolov9: bool) -> Dict[str, Any]:
    """Frigate's `model` section: YOLOv9-s when its file is available, else the bundled SSDLite.
    Switching changes a global section, so it needs a Frigate restart (whole container)."""
    src = YOLOV9_MODEL if yolov9 else MODEL
    return {k: dict(v) if isinstance(v, dict) else v for k, v in src.items()}


def build_config(current: Dict[str, Any], cameras: Dict[str, Dict[str, Any]],
                 model: Optional[Dict[str, Any]] = None, detectors: Optional[Dict[str, Any]] = None,
                 hwaccel: Optional[str] = HWACCEL_DEFAULT) -> Dict[str, Any]:
    """Frigate's config with the Bridge-owned sections replaced; everything else kept.
    `model` is detector_model(...) (default: the bundled SSDLite model). `detectors` and `hwaccel`
    come from the hardware choice (Unifi/hardware.py): default OpenVINO on the iGPU and VAAPI decoding;
    hwaccel None decodes on the CPU (no hwaccel_args)."""
    cfg = dict(current or {})
    cfg["detectors"] = detectors if detectors is not None else DETECTOR
    cfg["model"] = model if model is not None else detector_model(False)
    ffmpeg = dict(cfg.get("ffmpeg") or {})
    if hwaccel:
        ffmpeg["hwaccel_args"] = hwaccel
    else:
        ffmpeg.pop("hwaccel_args", None)
    cfg["ffmpeg"] = ffmpeg
    cfg["record"] = {"enabled": False}
    cfg["snapshots"] = {"enabled": False}
    cfg["cameras"] = dict(sorted(cameras.items()))
    cfg.setdefault("mqtt", {"enabled": False})
    return cfg


def smart_detect_features(features: Dict[str, Any]) -> Dict[str, Any]:
    """Camera features with smart detection declared, so Protect sends smart-detect settings and
    zones to a Frigate-enabled camera (e.g. a G4 PTZ, which doesn't declare it by itself).

    A camera with a microphone (features.mic) also declares the audio types Frigate can detect
    (AUDIO_LABELS): Protect only offers audio detections, and only sends ChangeAudioEventsSettings
    for them, when the camera lists them in smartDetect (featureFlags.smartDetectAudioTypes; Test Camera's
    G4 Dome lists alrm* types, a G4 PTZ none).

    Crossing lines (Unifi/frigate_lines.py): `lineCrossing` gives featureFlags.hasLineCrossing (Protect
    shows the "Crossing line" zone type), `lineCrossingCounting` gives hasLineCrossingCounting (the
    direction A->B / B->A / both and the counters). Protect 7.3.74 derives both flags from
    features.smartDetect; neither is an object type (smartDetectTypes keeps only object types).
    Loiter zones need no flag: Protect's UI offers "Loitering" in every smart-detect zone."""
    out = dict(features or {})
    types = list(out.get("smartDetect") or [])
    wanted = ["person", "vehicle", "animal"] + list(LINE_FEATURES)
    if out.get("mic"):
        wanted += [typ for typ, _labels in AUDIO_LABELS]
    for t in wanted:
        if t not in types:
            types.append(t)
    out["smartDetect"] = types
    return out
