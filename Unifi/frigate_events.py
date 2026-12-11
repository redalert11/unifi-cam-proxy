"""Frigate tracked objects -> Protect EventSmartDetect (roadmap Phase 2).

One translator per camera. Frigate publishes `events` messages (type new / update / end, with the
object's `after` state: label, box in detect pixels, score, current_zones, false_positive). The
translator keeps the Protect side the way a real camera behaves (see Unifi/sim/smart_detect.py,
whose message format was taken from real G4 Dome payloads):

  first object in a zone        -> enter   (one descriptor per tracked object)
  while any object is active    -> moving  every 0.4 s (tick)
  last object gone              -> leave   (best snapshot per tracked object, trackerIDAttrMap)

Only objects Frigate considers true positives, with a Protect type (person / vehicle / animal),
inside at least one Protect zone (Frigate zone "z<id>") are reported. An object Frigate marks
stationary (a parked car, someone sitting still) ends on the Protect side, like a real camera's
event, so Protect closes the event and runs its AI work on it; it is reported again only after
Frigate counts a new position change (`position_changes`), so small movements don't start new events. Boxes go from detect pixels
[x1, y1, x2, y2] to Protect's 0..1000 [x, y, w, h].

Parked vehicles (vehicles only): Frigate can lose a parked car before it counts it as stationary and
find it again with a new id, over and over. So a vehicle that is stationary, or ends without a position
change, also leaves its box behind as a known place. A `new` vehicle id without a position change whose
box is nearly that place (PLACE_MIN_OVERLAP) is the same parked vehicle and is not reported; it is
reported as soon as it gets a position change or its box leaves the place. Only the `new` message is
compared, so a vehicle that drives in from elsewhere stays reported when it stops at a known place. A
place not sighted for PLACE_FORGET_S is forgotten (docs/frigate.md, "Parked vehicles").

Audio: Frigate publishes `<camera>/audio/<label>` ON when a listened-for sound is first heard and
OFF after `max_not_heard` seconds without it (or when audio detection is turned off), plus
`audio_detections` (scores). FrigateAudioTranslator turns that into EventSmartAudio the way the
simulator sends it (Unifi/sim/audio.py): enter for a new Protect type, moving every 1 s, leave for
every type of the event when the last sound ends.
"""
from __future__ import annotations

import itertools
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from Unifi.frigate_config import LABEL_TO_PROTECT, audio_label_type
from Unifi.sim.audio import DEFAULT_LEVEL, audio_payload
from Unifi.sim.smart_detect import DISPLAY_TIMEOUT_MS, _descriptor
from Unifi.snapshot_crops import framing_rect

FUNCTION_NAME = "EventSmartDetect"
UPDATE_INTERVAL_S = 0.4
# Parked vehicles: two boxes are the same place from this intersection over union on. One parked car's
# boxes stay above 0.9 from find to find; two cars of one width reach 0.8 only less than 1/9 of it apart.
PLACE_MIN_OVERLAP = 0.8
PLACE_FORGET_S = 30 * 60  # a car that is still found again after this long costs two events an hour
PLACES_MAX = 32  # known places per camera; the one sighted longest ago goes first
PARKED_IDS_MAX = 64  # vehicle ids tied to a place; only reached when `end` messages were lost


def protect_coord(box: List[float], width: int, height: int) -> List[int]:
    x1, y1, x2, y2 = (float(v) for v in box[:4])
    sx, sy = 1000.0 / max(1, width), 1000.0 / max(1, height)
    x, y = max(0, min(1000, round(x1 * sx))), max(0, min(1000, round(y1 * sy)))
    w = max(1, min(1000 - x, round((x2 - x1) * sx)))
    h = max(1, min(1000 - y, round((y2 - y1) * sy)))
    return [x, y, w, h]


def box_overlap(a: List[float], b: List[float]) -> float:
    """Intersection over union of two [x1, y1, x2, y2] boxes, 0..1."""
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    inter = w * h
    return inter / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter)


def zone_ids(current_zones: List[str]) -> List[int]:
    out = []
    for z in current_zones or []:
        if isinstance(z, str) and z.startswith("z") and z[1:].isdigit():
            out.append(int(z[1:]))
    return sorted(set(out))


