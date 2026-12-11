"""Protect image and stream settings -> the real camera over ONVIF (roadmap Phase 4).

Protect sends ChangeIspSettings (image: brightness, contrast, IR, WDR, ...) and ChangeVideoSettings
(per channel: bitRateVbrMax, fps, nMultiplier). For a camera with an ONVIF backend and
settings["onvif"]["applySettings"] = true, the Bridge applies what changed to the real camera:

  Imaging  SetImagingSettings          Brightness, ColorSaturation, Contrast, Sharpness, IrCutFilter,
                                       WideDynamicRange (only elements the camera's GetOptions lists)
  Media    SetVideoEncoderConfiguration RateControl.BitrateLimit (kbit/s), RateControl.FrameRateLimit,
  (Media2)                              GovLength (= nMultiplier * fps); Resolution is never changed

Rules (docs/onvif-settings.md):
- Only fields whose value changed since Protect's previous message are applied, so turning the
  switch on does not push Protect's whole stored state onto the camera.
- Read the current configuration and options first, clamp into the camera's ranges, send a Set
  only when something differs, read back, and record what the camera really took
  (settings["onvifState"]); the ChangeVideoSettings reply then reports the camera's bitrate/fps.
- Runs in a background thread per camera: the Protect connection loop never waits on the camera.
  Requests arriving meanwhile are merged; Set rounds are at least `minIntervalS` (2 s) apart.
- The ONVIF client only allows Get* plus the two Set operations above (no network, users, time,
  firmware, PTZ, ...). Every Set is logged with before/after values, never with credentials.
- Capabilities (onvifState.encoders / onvifState.channels): each encoder's options and current
  values are read (Get* only) when Protect connects, at most every CAPS_REFRESH_S. After a Set the
  read-back tells per field whether the camera honoured it; a field the camera ignores or rejects
  is not set again until its options change or `recheckDays` pass. Unifi/drivers/channel_caps.py
  turns this into the ranges Protect's channel controls get in the ChangeVideoSettings reply.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import urlparse
from xml.sax.saxutils import quoteattr

NS_DEVICE = "http://www.onvif.org/ver10/device/wsdl"
NS_MEDIA = "http://www.onvif.org/ver10/media/wsdl"
NS_MEDIA2 = "http://www.onvif.org/ver20/media/wsdl"
NS_IMAGING = "http://www.onvif.org/ver20/imaging/wsdl"
NS_SCHEMA = "http://www.onvif.org/ver10/schema"

ET.register_namespace("tt", NS_SCHEMA)

# Operations the settings client may send. Anything else (SetNetworkInterfaces, CreateUsers,
# SetSystemDateAndTime, SystemReboot, firmware upgrade, PTZ, ...) is refused before it leaves.
SET_OPERATIONS = frozenset({"SetImagingSettings", "SetVideoEncoderConfiguration"})

# Protect fields this module applies. The rest of ChangeIspSettings (hue, denoise, focus, flip,
# masks, ...) stays stored/echoed (hue has no ONVIF equivalent; flip/masks are normaliser work).
SCALAR_FIELDS = {  # Protect ISP field -> ONVIF ImagingSettings20 element (Protect 0..100)
    "brightness": "Brightness",
    "saturation": "ColorSaturation",
    "contrast": "Contrast",
    "sharpness": "Sharpness",
}
IR_FIELDS = ("irLedMode", "irLedLevel", "icrSwitchMode")
WDR_FIELDS = ("wdr", "hdrMode")
ISP_FIELDS = tuple(SCALAR_FIELDS) + IR_FIELDS + WDR_FIELDS
VIDEO_FIELDS = ("bitRateVbrMax", "fps", "nMultiplier")
# Order of ImagingSettings20's xs:sequence; a Set must list its elements in this order.
IMAGING_ORDER = ("BacklightCompensation", "Brightness", "ColorSaturation", "Contrast", "Exposure", "Focus",
                 "IrCutFilter", "Sharpness", "WideDynamicRange", "WhiteBalance", "Extension")
WDR_LEVEL_MAX = 3  # Protect ispSettings.wdr is 0..3
UNLIMITED_BITRATE = 2147483647
DEFAULT_MIN_INTERVAL_S = 2.0
# Encoder options and current values are re-read (Get* only) at most this often, when Protect sends
# ChangeVideoSettings (it does at every connect and whenever it opens a stream).
CAPS_REFRESH_S = 600.0
# A field the camera ignored or rejected is retried after this many days even if its options did not
# change (e.g. a firmware update that starts honouring it but publishes the same ranges).
DEFAULT_RECHECK_DAYS = 7.0
# Encoder fields (as in encoder_values) <-> the Protect field that asks for them.
ENCODER_FIELDS = {"bitrate_kbps": "bitRateVbrMax", "fps": "fps", "gov_length": "nMultiplier"}
# Learned per field: honoured (read-back changed), ignored (Set accepted, read-back unchanged),
# rejected (the camera answered a one-field Set with a fault); from the options: fixed (min == max).
NOT_HONOURED = ("ignored", "rejected")


class OnvifSettingsError(Exception):
    pass


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(elem: Optional[ET.Element], name: str) -> Optional[ET.Element]:
    if elem is None:
        return None
    for c in elem:
        if _local(c.tag) == name:
            return c
    return None


def _first(*elems: Optional[ET.Element]) -> Optional[ET.Element]:
    """First element that exists (an Element with no children is falsy, so never use `or`)."""
    return next((e for e in elems if e is not None), None)


def _path(elem: Optional[ET.Element], *names: str) -> Optional[ET.Element]:
    for n in names:
        elem = _child(elem, n)
    return elem


def _num(text: Any) -> Optional[float]:
    try:
        return float(str(text).strip())
    except (TypeError, ValueError):
        return None


def _fmt(v: float) -> str:
    """ONVIF xs:float/xs:int text: integers without a decimal point."""
    return str(int(round(v))) if abs(v - round(v)) < 1e-9 else f"{v:.3f}".rstrip("0").rstrip(".")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _truthy(v: Any) -> bool:
    return v is True or str(v).strip().lower() in ("1", "true", "yes", "on")


# --------------------------------------------------------------------------- pure mapping
Range = Tuple[float, float]


def usable_range(rng: Optional[Range]) -> bool:
    return rng is not None and rng[0] is not None and rng[1] is not None and rng[1] > rng[0]


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _snap(v: float, lo: float, hi: float) -> float:
    """Whole numbers for integer ranges such as 0..100 or 0..255; fractions kept for 0..1 ranges."""
    if float(lo).is_integer() and float(hi).is_integer() and hi - lo >= 10:
        return float(round(v))
    return round(v, 3)


def scale_to_onvif(value: Any, rng: Optional[Range]) -> Optional[float]:
    """Protect 0..100 -> the camera's ONVIF range (GetOptions Min/Max). None: not settable.

    Same curve as Protect's own third-party ONVIF driver (scalarToOnvif): min + v/100 * (max - min),
    rounded when the range is integral, clamped."""
    v = _num(value)
    if v is None or not usable_range(rng):
        return None
    lo, hi = rng  # type: ignore[misc]
    return clamp(_snap(lo + clamp(v, 0, 100) / 100.0 * (hi - lo), lo, hi), lo, hi)


def scale_from_onvif(value: Any, rng: Optional[Range]) -> Optional[int]:
    """The camera's ONVIF value -> Protect 0..100 (for the applied report)."""
    v = _num(value)
    if v is None or not usable_range(rng):
        return None
    lo, hi = rng  # type: ignore[misc]
    return int(clamp(round((v - lo) / (hi - lo) * 100), 0, 100))


