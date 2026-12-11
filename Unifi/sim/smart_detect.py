"""Simulated smart detections: builds the EventSmartDetect messages a real camera sends.

Format from real G4 Dome payloads (firmware 5.5.51) logged by the Protect 7.x Device Server
(see docs/simulation.md):

  enter    objectTypes [type], zonesStatus {"<zone>": {level, status: "enter"}}, one descriptor
           per tracked object (coord [x, y, w, h] on a 0-1000 scale, trackerID, zones, ...)
  moving   about every 400 ms, updated descriptors
  leave    objectTypes [], descriptors [], smartDetectSnapshots (best frame), full-FoV snapshot
           name and size, trackerIDAttrMap {trackerID: {objectType, zone}}
  eventId  +1 on every message

One simulated object per detection; its box moves left to right across the frame.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, List, Optional

FUNCTION_NAME = "EventSmartDetect"
UPDATE_INTERVAL_S = 0.4
OBJECT_TYPES = ("person", "vehicle", "animal")
# Typical box sizes (w, h) on the 0-1000 scale, roughly what real G4 Domes report.
BOX_SIZES = {"person": (90, 300), "vehicle": (260, 170), "animal": (130, 110)}
DISPLAY_TIMEOUT_MS = 400


class SmartDetectStateError(RuntimeError):
    """A simulated detection is already running."""


def _descriptor(object_type: str, tracker_id: int, coord: List[int], confidence: int, zone: int,
                first_shown_ms: int) -> Dict[str, Any]:
    return {
        "attributes": None,
        "boxColor": "red",
        "confidenceLevel": confidence,
        "coord": coord,
        "coord3d": [-1, -1],
        "firstShownTimeMs": first_shown_ms,
        "idleSinceTimeMs": 0,
        "intelligenceZones": [],
        "lines": [],
        "loiterZones": [],
        "name": "",
        "objectType": object_type,
        "secondLensZones": [],
        "stationary": False,
        "tag": "",
        "trackerID": tracker_id,
        "zones": [zone],
    }


class SmartDetectSimulator:
    """Builds the messages of one simulated detection at a time."""

    def __init__(
        self,
        wall_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        monotonic_ms: Callable[[], int] = lambda: int(time.monotonic() * 1000),
    ) -> None:
        self._wall_ms = wall_ms
        self._monotonic_ms = monotonic_ms
        self._t0 = monotonic_ms()
        self._lock = threading.Lock()
        self.event_id = 0
        self.tracker_id = 0
        self.active: Optional[Dict[str, Any]] = None
        self.last: Optional[Dict[str, Any]] = None

    # -- helpers -------------------------------------------------------------

    # Set by the camera's connection: the video stream clock (ms) or None. Events are stamped on it
    # (clockStream / clockMonotonic) so Protect lines them up with the recording, like a real camera.
    stream_clock_ms: Optional[Callable[[], Optional[int]]] = None

    def _camera_clock_ms(self) -> int:
        src = self.stream_clock_ms
        if src is not None:
            try:
                value = src()
            except Exception:
                value = None
            if value is not None:
                return int(value)
        return max(0, self._monotonic_ms() - self._t0)
    def _next_event_id(self) -> int:
        self.event_id += 1
        return self.event_id

    def _clock(self) -> Dict[str, Any]:
        up = self._camera_clock_ms()
        return {"clockMonotonic": up, "clockStream": up, "clockStreamRate": 1000, "clockWall": self._wall_ms()}

    def _coord(self, progress: float) -> List[int]:
        det = self.active
        w, h = BOX_SIZES[det["objectType"]]
        x = int(50 + max(0.0, min(1.0, progress)) * (1000 - w - 100))
        y = int(min(1000 - h, 650 - h // 2))
        return [x, y, w, h]

    def _base(self, edge: str, object_types: List[str], descriptors: List[Dict[str, Any]],
              zone_status: str) -> Dict[str, Any]:
        det = self.active
        p = self._clock()
        p.update({
            "descriptors": descriptors,
            "displayTimeoutMSec": DISPLAY_TIMEOUT_MS,
            "edgeType": edge,
            "eventId": self._next_event_id(),
            "objectTypes": object_types,
            "smartDetectSnapshotFullFoV": "",
            "smartDetectSnapshotFullFoVHeight": 0,
            "smartDetectSnapshotFullFoVWidth": 0,
            "smartDetectSnapshots": [],
            "zonesStatus": {str(det["zone"]): {"level": det["confidence"], "status": zone_status}},
        })
        return p

    # -- lifecycle -----------------------------------------------------------
    def enter(self, object_type: str = "person", confidence: int = 85, zone: int = 1,
              re_verify_eligible: bool = False, re_verification_snapshot_path: Optional[str] = None) -> Dict[str, Any]:
        """Start a detection. re_verify_eligible: the leave snapshot asks Protect for second-stage verification
        (`reVerifyEligible`); off by default. re_verification_snapshot_path: adds `reVerificationSnapshotPath` to
        the leave snapshot, as real G4 Domes (fw 5.5.51) do with an eligible snapshot (the console's AI daemon
        sends Reverification only for snapshots that carry it); left out by default."""
        if object_type not in OBJECT_TYPES:
            raise ValueError(f"objectType must be one of {', '.join(OBJECT_TYPES)}")
        if not 1 <= int(confidence) <= 100:
            raise ValueError("confidence must be 1-100")
        with self._lock:
            if self.active is not None:
                raise SmartDetectStateError("a simulated detection is already running")
            self.tracker_id += 1
            self.active = {
                "objectType": object_type,
                "confidence": int(confidence),
                "zone": int(zone),
                "trackerID": self.tracker_id,
                "firstShownMs": self._wall_ms(),
                "best": None,
                "reVerifyEligible": bool(re_verify_eligible),
                "reVerificationSnapshotPath": re_verification_snapshot_path,
            }
            return self._moving_payload("enter", 0.0)

    def moving(self, progress: float) -> Dict[str, Any]:
        with self._lock:
            if self.active is None:
                raise SmartDetectStateError("no simulated detection running")
            return self._moving_payload("moving", progress)

    def _moving_payload(self, edge: str, progress: float) -> Dict[str, Any]:
        det = self.active
        coord = self._coord(progress)
        desc = _descriptor(det["objectType"], det["trackerID"], coord, det["confidence"], det["zone"],
                           det["firstShownMs"])
        p = self._base(edge, [det["objectType"]], [desc], edge)
        if det["best"] is None or abs(progress - 0.5) < abs(det["best"]["progress"] - 0.5):
            det["best"] = {"progress": progress, "coord": coord, "clock": dict(p)}
        return p

    def leave(self) -> Dict[str, Any]:
        with self._lock:
            det = self.active
            if det is None:
                raise SmartDetectStateError("no simulated detection running")
            best = det["best"]
            p = self._base("leave", [], [], "leave")
            x, y, w, h = best["coord"]
            frame_h = min(1000, int(h * 2.15))
            frame_w = min(1000, frame_h * 9 // 16)
            fx = max(0, min(1000 - frame_w, x + w // 2 - frame_w // 2))
            fy = max(0, min(1000 - frame_h, y + h // 2 - frame_h // 2))
            tid = det["trackerID"]
            snap_extra = ({"reVerificationSnapshotPath": det["reVerificationSnapshotPath"]}
                          if det.get("reVerificationSnapshotPath") else {})
            p.update({
                "smartDetectSnapshotFullFoV": f"smartdetectsnap_zone_{tid:08d}_fullfov.jpg",
                "smartDetectSnapshotFullFoVHeight": 360,
                "smartDetectSnapshotFullFoVWidth": 640,
                "smartDetectSnapshots": [{
                    "clockBestMonotonic": best["clock"]["clockMonotonic"],
                    "clockBestWall": best["clock"]["clockWall"],
                    "confidenceLevel": det["confidence"],
                    "coord": best["coord"],
                    "framingRect": [fx, fy, frame_w, frame_h],
                    "reVerifyEligible": det["reVerifyEligible"],
                    "smartDetectSnapshot": f"smartdetectsnap_zone_{tid}{best['clock']['clockWall']}.jpg",
                    "smartDetectSnapshotHeight": 360,
                    "smartDetectSnapshotName": "",
                    "smartDetectSnapshotType": det["objectType"],
                    "smartDetectSnapshotWidth": 360,
                    "trackerID": tid,
                    **snap_extra,
                }],
                "trackerIDAttrMap": {str(tid): {"objectType": det["objectType"], "zone": [det["zone"]]}},
            })
            self.last = {"objectType": det["objectType"], "trackerID": tid, "endedAtMs": p["clockWall"]}
            self.active = None
            return p

    def package_detected(self, confidence: int = 80, zone: int = 1, coord: Optional[List[int]] = None,
                         tracker_id: Optional[int] = None) -> Dict[str, Any]:
        """One "packageDetected" EventSmartDetect: a parcel seen in `zone` (Unifi/package_detect.py).

        Fields Protect 6.1.65 reads: clockWall, zonesStatus (score),
        smartDetectSnapshots[] {smartDetectSnapshot, smartDetectSnapshotType "package"} and
        smartDetectSnapshotFullFoV. The rest follows the leave message. The 7.x Device Server's
        exact expectations are checked live (docs/package.md). Independent of a running detection.
        coord / tracker_id: the parcel's box and trackerID when a detector found it (Unifi/package_check.py)."""
        if not 1 <= int(confidence) <= 100:
            raise ValueError("confidence must be 1-100")
        with self._lock:
            if tracker_id is None:
                self.tracker_id += 1
                tid = self.tracker_id
            else:
                tid = int(tracker_id)
            p = self._clock()
            if coord is None:
                w, h = 160, 120  # a parcel on the ground, lower middle of the frame
                coord = [500 - w // 2, 760 - h // 2, w, h]
            coord = [int(v) for v in coord]
            w, h = coord[2], coord[3]
            frame_h = min(1000, int(h * 2.15))
            frame_w = min(1000, frame_h * 9 // 16)
            fx = max(0, min(1000 - frame_w, coord[0] + w // 2 - frame_w // 2))
            fy = max(0, min(1000 - frame_h, coord[1] + h // 2 - frame_h // 2))
            # One package descriptor too: the 7.x DS took no score from zonesStatus (live 2026-12-01).
            desc = _descriptor("package", tid, coord, int(confidence), int(zone), p["clockWall"])
            p.update({
                "descriptors": [desc],
                "displayTimeoutMSec": DISPLAY_TIMEOUT_MS,
                "edgeType": "packageDetected",
                "eventId": self._next_event_id(),
                "objectTypes": ["package"],
                "smartDetectSnapshotFullFoV": f"smartdetectsnap_package_{tid:08d}_fullfov.jpg",
                "smartDetectSnapshotFullFoVHeight": 360,
                "smartDetectSnapshotFullFoVWidth": 640,
                "smartDetectSnapshots": [{
                    "clockBestMonotonic": p["clockMonotonic"],
                    "clockBestWall": p["clockWall"],
                    "confidenceLevel": int(confidence),
                    "coord": coord,
                    "framingRect": [fx, fy, frame_w, frame_h],
                    "reVerifyEligible": False,
                    "smartDetectSnapshot": f"smartdetectsnap_package_{tid}{p['clockWall']}.jpg",
                    "smartDetectSnapshotHeight": 360,
                    "smartDetectSnapshotName": "",
                    "smartDetectSnapshotType": "package",
                    "smartDetectSnapshotWidth": 360,
                    "trackerID": tid,
                }],
                "trackerIDAttrMap": {str(tid): {"objectType": "package", "zone": [int(zone)]}},
                "zonesStatus": {str(int(zone)): {"level": int(confidence), "status": "packageDetected"}},
            })
            self.last = {"objectType": "package", "trackerID": tid, "endedAtMs": p["clockWall"]}
            return p

    def reset(self) -> None:
        with self._lock:
            self.active = None

    def status(self) -> Dict[str, Any]:
        with self._lock:
            act = None
            if self.active is not None:
                act = {k: self.active[k] for k in ("objectType", "confidence", "zone", "trackerID", "reVerifyEligible")}
            return {"active": act, "eventId": self.event_id, "last": self.last}
