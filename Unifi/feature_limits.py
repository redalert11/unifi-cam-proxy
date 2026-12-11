"""What a Bridge camera can't do, said out loud to Protect.

Protect offers a control when the camera's `features` turn its flag on. The Bridge only stores and confirms
several of those settings, so the camera says "no" to them whatever its settings file holds. Leaving a key out
is not enough: for some flags Protect then assumes "yes". Keys and "no" values: docs/settings-honesty.md,
"Answers from Protect 7.3.74".
"""
from typing import Any, Callable, Dict, Tuple

_LEAVE_OUT = object()  # this key's "no" is not sending it


def _never(settings: Any) -> bool:
    return False


# (feature key, what to send for "no", can this camera do it?). A camera that can keeps its features as they are,
# so a backend that appears later only needs its own check here (and declares its "yes" before this step).
FEATURE_LIMITS: Tuple[Tuple[str, Any, Callable[[Any], bool]], ...] = (
    ("privacyMask", False, _never),  # a mask only reaches Frigate: live view and recordings show the area
    ("privacyMasks", _LEAVE_OUT, _never),
    ("hdr", False, _never),
    ("videoMode", ["default"], _never),
    ("videoCodecs", ["h264"], _never),  # the video path is H.264
    ("clarityZones", None, _never),
    ("excludeZone", None, _never),
    ("maxScaleDownLevel", None, _never),
    ("downScaleLevels", [], _never),
    ("verticalFlip", False, _never),  # nothing turns the picture
    ("horizontalFlip", False, _never),
    ("touchFocus", False, _never),
    ("ledStatus", False, _never),
    ("adjustableSpeakerVolume", False, _never),  # the talk-back volume is fixed
    ("ldc", False, _never),
    ("magicZoom", False, _never),
)

# The same for entries of `smartDetect`.
SMART_DETECT_LIMITS: Tuple[Tuple[str, Callable[[Any], bool]], ...] = (
    ("tamper", _never),  # nothing detects it
)


def apply_feature_limits(features: Dict[str, Any], settings: Any) -> Dict[str, Any]:
    """The features with an explicit "no" for what this camera can't do. Returns a new dict."""
    out = dict(features or {})
    for key, no, can in FEATURE_LIMITS:
        if can(settings):
            continue
        if no is _LEAVE_OUT:
            out.pop(key, None)
        else:
            out[key] = list(no) if isinstance(no, list) else no
    types = out.get("smartDetect")
    if isinstance(types, list):
        refused = {name for name, can in SMART_DETECT_LIMITS if not can(settings)}
        out["smartDetect"] = [t for t in types if t not in refused]
    return out