def ir_cut_mode(isp: Dict[str, Any]) -> Optional[str]:
    """Protect's IR setting -> ONVIF IrCutFilter mode (ON = filter in = day, OFF = night, AUTO).

    On the wire Protect 7.3.74 sends the camera encoding (cameraIrLedMode / cameraIrLedLevel):
    irLedMode "auto" (Auto, Auto filter only, Custom...) or "manual" with irLedLevel 0 (IR "Off":
    always day) or > 0 (IR "On": always night). The model values on/off/... are accepted too."""
    mode = str(isp.get("irLedMode") or "").strip()
    if not mode:
        return None
    if mode == "manual":
        level = _num(isp.get("irLedLevel"))
        if level is None:
            return None
        return "OFF" if level > 0 else "ON"
    if mode == "on":
        return "OFF"
    if mode == "off":
        return "ON"
    if mode in ("auto", "autoFilterOnly", "custom", "customFilterOnly"):
        return "AUTO"
    return None


def wdr_target(isp: Dict[str, Any], level_range: Optional[Range]) -> Tuple[str, Optional[float]]:
    """Protect wdr 0..3 / hdrMode -> (WideDynamicRange Mode, Level or None)."""
    wdr = _num(isp.get("wdr")) or 0
    hdr = str(isp.get("hdrMode") or "").lower() in ("superhdr", "on", "1", "true")
    if wdr <= 0 and not hdr:
        return "OFF", None
    level = None
    if usable_range(level_range) and wdr > 0:
        lo, hi = level_range  # type: ignore[misc]
        level = _snap(lo + clamp(wdr, 0, WDR_LEVEL_MAX) / WDR_LEVEL_MAX * (hi - lo), lo, hi)
    return "ON", level


def isp_changes(previous: Optional[Dict[str, Any]], incoming: Dict[str, Any]) -> Set[str]:
    """Applied ISP fields whose value in this message differs from Protect's previous one.
    previous None (nothing stored yet): every applied field present counts as changed."""
    prev = previous if isinstance(previous, dict) else None
    out = set()
    for k in ISP_FIELDS:
        if k not in incoming or incoming[k] is None:
            continue
        if prev is None or prev.get(k) != incoming[k]:
            out.add(k)
    return out


def video_changes(previous_video: Optional[Dict[str, Any]], incoming_video: Dict[str, Any]) -> Dict[str, Set[str]]:
    """{videoN: fields} that changed. null in Protect's message = unchanged (bitRateVbrMax is null
    while autoBitrate is on: the camera keeps its own value)."""
    prev = previous_video if isinstance(previous_video, dict) else None
    out: Dict[str, Set[str]] = {}
    for vid, cfg in (incoming_video or {}).items():
        if not re.fullmatch(r"video\d+", str(vid)) or not isinstance(cfg, dict):
            continue
        before = (prev or {}).get(vid) if prev is not None else None
        fields = set()
        for k in VIDEO_FIELDS:
            v = cfg.get(k)
            if v is None:
                continue
            if prev is None or not isinstance(before, dict) or before.get(k) != v:
                fields.add(k)
        if fields:
            out[vid] = fields
    return out


