"""Per-channel ranges for Protect's channel controls (bitrate slider, frame rates), camera-neutral.

Protect 7.3.74 takes a channel's limits only from the camera's ChangeVideoSettings reply,
per `video.videoN` (see docs/onvif-settings.md "Ranges"):

  reply field            Protect channel field   how Protect uses it
  validFpsValues         fpsValues               the frame rates offered (last = "optimized" default)
  fps                    fps                     always taken from the reply
  validBitrateRangeMin   minBitrate              bitrate and minMotionAdaptiveBitRate are clamped into
  validBitrateRangeMax   maxBitrate              [min, max]; the API refuses values outside
  bitRateVbrMax          bitrate                 only when Protect has no bitrate of its own (null)

Nothing else limits a channel: the keyframe interval (idrInterval) is never read back from the
camera, and autoFps/autoBitrate are Protect's own switches (echoed as received).

Where the values come from, per channel (nothing is assumed from a camera's name or model):
- ONVIF (settings onvif.applySettings on, onvifState filled by Unifi/drivers/onvif_settings.py):
  the encoder's options (BitrateRange, FrameRateRange / FrameRatesSupported) and current values.
  A field that is fixed (min == max), that the camera ignored or rejected, or that belongs to an
  encoder another channel drives, is reported as one fixed value: the camera's current one.
- Otherwise: what the stream really delivers (the onboarding flight check, settings streams.streamN):
  the measured frame rate as the only value, and the measured bitrate as a fixed range when one was
  measured. Without a measured bitrate the generic G4 range stays (Protect needs one: adoption sets
  minBitrate = min(maxBitrate, ...), so a missing maximum would give 0).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

# Frame rates offered inside a camera's FrameRateRange (Protect shows a list, ONVIF ver10 a range).
FPS_STEPS = (1, 2, 3, 4, 5, 6, 8, 10, 12, 15, 16, 20, 24, 25, 30, 50, 60)
GENERIC_BITRATE_MIN = 32_000       # what the Bridge reported before; a real G4 reports the same
GENERIC_BITRATE_MAX = 16_000_000
NOT_SETTABLE = ("fixed", "ignored", "rejected")
CHANNELS = ("video1", "video2", "video3")


def _num(v: Any) -> Optional[float]:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if n == n else None  # NaN


def _whole(v: float) -> Any:
    return int(v) if float(v).is_integer() else round(v, 3)


def _get(settings: Any, key: str) -> Any:
    try:
        return settings.get(key)
    except Exception:  # pylint: disable=broad-except
        return None


def measured_fps(stream: Optional[Dict[str, Any]]) -> Optional[int]:
    """The frame rate a stream really delivers. ffprobe's average rate first: its r_frame_rate
    ("fps") is a time-base guess (the Front Door's 20 fps main stream says 100)."""
    stream = stream or {}
    for key in ("avgFps", "fps"):
        v = _num(stream.get(key))
        if v and v > 0:
            return max(1, int(round(v)))
    return None


def fps_values_in_range(lo: float, hi: float, current: Optional[float] = None) -> List[Any]:
    """The frame rates Protect may offer for a camera range lo..hi (both ends included)."""
    if lo is None or hi is None or hi < lo or hi <= 0:
        return []
    vals = {float(s) for s in FPS_STEPS if lo <= s <= hi}
    vals.add(float(hi))
    if lo >= 1:
        vals.add(float(lo))
    if current is not None and lo <= current <= hi:
        vals.add(float(current))
    return [_whole(v) for v in sorted(vals)]


def _snap(want: float, values: List[Any]) -> Any:
    return min(values, key=lambda f: (abs(f - want), -f))


def measured_caps(stream: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Reply fields for a channel nobody can change: the measured stream as fixed values."""
    out: Dict[str, Any] = {}
    fps = measured_fps(stream)
    if fps:
        out.update({"fps": fps, "maxFps": fps, "validFpsValues": [fps]})
    br = _num((stream or {}).get("bitrate"))
    if br and br > 0:
        out.update({"bitRateVbrMax": int(br), "validBitrateRangeMin": int(br), "validBitrateRangeMax": int(br)})
    return out


def onvif_caps(vid: str, channel: Dict[str, Any], encoder: Dict[str, Any],
               requested: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Reply fields from onvifState.encoders.<key> for channel vid (onvifState.channels.<vid>)."""
    cur = encoder.get("current") or {}
    opts = encoder.get("options") or {}
    fields = encoder.get("fields") or {}
    driven = channel.get("drivenBy", vid) == vid
    out: Dict[str, Any] = {}

    def status(field: str) -> Optional[str]:
        rec = fields.get(field)
        return rec.get("status") if isinstance(rec, dict) else None

    # Frame rate
    cur_fps = _num(cur.get("fps"))
    values: List[Any] = []
    if driven and status("fps") not in NOT_SETTABLE:
        if opts.get("fps_values"):
            values = [_whole(v) for v in sorted({float(v) for v in opts["fps_values"] if _num(v)})]
        elif opts.get("fps"):
            values = fps_values_in_range(_num(opts["fps"][0]), _num(opts["fps"][1]), cur_fps)
    if values:
        want = _num((requested or {}).get("fps"))
        fps = _snap(want, values) if want and want > 0 else (_snap(cur_fps, values) if cur_fps else values[-1])
        out.update({"fps": fps, "maxFps": values[-1], "validFpsValues": values})
    elif cur_fps and cur_fps > 0:
        fps = _whole(cur_fps)
        out.update({"fps": fps, "maxFps": fps, "validFpsValues": [fps]})

    # Bitrate (Protect: bit/s; ONVIF: kbit/s; 0 = unlimited / unknown)
    cur_kbps = _num(cur.get("bitrate_kbps")) or 0
    rng = opts.get("bitrate_kbps")
    if cur_kbps > 0 and (not driven or status("bitrate_kbps") in NOT_SETTABLE):
        bps = int(cur_kbps * 1000)
        out.update({"bitRateVbrMax": bps, "validBitrateRangeMin": bps, "validBitrateRangeMax": bps})
    elif rng and _num(rng[0]) is not None and _num(rng[1]) is not None and _num(rng[1]) >= _num(rng[0]) and _num(rng[1]) > 0:
        out.update({"validBitrateRangeMin": int(max(_num(rng[0]), 1) * 1000), "validBitrateRangeMax": int(_num(rng[1]) * 1000)})
    # else: the camera publishes no BitrateRange and has not shown that it ignores the bitrate: the
    # generic range stays and a change in Protect is tried once (then learned).
    return out


def channel_caps(settings: Any, vid: str, stream: Optional[Dict[str, Any]],
                 requested: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The range fields for one channel's ChangeVideoSettings reply (see the module doc)."""
    from Unifi.drivers.onvif_settings import onvif_config

    if onvif_config(settings) is not None:
        state = _get(settings, "onvifState")
        state = state if isinstance(state, dict) else {}
        channel = (state.get("channels") or {}).get(vid)
        if isinstance(channel, dict) and channel.get("encoder"):
            encoder = (state.get("encoders") or {}).get(channel["encoder"])
            if isinstance(encoder, dict) and encoder.get("current"):
                caps = onvif_caps(vid, channel, encoder, requested)
                if caps:
                    return caps
    return measured_caps(stream)


def report_channel_caps(settings: Any, video: Dict[str, Any], requested: Optional[Dict[str, Any]] = None) -> None:
    """Overlay the real ranges on the ChangeVideoSettings reply's channels (in place). Runs after the
    reply was merged with Protect's own entries, which echo Protect's fps and bitrate."""
    if not isinstance(video, dict):
        return
    streams = _get(settings, "streams")
    streams = streams if isinstance(streams, dict) else {}
    requested = requested if isinstance(requested, dict) else {}
    for i, vid in enumerate(CHANNELS):
        entry = video.get(vid)
        if not isinstance(entry, dict):
            continue
        req = requested.get(vid) if isinstance(requested.get(vid), dict) else None
        caps = channel_caps(settings, vid, streams.get(f"stream{i}"), req)
        entry.update(caps)
        lo, hi = _num(entry.get("validBitrateRangeMin")), _num(entry.get("validBitrateRangeMax"))
        br = _num(entry.get("bitRateVbrMax"))
        if br is not None and lo is not None and hi is not None and hi >= lo:
            entry["bitRateVbrMax"] = int(min(max(br, lo), hi))