class FrigateDetectionTranslator:
    """State of one camera's Protect smart-detect event, fed by Frigate events."""

    def __init__(self, width: int, height: int, *, require_zone: bool = True,
                 next_event_id: Optional[Callable[[], int]] = None,
                 clock: Optional[Callable[[], Dict[str, int]]] = None,
                 on_best: Optional[Callable[[int, List[int]], None]] = None,
                 next_tracker: Optional[Callable[[], int]] = None,
                 now: Callable[[], float] = time.monotonic) -> None:
        self.width, self.height = int(width), int(height)
        self.require_zone = require_zone
        # Called (trackerID, coord) when an object's best score improves: the moment its thumbnail
        # should show. Must not block (the Bridge grabs the frame in a worker thread).
        self._on_best = on_best
        counter = itertools.count(1)
        self._next_event_id = next_event_id or (lambda: next(counter))
        self._clock = clock or (lambda: {"clockMonotonic": 0, "clockStream": 0, "clockStreamRate": 1000, "clockWall": 0})
        self._lock = threading.Lock()
        # Tracker IDs: the Bridge shares one counter per camera between this translator and the
        # line / loiter one (Unifi/frigate_lines.py), so no two Protect events reuse an ID.
        self._next_tracker = next_tracker or itertools.count(1).__next__
        self.objects: Dict[str, Dict[str, Any]] = {}  # frigate id -> state
        self.ended: List[Dict[str, Any]] = []  # objects that left during the current Protect event
        self.parked: Dict[str, int] = {}  # frigate id -> position_changes when it went stationary
        self._now = now
        self.places: List[Dict[str, Any]] = []  # where still vehicles are: {"box" (detect px), "seen"}
        # frigate id of a parked vehicle -> {"box": its place, "hold": it was recognised by that box (a new
        # id), so leaving the box ends the quiet as well as a position change does}
        self.anchors: Dict[str, Dict[str, Any]] = {}
        self.parked_finds = 0  # new ids recognised as a vehicle already parked
        self.active = False
        self.sent = 0

    # -- helpers -------------------------------------------------------------
    def _reportable(self, after: Dict[str, Any]) -> bool:
        if after.get("false_positive", False):
            return False
        if after.get("label") not in LABEL_TO_PROTECT:
            return False
        if self.require_zone and not zone_ids(after.get("current_zones") or []):
            return False
        return bool(after.get("box"))

    def _descriptors(self, clock: Dict[str, int]) -> List[Dict[str, Any]]:
        out = []
        for st in self.objects.values():
            out.append(_descriptor(st["type"], st["trackerID"], st["coord"], st["confidence"], st["zones"][0] if st["zones"] else 1,
                                   st["firstShownMs"]) | {"zones": st["zones"] or [1]})
        return out

    def _base(self, edge: str, clock: Dict[str, int]) -> Dict[str, Any]:
        p = dict(clock)
        types = sorted({st["type"] for st in self.objects.values()}) if edge != "leave" else []
        zones: Dict[str, Any] = {}
        if edge != "leave":
            for st in self.objects.values():
                for z in st["zones"] or [1]:
                    lvl = max(st["confidence"], zones.get(str(z), {}).get("level", 0))
                    zones[str(z)] = {"level": lvl, "status": edge}
        else:
            for st in self.ended:
                for z in st["zones"] or [1]:
                    zones[str(z)] = {"level": st["best"]["confidence"], "status": "leave"}
        p.update({
            "descriptors": self._descriptors(clock) if edge != "leave" else [],
            "displayTimeoutMSec": DISPLAY_TIMEOUT_MS,
            "edgeType": edge,
            "eventId": self._next_event_id(),
            "objectTypes": types,
            "smartDetectSnapshotFullFoV": "",
            "smartDetectSnapshotFullFoVHeight": 0,
            "smartDetectSnapshotFullFoVWidth": 0,
            "smartDetectSnapshots": [],
            "zonesStatus": zones,
        })
        self.sent += 1
        return p

    def _leave(self, clock: Dict[str, int]) -> Dict[str, Any]:
        p = self._base("leave", clock)
        snaps, attr = [], {}
        for st in self.ended:
            b = st["best"]
            tid = st["trackerID"]
            snaps.append({
                "clockBestMonotonic": b["clock"]["clockMonotonic"],
                "clockBestWall": b["clock"]["clockWall"],
                "confidenceLevel": b["confidence"],
                "coord": b["coord"],
                "framingRect": framing_rect(b["coord"]),
                "reVerifyEligible": False,
                "smartDetectSnapshot": f"smartdetectsnap_zone_{tid}{b['clock']['clockWall']}.jpg",
                "smartDetectSnapshotHeight": 360,
                "smartDetectSnapshotName": "",
                "smartDetectSnapshotType": st["type"],
                "smartDetectSnapshotWidth": 360,
                "trackerID": tid,
            })
            attr[str(tid)] = {"objectType": st["type"], "zone": st["zones"] or [1]}
        first = self.ended[0]["trackerID"] if self.ended else 0
        p.update({
            "smartDetectSnapshotFullFoV": f"smartdetectsnap_zone_{first:08d}_fullfov.jpg" if self.ended else "",
            "smartDetectSnapshotFullFoVHeight": 360 if self.ended else 0,
            "smartDetectSnapshotFullFoVWidth": 640 if self.ended else 0,
            "smartDetectSnapshots": snaps,
            "trackerIDAttrMap": attr,
        })
        self.ended = []
        self.active = False
        return p

    # -- parked vehicles -----------------------------------------------------
    def _place(self, box: List[float], now: float) -> Optional[Dict[str, Any]]:
        """The known place this box is at, if any (the closest one)."""
        self.places = [p for p in self.places if now - p["seen"] < PLACE_FORGET_S]
        best = max(self.places, key=lambda p: box_overlap(box, p["box"]), default=None)
        return best if best is not None and box_overlap(box, best["box"]) >= PLACE_MIN_OVERLAP else None

    def _remember(self, box: List[float], now: float) -> List[float]:
        """A still vehicle was sighted here. Returns the place's box, which stays as first seen, so a
        creeping vehicle can't drag its place along."""
        place = self._place(box, now)
        if place is None:
            if len(self.places) >= PLACES_MAX:
                self.places.remove(min(self.places, key=lambda p: p["seen"]))
            place = {"box": [float(v) for v in box[:4]]}
            self.places.append(place)
        place["seen"] = now
        return place["box"]

    def _anchor(self, fid: str, box: List[float], hold: bool) -> None:
        self.anchors[fid] = {"box": box, "hold": hold}
        while len(self.anchors) > PARKED_IDS_MAX:
            old = next(iter(self.anchors))
            self.anchors.pop(old)
            self.parked.pop(old, None)  # without its place it must not stay quiet

    # -- input -------------------------------------------------------------------
    def on_event(self, message: Dict[str, Any]) -> List[Dict[str, Any]]:
        """A Frigate `events` message -> Protect payloads to send now (0, 1 or 2)."""
        kind = message.get("type")
        after = message.get("after") or {}
        fid = after.get("id")
        if not fid:
            return []
        with self._lock:
            out: List[Dict[str, Any]] = []
            if kind == "end" and self._drove_off(fid, after):
                out = self._apply("update", fid, after)  # it only shows in the last message: still report it
            return out + self._apply(kind, fid, after)

    def _drove_off(self, fid: str, after: Dict[str, Any]) -> bool:
        """A vehicle kept quiet by its place that is no longer there."""
        anchor, box = self.anchors.get(fid), after.get("box")
        if not (anchor and anchor["hold"] and fid in self.parked):
            return False
        return (int(after.get("position_changes") or 0) > self.parked[fid]
                or bool(box) and box_overlap(box, anchor["box"]) < PLACE_MIN_OVERLAP)

    def _apply(self, kind: str, fid: str, after: Dict[str, Any]) -> List[Dict[str, Any]]:
        """One Frigate message into the state (lock held)."""
        clock = self._clock()
        out: List[Dict[str, Any]] = []
        moves = int(after.get("position_changes") or 0)
        now = self._now()
        box = after.get("box")
        vehicle = (LABEL_TO_PROTECT.get(after.get("label")) == "vehicle" and bool(box)
                   and not after.get("false_positive", False))
        if kind == "new" and vehicle and moves == 0:
            place = self._place(box, now)
            if place is not None:  # a parked vehicle found again under a new id
                self.parked[fid] = 0
                self._anchor(fid, place["box"], hold=True)
                self.parked_finds += 1
        if kind == "end":
            still_at = self.parked.pop(fid, 0)  # never stationary: still only without any position change
            anchor = self.anchors.pop(fid, None)
            if vehicle and moves <= still_at:
                self._remember(anchor["box"] if anchor else box, now)
        elif after.get("stationary"):
            self.parked.setdefault(fid, moves)
            if vehicle:
                hold = self.anchors.get(fid, {}).get("hold", False)
                self._anchor(fid, self._remember(box, now), hold)
        elif fid in self.parked:
            anchor = self.anchors.get(fid)
            if moves <= self.parked[fid] and not self._drove_off(fid, after):
                if anchor:
                    self._remember(anchor["box"], now)
                return out  # still where it stopped
            self.parked.pop(fid)
            if anchor:  # it drives off: its place is free
                self.anchors.pop(fid)
                self.places = [p for p in self.places
                               if box_overlap(p["box"], anchor["box"]) < PLACE_MIN_OVERLAP]
        if kind == "end" or fid in self.parked or not self._reportable(after):
            st = self.objects.pop(fid, None)
            if st is not None:
                self.ended.append(st)
                if not self.objects and self.active:
                    out.append(self._leave(clock))
            return out
        conf = int(round(100 * float(after.get("top_score") or after.get("score") or 0)))
        coord = protect_coord(after["box"], self.width, self.height)
        st = self.objects.get(fid)
        if st is None:
            st = {"type": LABEL_TO_PROTECT[after["label"]], "trackerID": self._next_tracker(),
                  "firstShownMs": clock["clockWall"], "best": None}
            self.objects[fid] = st
        st.update({"coord": coord, "confidence": max(1, min(100, conf)),
                   "zones": zone_ids(after.get("current_zones") or [])})
        score = float(after.get("score") or 0)
        if st["best"] is None or score >= st["best"]["score"]:
            st["best"] = {"score": score, "coord": coord, "confidence": st["confidence"], "clock": dict(clock)}
            if self._on_best is not None:
                try:
                    self._on_best(st["trackerID"], coord)
                except Exception:
                    pass
        if not self.active:
            self.active = True
            out.append(self._base("enter", clock))
        return out

    def tick(self) -> Optional[Dict[str, Any]]:
        """Periodic `moving` update while objects are active (call every UPDATE_INTERVAL_S)."""
        with self._lock:
            if not self.active or not self.objects:
                return None
            return self._base("moving", self._clock())

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {"active": self.active, "objects": [{"type": s["type"], "trackerID": s["trackerID"],
                                                        "zones": s["zones"], "confidence": s["confidence"]}
                                                       for s in self.objects.values()],
                    "sent": self.sent, "parkedPlaces": len(self.places), "parkedFinds": self.parked_finds}