def imaging_targets(desired: Dict[str, Any], changed: Iterable[str], options: Dict[str, Any],
                    current: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """ONVIF ImagingSettings elements to set (only those that differ from the camera) and the
    Protect fields skipped with the reason."""
    changed = set(changed)
    targets: Dict[str, Any] = {}
    skipped: Dict[str, str] = {}
    for field, elem in SCALAR_FIELDS.items():
        if field not in changed:
            continue
        v = scale_to_onvif(desired.get(field), options.get(elem))
        if v is None:
            skipped[field] = f"camera has no settable {elem} range"
            continue
        cur = _num(current.get(elem))
        if cur is None or abs(cur - v) > 1e-6:
            targets[elem] = v
    if changed & set(IR_FIELDS):
        mode = ir_cut_mode(desired)
        modes = options.get("IrCutFilterModes") or []
        if mode is None:
            skipped["irLedMode"] = "unknown IR mode"
        elif mode not in modes:
            skipped["irLedMode"] = f"camera has no IrCutFilter {mode} (modes: {modes or 'none'})"
        elif current.get("IrCutFilter") != mode:
            targets["IrCutFilter"] = mode
    if changed & set(WDR_FIELDS):
        wdr_opts = options.get("WideDynamicRange") or {}
        modes = wdr_opts.get("Mode") or []
        mode, level = wdr_target(desired, wdr_opts.get("Level"))
        if mode not in modes:
            skipped["wdr"] = f"camera has no WideDynamicRange {mode} (modes: {modes or 'none'})"
        else:
            cur = current.get("WideDynamicRange") or {}
            want = {"Mode": mode}
            if level is not None and mode == "ON":
                want["Level"] = level
            cur_level = _num(cur.get("Level"))
            if cur.get("Mode") != mode or ("Level" in want and (cur_level is None or abs(cur_level - want["Level"]) > 1e-6)):
                targets["WideDynamicRange"] = want
    return targets, skipped


def normalize_bitrate_kbps(v: Any) -> Optional[int]:
    n = _num(v)
    if n is None:
        return None
    if n < 0 or int(n) == UNLIMITED_BITRATE:
        return 0
    return int(n)


def encoder_targets(desired: Dict[str, Any], changed: Iterable[str], options: Dict[str, Any],
                    current: Dict[str, Any], blocked: Optional[Dict[str, str]] = None
                    ) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """Encoder values to set: {bitrate_kbps, fps, gov_length} (only those that differ from the camera).

    desired: Protect's channel values (bitRateVbrMax bit/s, fps, nMultiplier = keyframe interval in
    seconds). GovLength = nMultiplier * fps, recomputed when either changes.
    blocked: {encoder field: reason} for fields this camera is known to ignore or reject
    (learned_blocks); they are not sent again and are reported as skipped."""
    changed = set(changed)
    blocked = blocked or {}
    targets: Dict[str, Any] = {}
    skipped: Dict[str, str] = {}
    fps_cur = _num(current.get("fps"))
    fps_eff = fps_cur
    if "fps" in changed:
        want = _num(desired.get("fps"))
        fps_opts = options.get("fps_values")
        fps_rng = options.get("fps_range")
        if want is None or want <= 0:
            skipped["fps"] = "no frame rate"
        elif "fps" in blocked:
            skipped["fps"] = blocked["fps"]
        else:
            if fps_opts:
                want = min(fps_opts, key=lambda f: (abs(f - want), -f))
            elif fps_rng and fps_rng[0] is not None and fps_rng[1] is not None:
                want = clamp(want, fps_rng[0], fps_rng[1])
            fps_eff = want
            if fps_cur is None or abs(fps_cur - want) > 1e-6:
                targets["fps"] = want
    if "bitRateVbrMax" in changed:
        bps = _num(desired.get("bitRateVbrMax"))
        if bps is None or bps <= 0:
            skipped["bitRateVbrMax"] = "no bitrate (auto bitrate)"
        else:
            kbps = float(round(bps / 1000.0))
            rng = options.get("bitrate_range")
            if rng and rng[0] is not None and rng[1] is not None:
                kbps = clamp(kbps, rng[0], rng[1])
            cur = normalize_bitrate_kbps(current.get("bitrate_kbps"))
            if cur is None or cur != int(kbps):
                if "bitrate_kbps" in blocked:
                    skipped["bitRateVbrMax"] = blocked["bitrate_kbps"]
                else:
                    targets["bitrate_kbps"] = int(kbps)
    if "gov_length" in blocked and ("nMultiplier" in changed or "fps" in targets):
        if "nMultiplier" in changed:
            skipped["nMultiplier"] = blocked["gov_length"]
    elif ("nMultiplier" in changed or "fps" in targets) and current.get("gov_length") is not None:
        n = _num(desired.get("nMultiplier"))
        if n is None or n <= 0 or not fps_eff:
            if "nMultiplier" in changed:
                skipped["nMultiplier"] = "no keyframe interval or frame rate"
        else:
            gov = float(round(n * fps_eff))
            rng = options.get("gov_range")
            if rng and rng[0] is not None and rng[1] is not None:
                gov = clamp(gov, rng[0], rng[1])
            cur = _num(current.get("gov_length"))
            if cur is None or int(cur) != int(gov):
                targets["gov_length"] = int(gov)
    elif "nMultiplier" in changed:
        skipped["nMultiplier"] = "encoder has no GovLength"
    return targets, skipped


def encoder_report(enc: Dict[str, Any]) -> Dict[str, Any]:
    """Camera encoder values in Protect's terms (for onvifState and the ChangeVideoSettings reply)."""
    out: Dict[str, Any] = {}
    kbps = normalize_bitrate_kbps(enc.get("bitrate_kbps"))
    if kbps:
        out["bitRateVbrMax"] = kbps * 1000
    fps = _num(enc.get("fps"))
    if fps:
        out["fps"] = int(fps) if float(fps).is_integer() else fps
    gov = _num(enc.get("gov_length"))
    if gov:
        out["govLength"] = int(gov)
        if fps:
            out["nMultiplier"] = max(1, int(round(gov / fps)))
    if enc.get("width") and enc.get("height"):
        out["width"], out["height"] = enc["width"], enc["height"]
    return out


def map_channels(profiles: List[Dict[str, Any]], streams: Dict[str, Any],
                 explicit: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
    """Protect channel (video1..3) -> ONVIF profile.

    explicit: settings["onvif"]["channels"] = {"video1": "<profile token>", ...}. Otherwise by size:
    videoN is fed from settings["streams"]["stream<N-1>"]; it maps to the H.264/H.265 profile whose
    encoder has exactly that resolution. One profile is driven by one channel only (the first),
    e.g. the Tapo's 720p sub-stream feeding both Medium and Low is driven by video2."""
    usable = [p for p in profiles if p.get("encoder_token") and str(p.get("encoding") or "").upper() in ("H264", "H265")]
    by_token = {p["token"]: p for p in usable}
    out: Dict[str, Dict[str, Any]] = {}
    taken: Set[str] = set()
    if isinstance(explicit, dict) and explicit:
        for vid, tok in sorted(explicit.items()):
            p = by_token.get(str(tok))
            if p and p["encoder_token"] not in taken:
                out[vid] = p
                taken.add(p["encoder_token"])
        return out
    for i in range(1, 4):
        vid = f"video{i}"
        st = (streams or {}).get(f"stream{i - 1}") or {}
        w, h = st.get("width"), st.get("height")
        if not w or not h:
            continue
        p = next((p for p in usable if p.get("width") == w and p.get("height") == h and p["encoder_token"] not in taken), None)
        if p:
            out[vid] = p
            taken.add(p["encoder_token"])
    return out


def map_report_channels(profiles: List[Dict[str, Any]], streams: Dict[str, Any],
                        explicit: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
    """Protect channel -> {"profile", "drivenBy"} for reporting ranges.

    Like map_channels, plus channels whose stream comes from a profile another channel already drives
    (Driveway: video3 shows the Tapo's 720p sub-stream that video2 drives). Those report the encoder's
    values as fixed: changing them in Protect would change nothing."""
    driven = map_channels(profiles, streams, explicit)
    out = {vid: {"profile": p, "drivenBy": vid} for vid, p in driven.items()}
    by_encoder = {p["encoder_token"]: vid for vid, p in driven.items()}
    usable = [p for p in profiles if p.get("encoder_token") and str(p.get("encoding") or "").upper() in ("H264", "H265")]
    for i in range(1, 4):
        vid = f"video{i}"
        if vid in out:
            continue
        p = None
        if isinstance(explicit, dict) and explicit.get(vid):
            p = next((q for q in usable if q["token"] == str(explicit[vid])), None)
        if p is None:
            st = (streams or {}).get(f"stream{i - 1}") or {}
            w, h = st.get("width"), st.get("height")
            if w and h:
                p = next((q for q in usable if q.get("width") == w and q.get("height") == h), None)
        if p is not None and p["encoder_token"] in by_encoder:
            out[vid] = {"profile": p, "drivenBy": by_encoder[p["encoder_token"]]}
    return out


def encoder_key(token: str) -> str:
    """An encoder token as a settings key (dotted keys: no dots or odd characters)."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(token)) or "_"


def _jsonable_range(rng: Optional[Range]) -> Optional[List[float]]:
    if rng is None or rng[0] is None or rng[1] is None:
        return None
    return [_int_if_whole(rng[0]), _int_if_whole(rng[1])]


def _int_if_whole(v: Any) -> Any:
    n = _num(v)
    if n is None:
        return None
    return int(n) if float(n).is_integer() else n


def caps_options(options: Dict[str, Any]) -> Dict[str, Any]:
    """parse_encoder_options -> what onvifState stores (JSON: lists, whole numbers as int)."""
    out: Dict[str, Any] = {
        "bitrate_kbps": _jsonable_range(options.get("bitrate_range")),
        "fps": _jsonable_range(options.get("fps_range")),
        "gov_length": _jsonable_range(options.get("gov_range")),
    }
    if options.get("fps_values"):
        out["fps_values"] = [_int_if_whole(v) for v in sorted(options["fps_values"])]
    return out


def options_fingerprint(options: Dict[str, Any]) -> str:
    return json.dumps(caps_options(options), sort_keys=True)


def caps_current(enc: Dict[str, Any]) -> Dict[str, Any]:
    """encoder_values -> onvifState current values."""
    return {
        "bitrate_kbps": normalize_bitrate_kbps(enc.get("bitrate_kbps")),
        "fps": _int_if_whole(enc.get("fps")),
        "gov_length": _int_if_whole(enc.get("gov_length")),
        "width": enc.get("width"),
        "height": enc.get("height"),
        "encoding": enc.get("encoding"),
    }


def fixed_fields(options: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Fields the camera's options leave no choice for (min == max, or one frame rate)."""
    out: Dict[str, Dict[str, Any]] = {}
    for field, key in (("bitrate_kbps", "bitrate_range"), ("fps", "fps_range"), ("gov_length", "gov_range")):
        rng = options.get(key)
        if rng and rng[0] is not None and rng[1] is not None and abs(rng[1] - rng[0]) < 1e-9:
            out[field] = {"status": "fixed", "value": _int_if_whole(rng[0])}
    if len(options.get("fps_values") or []) == 1:
        out["fps"] = {"status": "fixed", "value": _int_if_whole(options["fps_values"][0])}
    return out


def learn_from_set(before: Dict[str, Any], targets: Dict[str, Any], after: Dict[str, Any],
                   accepted: bool, fault: bool, ts: str) -> Dict[str, Dict[str, Any]]:
    """What one SetVideoEncoderConfiguration told about each field it carried.

    Read-back changed -> honoured; accepted but unchanged -> ignored; a fault on a Set that carried
    only this field -> rejected. A fault on a Set with several fields, or a failure that is not an
    ONVIF fault (timeout, network), teaches nothing."""
    out: Dict[str, Dict[str, Any]] = {}
    for field, want in targets.items():
        b, a = _num(before.get(field)), _num(after.get(field))
        if a is None:
            continue
        entry = {"ts": ts, "asked": _int_if_whole(want), "before": _int_if_whole(b), "camera": _int_if_whole(a)}
        if b is not None and abs(a - b) > 0.5:
            out[field] = {"status": "honoured", **entry}
        elif accepted:
            out[field] = {"status": "ignored", **entry}
        elif fault and len(targets) == 1:
            out[field] = {"status": "rejected", **entry}
    return out


def _age_s(ts: Any, now: Optional[datetime] = None) -> Optional[float]:
    try:
        t = datetime.strptime(str(ts), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return ((now or datetime.now(timezone.utc)) - t).total_seconds()


def learned_blocks(encoder_state: Optional[Dict[str, Any]], options_fp: Optional[str], recheck_s: float,
                   now: Optional[datetime] = None) -> Dict[str, str]:
    """{encoder field: reason} for fields not to set again: the camera ignored or rejected them, its
    options are the same as then, and the re-check time has not passed."""
    if not isinstance(encoder_state, dict):
        return {}
    if options_fp is not None and encoder_state.get("optionsFp") not in (None, options_fp):
        return {}  # the options changed (firmware, reconfiguration): re-check everything
    out: Dict[str, str] = {}
    for field, rec in (encoder_state.get("fields") or {}).items():
        if not isinstance(rec, dict) or rec.get("status") not in NOT_HONOURED:
            continue
        age = _age_s(rec.get("ts"), now)
        if age is not None and age > recheck_s:
            continue
        out[field] = f"camera {rec['status']} {field} (learned {rec.get('ts')}); re-checked when its options change"
    return out


def merge_fields(old: Optional[Dict[str, Any]], options: Dict[str, Any], options_fp: str,
                 learned: Optional[Dict[str, Dict[str, Any]]] = None, recheck_s: float = DEFAULT_RECHECK_DAYS * 86400,
                 now: Optional[datetime] = None) -> Dict[str, Dict[str, Any]]:
    """The encoder's field statuses after a probe or a Set: fixed ones from the options, learned ones
    kept while the options are unchanged and the re-check time has not passed, new lessons on top."""
    fields: Dict[str, Dict[str, Any]] = {}
    if isinstance(old, dict) and old.get("optionsFp") == options_fp:
        for field, rec in (old.get("fields") or {}).items():
            if not isinstance(rec, dict) or rec.get("status") == "fixed":
                continue
            age = _age_s(rec.get("ts"), now)
            if rec.get("status") in NOT_HONOURED and age is not None and age > recheck_s:
                continue
            fields[field] = rec
    fields.update(learned or {})
    fields.update(fixed_fields(options))
    return fields


# --------------------------------------------------------------------------- XML parsing
def parse_services(xml: str) -> Dict[str, str]:
    """GetServices -> {namespace: path of its XAddr}."""
    out: Dict[str, str] = {}
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return out
    for svc in root.iter():
        if _local(svc.tag) != "Service":
            continue
        ns = (_child(svc, "Namespace").text or "").strip() if _child(svc, "Namespace") is not None else ""
        xaddr = (_child(svc, "XAddr").text or "").strip() if _child(svc, "XAddr") is not None else ""
        if ns and xaddr:
            out[ns] = urlparse(xaddr).path or "/"
    return out


def parse_profiles(xml: str) -> List[Dict[str, Any]]:
    """Media GetProfiles (ver10 or ver20) -> [{token, source_token, encoder_token, encoding, width, height}]."""
    out: List[Dict[str, Any]] = []
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return out
    for prof in root.iter():
        if _local(prof.tag) != "Profiles":
            continue
        entry: Dict[str, Any] = {"token": prof.attrib.get("token", "")}
        configs = _first(_child(prof, "Configurations"), prof)  # Media2 nests them in <Configurations>
        if _first(_child(configs, "PTZConfiguration"), _child(configs, "PTZ")) is not None:
            entry["ptz"] = True
        vsc = _first(_child(configs, "VideoSourceConfiguration"), _child(configs, "VideoSource"))
        if vsc is not None:
            st = _child(vsc, "SourceToken")
            entry["source_token"] = (st.text or "").strip() if st is not None else ""
        enc = _first(_child(configs, "VideoEncoderConfiguration"), _child(configs, "VideoEncoder"))
        if enc is not None:
            entry["encoder_token"] = enc.attrib.get("token", "")
            e = _child(enc, "Encoding")
            entry["encoding"] = (e.text or "").strip() if e is not None else ""
            w, h = _path(enc, "Resolution", "Width"), _path(enc, "Resolution", "Height")
            if w is not None and h is not None:
                entry["width"], entry["height"] = int(_num(w.text) or 0), int(_num(h.text) or 0)
        out.append(entry)
    return out


def _range(elem: Optional[ET.Element]) -> Optional[Range]:
    if elem is None:
        return None
    lo, hi = _num(getattr(_child(elem, "Min"), "text", None)), _num(getattr(_child(elem, "Max"), "text", None))
    if lo is None or hi is None:
        return None
    return (lo, hi)


def _find_first(root: ET.Element, name: str) -> Optional[ET.Element]:
    return next((e for e in root.iter() if _local(e.tag) == name), None)


def parse_imaging_settings(xml: str) -> Dict[str, Any]:
    """GetImagingSettings -> {Brightness: 50.0, ..., IrCutFilter: "AUTO", WideDynamicRange: {Mode, Level}}."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return {}
    settings = _find_first(root, "ImagingSettings")
    out: Dict[str, Any] = {}
    if settings is None:
        return out
    for elem in ("Brightness", "ColorSaturation", "Contrast", "Sharpness"):
        c = _child(settings, elem)
        if c is not None and _num(c.text) is not None:
            out[elem] = _num(c.text)
    ir = _child(settings, "IrCutFilter")
    if ir is not None and ir.text:
        out["IrCutFilter"] = ir.text.strip()
    wdr = _child(settings, "WideDynamicRange")
    if wdr is not None:
        m, lv = _child(wdr, "Mode"), _child(wdr, "Level")
        out["WideDynamicRange"] = {"Mode": (m.text or "").strip() if m is not None else None,
                                   "Level": _num(lv.text) if lv is not None else None}
    return out


def parse_imaging_options(xml: str) -> Dict[str, Any]:
    """Imaging GetOptions -> {Brightness: (min, max), ..., IrCutFilterModes: [...], WideDynamicRange: {Mode: [...], Level}}."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return {}
    opts = _find_first(root, "ImagingOptions")
    out: Dict[str, Any] = {}
    if opts is None:
        return out
    for elem in ("Brightness", "ColorSaturation", "Contrast", "Sharpness"):
        rng = _range(_child(opts, elem))
        if rng:
            out[elem] = rng
    modes = [(c.text or "").strip() for c in opts if _local(c.tag) == "IrCutFilterModes" and c.text]
    if modes:
        out["IrCutFilterModes"] = modes
    wdr = _child(opts, "WideDynamicRange")
    if wdr is not None:
        out["WideDynamicRange"] = {
            "Mode": [(c.text or "").strip() for c in wdr if _local(c.tag) == "Mode" and c.text],
            "Level": _range(_child(wdr, "Level")),
        }
    return out


def encoder_values(conf: ET.Element) -> Dict[str, Any]:
    """A VideoEncoder(2)Configuration element -> {encoding, width, height, fps, bitrate_kbps, gov_length}."""
    out: Dict[str, Any] = {"token": conf.attrib.get("token", "")}
    e = _child(conf, "Encoding")
    out["encoding"] = (e.text or "").strip() if e is not None else ""
    w, h = _path(conf, "Resolution", "Width"), _path(conf, "Resolution", "Height")
    if w is not None and h is not None:
        out["width"], out["height"] = int(_num(w.text) or 0), int(_num(h.text) or 0)
    rc = _child(conf, "RateControl")
    if rc is not None:
        out["fps"] = _num(getattr(_child(rc, "FrameRateLimit"), "text", None))
        out["bitrate_kbps"] = _num(getattr(_child(rc, "BitrateLimit"), "text", None))
    gov = conf.attrib.get("GovLength")  # Media2
    if gov is None:
        for codec in ("H264", "H265", "MPEG4"):
            g = _path(conf, codec, "GovLength")
            if g is not None:
                gov = g.text
                break
    out["gov_length"] = _num(gov)
    return out


def parse_encoder_options(xml: str, encoding: str, media2: bool) -> Dict[str, Any]:
    """GetVideoEncoderConfigurationOptions -> {bitrate_range (kbit/s), fps_range | fps_values, gov_range}."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return {}
    enc = (encoding or "H264").upper()
    out: Dict[str, Any] = {}
    if media2:
        for opt in root.iter():
            if _local(opt.tag) != "Options":
                continue
            e = _child(opt, "Encoding")
            if e is None or (e.text or "").strip().upper() not in (enc, enc.replace("H", "H.")):
                continue
            out["bitrate_range"] = _range(_child(opt, "BitrateRange"))
            fr = [x for x in (_num(t) for t in (opt.attrib.get("FrameRatesSupported") or "").split()) if x]
            if fr:
                out["fps_values"] = sorted(fr)
            gl = [x for x in (_num(t) for t in (opt.attrib.get("GovLengthRange") or "").split()) if x is not None]
            if len(gl) >= 2:
                out["gov_range"] = (min(gl), max(gl))
            return out
        return out
    opts = _first(_find_first(root, "Options"), root)
    ext = _path(opts, "Extension", enc)
    base = _child(opts, enc)
    for src in (ext, base):
        if src is None:
            continue
        out.setdefault("bitrate_range", _range(_child(src, "BitrateRange")))
        out.setdefault("fps_range", _range(_child(src, "FrameRateRange")))
        out.setdefault("gov_range", _range(_child(src, "GovLengthRange")))
        for k in ("bitrate_range", "fps_range", "gov_range"):
            if out.get(k) is None:
                out.pop(k, None)
    return out


# --------------------------------------------------------------------------- SOAP client
class SettingsClient:
    """Blocking ONVIF SOAP 1.2 client (WS-Security digest, HTTP digest as a fallback) that only
    sends Get* operations and the Set operations in SET_OPERATIONS."""

    def __init__(self, host: str, port: int, username: str, password: str, timeout: float = 6.0,
                 https: bool = False, session: Any = None):
        self.host, self.port = host, int(port)
        self.username, self.password = username, password
        self.timeout = timeout
        self.scheme = "https" if https else "http"
        self.session = session

    def call(self, path: str, ns: str, op: str, inner: str = "") -> str:
        if not (op.startswith("Get") or op in SET_OPERATIONS):
            raise OnvifSettingsError(f"ONVIF operation {op} is not allowed for settings")
        import requests
        from requests.auth import HTTPDigestAuth

        from Unifi.drivers.onvif_ptz import security_header

        def envelope() -> str:
            return ('<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
                    f'xmlns:tt="{NS_SCHEMA}"><s:Header>{security_header(self.username, self.password)}</s:Header>'
                    f'<s:Body><{op} xmlns="{ns}">{inner}</{op}></s:Body></s:Envelope>')

        http = self.session or requests
        url = f"{self.scheme}://{self.host}:{self.port}{path}"
        headers = {"Content-Type": f'application/soap+xml; charset=utf-8; action="{ns}/{op}"'}
        r = http.post(url, data=envelope().encode(), headers=headers, timeout=self.timeout)
        if r.status_code == 401:
            r = http.post(url, data=envelope().encode(), headers=headers, timeout=self.timeout,
                          auth=HTTPDigestAuth(self.username, self.password))
        if r.status_code != 200 or "Fault>" in r.text:
            reason = re.search(r"<(?:\w+:)?Text[^>]*>([^<]*)<", r.text or "")
            raise OnvifSettingsError(f"{op}: HTTP {r.status_code} {reason.group(1) if reason else ''}".strip())
        return r.text


# --------------------------------------------------------------------------- camera backend
class OnvifSettingsBackend:
    """Reads and writes one camera's imaging/encoder settings. Blocking; runs in the applier thread.

    client: anything with call(path, ns, op, inner) -> xml (SettingsClient, or a fake in tests)."""

    def __init__(self, client: Any, log: logging.Logger, device_paths: Iterable[str] = ("/onvif/device_service", "/onvif/service")):
        self.client = client
        self.log = log
        self.device_paths = [p for p in device_paths if p]
        self.services: Optional[Dict[str, str]] = None
        self.profiles: List[Dict[str, Any]] = []
        self.media2 = False

    # -- discovery
    def discover(self, force: bool = False) -> None:
        if self.services is not None and not force:
            return
        services: Dict[str, str] = {}
        last: Optional[Exception] = None
        for path in self.device_paths:
            try:
                services = parse_services(self.client.call(path, NS_DEVICE, "GetServices",
                                                           "<IncludeCapability>false</IncludeCapability>"))
                services.setdefault(NS_DEVICE, path)
                break
            except Exception as exc:  # pylint: disable=broad-except
                last = exc
        if not services:
            raise OnvifSettingsError(f"no ONVIF device service answered ({last})")
        self.media2 = NS_MEDIA2 in services and NS_MEDIA not in services
        media_ns = NS_MEDIA2 if self.media2 else NS_MEDIA
        media_path = services.get(media_ns) or services[NS_DEVICE]
        inner = "<Type>All</Type>" if self.media2 else ""
        self.profiles = parse_profiles(self.client.call(media_path, media_ns, "GetProfiles", inner))
        self.services = services

    def _path(self, ns: str) -> Optional[str]:
        return (self.services or {}).get(ns)

    def source_token(self) -> Optional[str]:
        return next((p["source_token"] for p in self.profiles if p.get("source_token")), None)

    # -- imaging
    def apply_imaging(self, desired: Dict[str, Any], changed: Set[str]) -> Dict[str, Any]:
        self.discover()
        report: Dict[str, Any] = {"ts": _now(), "changed": sorted(changed),
                                  "requested": {k: desired.get(k) for k in ISP_FIELDS if k in desired}}
        path, token = self._path(NS_IMAGING), self.source_token()
        if not path or not token:
            report["error"] = "camera has no ONVIF Imaging service" if not path else "no video source"
            self.log.info("ONVIF settings: image change not applied: %s", report["error"])
            return report
        report["source"] = token
        tok = f"<VideoSourceToken>{token}</VideoSourceToken>"
        options = parse_imaging_options(self.client.call(path, NS_IMAGING, "GetOptions", tok))
        before = parse_imaging_settings(self.client.call(path, NS_IMAGING, "GetImagingSettings", tok))
        targets, skipped = imaging_targets(desired, changed, options, before)
        if skipped:
            report["skipped"] = skipped
            self.log.info("ONVIF settings: image fields not applied: %s", skipped)
        after = before
        if targets:
            body = "".join(_imaging_xml(k, targets[k]) for k in IMAGING_ORDER if k in targets)
            self.log.info("ONVIF SetImagingSettings %s: %s", token,
                          ", ".join(f"{k} {_short(before.get(k))} -> {_short(targets[k])}" for k in IMAGING_ORDER if k in targets))
            try:
                self.client.call(path, NS_IMAGING, "SetImagingSettings",
                                 f"{tok}<ImagingSettings>{body}</ImagingSettings><ForcePersistence>true</ForcePersistence>")
                report["accepted"] = True
            except Exception as exc:  # pylint: disable=broad-except
                report["accepted"] = False
                report["error"] = str(exc)
                self.log.warning("ONVIF SetImagingSettings %s rejected: %s", token, exc)
            after = parse_imaging_settings(self.client.call(path, NS_IMAGING, "GetImagingSettings", tok))
            self.log.info("ONVIF SetImagingSettings %s after: %s", token,
                          ", ".join(f"{k} {_short(after.get(k))}" for k in IMAGING_ORDER if k in targets))
        report["camera"] = after
        report["applied"] = imaging_report(after, options, changed)
        return report

    # -- encoders
    def _encoder_calls(self) -> Tuple[str, str]:
        ns = NS_MEDIA2 if self.media2 else NS_MEDIA
        return ns, self._path(ns) or (self.services or {}).get(NS_DEVICE, "/onvif/device_service")

    def read_encoder(self, token: str) -> Tuple[ET.Element, Dict[str, Any]]:
        ns, path = self._encoder_calls()
        op = "GetVideoEncoderConfigurations" if self.media2 else "GetVideoEncoderConfiguration"
        xml = self.client.call(path, ns, op, f"<ConfigurationToken>{token}</ConfigurationToken>")
        root = ET.fromstring(xml)
        conf = next((e for e in root.iter() if _local(e.tag) in ("Configuration", "Configurations")
                     and e.attrib.get("token") == token), None)
        if conf is None:
            raise OnvifSettingsError(f"encoder configuration {token} not found")
        return conf, encoder_values(conf)

    def read_options(self, profile: Dict[str, Any], encoding: str) -> Dict[str, Any]:
        ns, path = self._encoder_calls()
        inner = f"<ConfigurationToken>{profile['encoder_token']}</ConfigurationToken>"
        if not self.media2:
            inner += f"<ProfileToken>{profile.get('token')}</ProfileToken>"
        return parse_encoder_options(self.client.call(path, ns, "GetVideoEncoderConfigurationOptions", inner),
                                     encoding or "H264", self.media2)

    def read_caps(self, profile: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Get only: (the encoder's current values, its options)."""
        _, current = self.read_encoder(profile["encoder_token"])
        return current, self.read_options(profile, current.get("encoding") or "H264")

    def apply_encoder(self, vid: str, profile: Dict[str, Any], desired: Dict[str, Any], changed: Set[str],
                      encoder_state: Optional[Dict[str, Any]] = None,
                      recheck_s: float = DEFAULT_RECHECK_DAYS * 86400) -> Dict[str, Any]:
        """encoder_state: onvifState.encoders.<key> from earlier rounds (learned fields). The report
        carries "caps" (the new onvifState.encoders entry) next to what onvifState.video.<vid> keeps."""
        token = profile["encoder_token"]
        report: Dict[str, Any] = {"ts": _now(), "profile": profile.get("token"), "encoder": token, "changed": sorted(changed),
                                  "requested": {k: desired.get(k) for k in VIDEO_FIELDS if desired.get(k) is not None}}
        ns, path = self._encoder_calls()
        conf, before = self.read_encoder(token)
        options = self.read_options(profile, before.get("encoding") or "H264")
        fp = options_fingerprint(options)
        blocked = learned_blocks(encoder_state, fp, recheck_s)
        targets, skipped = encoder_targets(desired, changed, options, before, blocked)
        if skipped:
            report["skipped"] = skipped
            self.log.info("ONVIF settings: %s fields not applied: %s", vid, skipped)
        after = before
        learned: Dict[str, Dict[str, Any]] = {}
        if targets:
            set_xml = encoder_set_xml(conf, targets, self.media2)
            self.log.info("ONVIF SetVideoEncoderConfiguration %s (%s, %s): %s", token, vid, profile.get("token"),
                          ", ".join(f"{k} {_short(before.get(k))} -> {targets[k]}" for k in ("bitrate_kbps", "fps", "gov_length") if k in targets))
            fault = False
            try:
                self.client.call(path, ns, "SetVideoEncoderConfiguration", set_xml)
                report["accepted"] = True
            except Exception as exc:  # pylint: disable=broad-except
                report["accepted"] = False
                report["error"] = str(exc)
                fault = isinstance(exc, OnvifSettingsError)
                self.log.warning("ONVIF SetVideoEncoderConfiguration %s rejected: %s", token, exc)
            _, after = self.read_encoder(token)
            self.log.info("ONVIF SetVideoEncoderConfiguration %s after: bitrate_kbps %s, fps %s, gov_length %s, %sx%s",
                          token, _short(after.get("bitrate_kbps")), _short(after.get("fps")), _short(after.get("gov_length")),
                          after.get("width"), after.get("height"))
            if (after.get("width"), after.get("height")) != (before.get("width"), before.get("height")):
                self.log.warning("ONVIF encoder %s resolution changed %sx%s -> %sx%s (not requested)", token,
                                 before.get("width"), before.get("height"), after.get("width"), after.get("height"))
            learned = learn_from_set(before, targets, after, bool(report.get("accepted")), fault, report["ts"])
            for field, rec in learned.items():
                if rec["status"] in NOT_HONOURED:
                    self.log.warning("ONVIF encoder %s %s %s (asked %s, camera keeps %s): not set again until its options "
                                     "change or the re-check time passes", token, rec["status"], field, rec["asked"], rec["camera"])
            if learned:
                report["learned"] = {f: r["status"] for f, r in learned.items()}
        report["applied"] = encoder_report(after)
        report["caps"] = {
            "token": token, "profile": profile.get("token"), "ts": report["ts"],
            "options": caps_options(options), "optionsFp": fp, "current": caps_current(after),
            "fields": merge_fields(encoder_state, options, fp, learned, recheck_s),
        }
        return report


def _short(v: Any) -> str:
    if isinstance(v, float):
        return _fmt(v)
    if isinstance(v, dict):
        return json.dumps(v, sort_keys=True, default=str)
    return str(v)


def _imaging_xml(elem: str, value: Any) -> str:
    if elem == "WideDynamicRange":
        level = f"<tt:Level>{_fmt(value['Level'])}</tt:Level>" if value.get("Level") is not None else ""
        return f"<tt:WideDynamicRange><tt:Mode>{value['Mode']}</tt:Mode>{level}</tt:WideDynamicRange>"
    if elem == "IrCutFilter":
        return f"<tt:IrCutFilter>{value}</tt:IrCutFilter>"
    return f"<tt:{elem}>{_fmt(float(value))}</tt:{elem}>"


def imaging_report(camera: Dict[str, Any], options: Dict[str, Any], fields: Iterable[str]) -> Dict[str, Any]:
    """The camera's imaging values in Protect's terms, for the fields Protect changed."""
    out: Dict[str, Any] = {}
    for field in fields:
        if field in SCALAR_FIELDS:
            elem = SCALAR_FIELDS[field]
            v = scale_from_onvif(camera.get(elem), options.get(elem))
            if v is not None:
                out[field] = v
        elif field in IR_FIELDS and camera.get("IrCutFilter"):
            out["irCutFilter"] = camera["IrCutFilter"]
        elif field in WDR_FIELDS and camera.get("WideDynamicRange"):
            out["wideDynamicRange"] = camera["WideDynamicRange"]
    return out


def encoder_set_xml(conf: ET.Element, targets: Dict[str, Any], media2: bool) -> str:
    """SetVideoEncoderConfiguration body: the camera's own configuration with only the targets
    changed (Resolution, Encoding, Quality, Multicast, SessionTimeout... are sent back as read)."""
    conf = _copy(conf)
    rc = _child(conf, "RateControl")
    if "fps" in targets and rc is not None and _child(rc, "FrameRateLimit") is not None:
        _child(rc, "FrameRateLimit").text = _fmt(float(targets["fps"]))  # type: ignore[union-attr]
    if "bitrate_kbps" in targets and rc is not None and _child(rc, "BitrateLimit") is not None:
        _child(rc, "BitrateLimit").text = str(int(targets["bitrate_kbps"]))  # type: ignore[union-attr]
    if "gov_length" in targets:
        if media2 and "GovLength" in conf.attrib:
            conf.attrib["GovLength"] = str(int(targets["gov_length"]))
        else:
            for codec in ("H264", "H265"):
                g = _path(conf, codec, "GovLength")
                if g is not None:
                    g.text = str(int(targets["gov_length"]))
                    break
    attrs = "".join(f" {k}={quoteattr(v)}" for k, v in conf.attrib.items() if "}" not in k)
    children = "".join(_strip_tt(ET.tostring(c, encoding="unicode")) for c in conf)
    persist = "" if media2 else "<ForcePersistence>true</ForcePersistence>"
    return f"<Configuration{attrs}>{children}</Configuration>{persist}"


def _copy(elem: ET.Element) -> ET.Element:
    return ET.fromstring(ET.tostring(elem))


def _strip_tt(xml: str) -> str:
    # The envelope declares xmlns:tt; ElementTree repeats it on every serialised child.
    return xml.replace(f' xmlns:tt="{NS_SCHEMA}"', "")


# --------------------------------------------------------------------------- background applier
class OnvifSettingsApplier:
    """Per camera: merges requests and applies them in one background thread, rate-limited."""

    def __init__(self, backend_factory: Callable[[], OnvifSettingsBackend], settings: Any, log: logging.Logger,
                 min_interval: float = DEFAULT_MIN_INTERVAL_S, idle_exit_s: float = 60.0,
                 recheck_s: float = DEFAULT_RECHECK_DAYS * 86400, caps_refresh_s: float = CAPS_REFRESH_S):
        self._factory = backend_factory
        self._backend: Optional[OnvifSettingsBackend] = None
        self.settings = settings
        self.log = log
        self.min_interval = float(min_interval)
        self.idle_exit_s = idle_exit_s
        self.recheck_s = float(recheck_s)
        self.caps_refresh_s = float(caps_refresh_s)
        self._cv = threading.Condition()
        self._isp: Optional[Tuple[Dict[str, Any], Set[str]]] = None
        self._video: Dict[str, Tuple[Dict[str, Any], Set[str]]] = {}
        self._probe = False
        self._last_probe: Optional[float] = None
        self._streams: Dict[str, Any] = {}
        self._channels: Optional[Dict[str, Any]] = None
        self._thread: Optional[threading.Thread] = None
        self._busy = False
        self._last_round = 0.0
        self.rounds = 0

    # -- called from the Protect connection loop: must never block on the camera
    def submit_isp(self, desired: Dict[str, Any], changed: Set[str]) -> None:
        if not changed:
            return
        with self._cv:
            if self._isp:
                prev_desired, prev_changed = self._isp
                changed = set(prev_changed) | set(changed)
                desired = {**prev_desired, **desired}
            self._isp = (dict(desired), set(changed))
            self._kick()

    def submit_video(self, desired: Dict[str, Dict[str, Any]], changed: Dict[str, Set[str]],
                     streams: Optional[Dict[str, Any]] = None, channels: Optional[Dict[str, Any]] = None) -> None:
        if not changed:
            return
        with self._cv:
            for vid, fields in changed.items():
                old = self._video.get(vid)
                want = dict(desired.get(vid) or {})
                if old:
                    want = {**old[0], **want}
                    fields = set(old[1]) | set(fields)
                self._video[vid] = (want, set(fields))
            self._streams = dict(streams or {})
            self._channels = channels
            self._kick()

    def submit_probe(self, streams: Optional[Dict[str, Any]] = None, channels: Optional[Dict[str, Any]] = None,
                     force: bool = False) -> bool:
        """Read every channel's encoder options and values (Get only), at most every caps_refresh_s
        (CAPS_REFRESH_S): Protect sends ChangeVideoSettings several times per connect."""
        with self._cv:
            if self._probe:
                return False
            if not force and self._last_probe is not None and time.monotonic() - self._last_probe < self.caps_refresh_s:
                return False
            self._last_probe = time.monotonic()
            self._probe = True
            if streams is not None:
                self._streams = dict(streams)
            if channels is not None:
                self._channels = channels
            self._kick()
            return True

    def _kick(self) -> None:
        self._cv.notify_all()
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="onvif-settings", daemon=True)
            self._thread.start()

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """Tests/tools: wait until nothing is pending or running."""
        end = time.monotonic() + timeout
        with self._cv:
            while self._isp or self._video or self._probe or self._busy:
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._cv.wait(left)
        return True

    # -- worker thread
    def _run(self) -> None:
        while True:
            with self._cv:
                waited = 0.0
                while not (self._isp or self._video or self._probe):
                    if waited >= self.idle_exit_s:
                        self._thread = None
                        return
                    self._cv.wait(1.0)
                    waited += 1.0
                gap = self.min_interval - (time.monotonic() - self._last_round)
            if gap > 0 and self.rounds:
                time.sleep(gap)  # rate limit; requests arriving meanwhile are merged into this round
            with self._cv:
                isp, self._isp = self._isp, None
                video, self._video = self._video, {}
                probe, self._probe = self._probe, False
                streams, channels = self._streams, self._channels
                self._busy = True
            try:
                self._round(isp, video, streams, channels, probe)
            except Exception as exc:  # pylint: disable=broad-except
                self.log.warning("ONVIF settings: apply failed: %s", exc)
                self._backend = None  # rediscover next time (camera rebooted, new address, ...)
            finally:
                with self._cv:
                    self._busy = False
                    self._last_round = time.monotonic()
                    self.rounds += 1
                    self._cv.notify_all()

    def _round(self, isp, video, streams, channels, probe: bool = False) -> None:
        if self._backend is None:
            self._backend = self._factory()
        backend = self._backend
        try:
            backend.discover(force=probe)
        except Exception as exc:  # pylint: disable=broad-except
            if isp:
                self._record("isp", {"ts": _now(), "changed": sorted(isp[1]), "error": str(exc)})
            for vid, (_, changed) in (video or {}).items():
                self._record(f"video.{vid}", {"ts": _now(), "changed": sorted(changed), "error": str(exc)})
            raise
        if probe:
            self._probe_caps(backend, streams, channels)
        if isp:
            desired, changed = isp
            try:
                self._record("isp", backend.apply_imaging(desired, changed))
            except Exception as exc:  # pylint: disable=broad-except
                self.log.warning("ONVIF settings: image settings failed: %s", exc)
                self._record("isp", {"ts": _now(), "changed": sorted(changed), "error": str(exc)})
        if video:
            mapping = map_channels(backend.profiles, streams, channels)
            for vid in sorted(video):
                desired, changed = video[vid]
                profile = mapping.get(vid)
                if not profile:
                    self.log.info("ONVIF settings: %s has no ONVIF profile of its own (sizes or onvif.channels); not applied", vid)
                    self._record(f"video.{vid}", {"ts": _now(), "changed": sorted(changed),
                                                  "error": "no ONVIF profile for this channel"})
                    continue
                key = encoder_key(profile["encoder_token"])
                try:
                    report = backend.apply_encoder(vid, profile, desired, changed, self._encoder_state(key), self.recheck_s)
                    caps = report.pop("caps", None)
                    self._record(f"video.{vid}", report)
                    if caps:
                        self._record(f"encoders.{key}", caps)
                except Exception as exc:  # pylint: disable=broad-except
                    self.log.warning("ONVIF settings: %s encoder settings failed: %s", vid, exc)
                    self._record(f"video.{vid}", {"ts": _now(), "profile": profile.get("token"),
                                                  "changed": sorted(changed), "error": str(exc)})

    def _encoder_state(self, key: str) -> Optional[Dict[str, Any]]:
        state = _get(self.settings, "onvifState")
        encoders = state.get("encoders") if isinstance(state, dict) else None
        entry = encoders.get(key) if isinstance(encoders, dict) else None
        return entry if isinstance(entry, dict) else None

    def _probe_caps(self, backend: OnvifSettingsBackend, streams: Dict[str, Any], channels: Optional[Dict[str, Any]]) -> None:
        """Get only: each reported channel's encoder options and current values -> onvifState."""
        mapping = map_report_channels(backend.profiles, streams, channels)
        chan_state: Dict[str, Any] = {}
        done: Set[str] = set()
        for vid in sorted(mapping):
            profile, driven_by = mapping[vid]["profile"], mapping[vid]["drivenBy"]
            key = encoder_key(profile["encoder_token"])
            chan_state[vid] = {"encoder": key, "profile": profile.get("token"), "drivenBy": driven_by}
            if key in done:
                continue
            done.add(key)
            try:
                current, options = backend.read_caps(profile)
            except Exception as exc:  # pylint: disable=broad-except
                self.log.warning("ONVIF settings: could not read encoder %s options: %s", profile["encoder_token"], exc)
                chan_state[vid]["error"] = str(exc)
                continue
            old = self._encoder_state(key)
            fp = options_fingerprint(options)
            if old and old.get("optionsFp") not in (None, fp):
                self.log.info("ONVIF encoder %s options changed (%s -> %s): learned fields are checked again",
                              profile["encoder_token"], old.get("options"), caps_options(options))
            self._record(f"encoders.{key}", {
                "token": profile["encoder_token"], "profile": profile.get("token"), "ts": _now(),
                "options": caps_options(options), "optionsFp": fp, "current": caps_current(current),
                "fields": merge_fields(old, options, fp, None, self.recheck_s),
            })
        self._record("channels", chan_state)
        self.log.info("ONVIF settings: encoder capabilities read for %s", ", ".join(
            f"{vid}={c['encoder']}" + (f" (driven by {c['drivenBy']})" if c["drivenBy"] != vid else "")
            for vid, c in sorted(chan_state.items())) or "no channel")

    def _record(self, key: str, report: Dict[str, Any]) -> None:
        try:
            self.settings.update({f"onvifState.{key}": report})
        except Exception:  # pylint: disable=broad-except
            self.log.exception("ONVIF settings: could not store onvifState.%s", key)


# --------------------------------------------------------------------------- wiring
_APPLIERS: Dict[int, Tuple[str, OnvifSettingsApplier, Any]] = {}
_APPLIERS_LOCK = threading.Lock()


def _get(settings: Any, key: str) -> Any:
    try:
        return settings.get(key)
    except Exception:  # pylint: disable=broad-except
        return None


def onvif_config(settings: Any) -> Optional[Dict[str, Any]]:
    """The camera's ONVIF settings backend, or None when applying is off.

    settings["onvif"]: {applySettings: true, host, port, path, username, password, channels,
    minIntervalS}; host/port/path/username/password fall back to settings["ptz"] (the Tapo's
    ONVIF PTZ credentials)."""
    onvif = _get(settings, "onvif")
    if not isinstance(onvif, dict) or not _truthy(onvif.get("applySettings")):
        return None
    ptz = _get(settings, "ptz")
    ptz = ptz if isinstance(ptz, dict) else {}
    cfg = {k: onvif.get(k) if onvif.get(k) not in (None, "") else ptz.get(k)
           for k in ("host", "port", "path", "username", "password")}
    if not cfg.get("host"):
        return None
    cfg["port"] = int(cfg.get("port") or 80)
    cfg["https"] = _truthy(onvif.get("https"))
    cfg["channels"] = onvif.get("channels") if isinstance(onvif.get("channels"), dict) else None
    try:
        cfg["minIntervalS"] = max(0.5, float(onvif.get("minIntervalS", DEFAULT_MIN_INTERVAL_S)))
    except (TypeError, ValueError):
        cfg["minIntervalS"] = DEFAULT_MIN_INTERVAL_S
    try:
        cfg["recheckDays"] = max(0.0, float(onvif.get("recheckDays", DEFAULT_RECHECK_DAYS)))
    except (TypeError, ValueError):
        cfg["recheckDays"] = DEFAULT_RECHECK_DAYS
    return cfg


def get_applier(settings: Any, log: logging.Logger, backend_factory: Optional[Callable[[], OnvifSettingsBackend]] = None
                ) -> Optional[OnvifSettingsApplier]:
    cfg = onvif_config(settings)
    if cfg is None:
        return None
    key = json.dumps({k: v for k, v in cfg.items() if k != "channels"}, sort_keys=True, default=str)
    with _APPLIERS_LOCK:
        entry = _APPLIERS.get(id(settings))
        if entry and entry[0] == key and entry[2] is settings:
            return entry[1]
        if backend_factory is None:
            def backend_factory() -> OnvifSettingsBackend:
                client = SettingsClient(cfg["host"], cfg["port"], str(cfg.get("username") or ""),
                                        str(cfg.get("password") or ""), https=cfg["https"])
                paths = [cfg["path"]] if cfg.get("path") else ["/onvif/device_service", "/onvif/service"]
                return OnvifSettingsBackend(client, log, paths)
        applier = OnvifSettingsApplier(backend_factory, settings, log, min_interval=cfg["minIntervalS"],
                                       recheck_s=cfg["recheckDays"] * 86400)
        _APPLIERS[id(settings)] = (key, applier, settings)
        return applier


def schedule_isp(settings: Any, log: logging.Logger, payload: Dict[str, Any],
                 previous: Optional[Dict[str, Any]]) -> bool:
    """ChangeIspSettings -> background imaging apply. Returns True when something was queued."""
    applier = get_applier(settings, log)
    if applier is None or not isinstance(payload, dict):
        return False
    changed = isp_changes(previous, payload)
    if not changed:
        return False
    desired = {**(previous if isinstance(previous, dict) else {}), **payload}
    applier.submit_isp(desired, changed)
    return True


def schedule_video(settings: Any, log: logging.Logger, incoming_video: Dict[str, Any],
                   previous_video: Optional[Dict[str, Any]]) -> bool:
    """ChangeVideoSettings -> background encoder apply. Returns True when something was queued."""
    applier = get_applier(settings, log)
    if applier is None or not isinstance(incoming_video, dict):
        return False
    streams = _get(settings, "streams")
    streams = streams if isinstance(streams, dict) else {}
    onvif = _get(settings, "onvif") or {}
    channels = onvif.get("channels") if isinstance(onvif, dict) else None
    # Re-read the encoders' options and values (Get only; rate-limited) so the reply's ranges stay true.
    applier.submit_probe(streams, channels)
    changed = video_changes(previous_video, incoming_video)
    if not changed:
        return False
    prev = previous_video if isinstance(previous_video, dict) else {}
    desired = {}
    for vid in changed:
        before = prev.get(vid) if isinstance(prev.get(vid), dict) else {}
        desired[vid] = {**{k: v for k, v in before.items() if k in VIDEO_FIELDS and v is not None},
                        **{k: v for k, v in incoming_video[vid].items() if k in VIDEO_FIELDS and v is not None}}
    applier.submit_video(desired, changed, streams, channels)
    return True


def overlay_video_reply(settings: Any, video: Dict[str, Any]) -> None:
    """Report the camera's real bitrate/fps in the ChangeVideoSettings reply (Protect stores the
    reply as the channel's bitrate). Only where Protect still asks for what was applied; while a
    newer request is pending, Protect's own value is reported."""
    state = _get(settings, "onvifState")
    channels = (state or {}).get("video") if isinstance(state, dict) else None
    if not isinstance(channels, dict) or not isinstance(video, dict):
        return
    for vid, rec in channels.items():
        entry = video.get(vid)
        if not isinstance(entry, dict) or not isinstance(rec, dict):
            continue
        applied, requested = rec.get("applied") or {}, rec.get("requested") or {}
        for field in ("bitRateVbrMax", "fps"):
            if field in applied and field in requested and entry.get(field) == requested[field]:
                entry[field] = applied[field]
