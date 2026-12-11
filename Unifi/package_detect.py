"""Package detection on the camera's main lens (opt-in per camera: settings `package.enabled`).

Protect 7.3.74 takes a camera's package support from the camera's own `features.smartDetect`,
with no check of the model:

  "package"         -> featureFlags.smartDetectTypes includes package; the Alarm Manager "Package"
                       trigger lists cameras by this
  "packageMaincam"  -> featureFlags.hasPackageZoneSupportForPrimaryLens; Protect then offers
                       "package" in the main lens's smart-detect zones (and keeps it there)

`features.packageCamera` (hasPackageCamera, the Doorbell Pro's second lens) is NOT claimed.

A package is reported with ONE EventSmartDetect whose edgeType is "packageDetected" (Protect 6.1.65,
and the 7.x Device Server keeps it): Protect creates one
smartDetectZone event with smartDetectTypes ["package"] and fetches its thumbnails. Protect skips it
when the camera's recording mode is "never". The payload is built by
Unifi.sim.smart_detect.SmartDetectSimulator.package_detected. See docs/package.md.
"""
from __future__ import annotations

from typing import Any, Dict, List

PACKAGE_TYPE = "package"
# features.smartDetect entries for package support on the main lens (see the module docstring).
PACKAGE_FEATURES = (PACKAGE_TYPE, "packageMaincam")


def package_enabled(settings: Dict[str, Any]) -> bool:
    cfg = (settings or {}).get("package")
    return isinstance(cfg, dict) and bool(cfg.get("enabled"))


def package_features(features: Dict[str, Any]) -> Dict[str, Any]:
    """Camera features with package support on the main lens declared."""
    out = dict(features or {})
    types = list(out.get("smartDetect") or [])
    for t in PACKAGE_FEATURES:
        if t not in types:
            types.append(t)
    out["smartDetect"] = types
    return out


def package_zones(settings: Dict[str, Any]) -> List[int]:
    """Ids of the smart-detect zones whose object types include package, from the last
    ChangeSmartDetectSettings Protect sent (stored as lastReceived.ChangeSmartDetectSettings)."""
    lr = (settings or {}).get("lastReceived") or {}
    smart = lr.get("ChangeSmartDetectSettings") if isinstance(lr, dict) else None
    zones = (smart or {}).get("zones") if isinstance(smart, dict) else None
    out: List[int] = []
    for zid, z in (zones or {}).items() if isinstance(zones, dict) else []:
        if isinstance(z, dict) and PACKAGE_TYPE in (z.get("objectTypes") or []):
            try:
                out.append(int(zid))
            except (TypeError, ValueError):
                continue
    return sorted(set(out))