class FrigateAudioTranslator:
    """State of one camera's Protect audio event, fed by Frigate's <camera>/audio/<label> ON/OFF.

    `types` are the Protect audio types enabled for the camera; labels of other types are ignored.
    next_event_id / clock come from the camera's AudioSimulator, so simulated and real audio events
    share one eventId counter and the video stream clock."""

    def __init__(self, types=(), *, next_event_id: Optional[Callable[[], int]] = None,
                 clock: Optional[Callable[[], Dict[str, int]]] = None) -> None:
        self.types = list(types)
        counter = itertools.count(1)
        self._next_event_id = next_event_id or (lambda: next(counter))
        self._clock = clock or (lambda: {"clockMonotonic": 0, "clockStream": 0, "clockStreamRate": 1000, "clockWall": 0})
        self._lock = threading.Lock()
        self.heard: Dict[str, str] = {}  # Frigate label being heard -> Protect type
        self.scores: Dict[str, float] = {}
        self.event_types: List[str] = []  # Protect types in the running event
        self.sent = 0

    @property
    def active(self) -> bool:
        return bool(self.event_types)

    def _payload(self, states: Dict[str, str]) -> Dict[str, Any]:
        scores = [self.scores[lab] for lab in self.heard if lab in self.scores]
        level = max(1, min(100, int(round(100 * max(scores))))) if scores else DEFAULT_LEVEL
        event_id = self._next_event_id()
        self.sent += 1
        return audio_payload(self._clock(), event_id, states, level)

    def on_label(self, label: str, state: str) -> List[Dict[str, Any]]:
        """`<camera>/audio/<label>` ON/OFF -> Protect payloads to send now (0 or 1)."""
        with self._lock:
            if state == "ON":
                typ = audio_label_type(label, self.types)
                if typ is None or label in self.heard:
                    return []
                self.heard[label] = typ
                if typ in self.event_types:
                    return []  # another label of a type already in the event
                self.event_types.append(typ)
                states = {t: "moving" for t in self.heard.values()}
                states[typ] = "enter"
                return [self._payload(states)]
            if state == "OFF":
                if self.heard.pop(label, None) is None:
                    return []
                self.scores.pop(label, None)
                if self.heard:
                    return []
                return [self._leave()]
            return []

    def _leave(self) -> Dict[str, Any]:
        p = self._payload({t: "leave" for t in self.event_types})
        self.event_types = []
        self.heard.clear()
        self.scores.clear()
        return p

    def on_scores(self, labels: Dict[str, Any]) -> None:
        """`audio_detections` for this camera ({label: {score, ...}}): levels for the next payloads."""
        with self._lock:
            for lab, det in (labels or {}).items():
                score = det.get("score") if isinstance(det, dict) else None
                if lab in self.heard and isinstance(score, (int, float)):
                    self.scores[lab] = float(score)

    def tick(self) -> Optional[Dict[str, Any]]:
        """Periodic `moving` while sounds are heard (every 1 s). A type no longer heard is "none"."""
        with self._lock:
            if not self.event_types or not self.heard:
                return None
            return self._payload({t: "moving" for t in self.heard.values()})

    def end(self) -> Optional[Dict[str, Any]]:
        """End a running event now (Frigate's websocket went away, so no OFF will come)."""
        with self._lock:
            return self._leave() if self.event_types else None

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {"active": bool(self.event_types), "types": list(self.event_types),
                    "labels": sorted(self.heard), "sent": self.sent}
