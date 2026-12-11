"""Protect crossing lines and loiter zones for Frigate detections (roadmap Phase 2).

Protect's side (7.3.74; sources and reasons in docs/frigate.md, "Crossing lines and loiter zones"):

  ChangeSmartDetectSettings (what Protect sends the camera):
    lines.N        {coord: [x1, y1, x2, y2, xa, ya] (0..1000), crosslineDirection: A2B | B2A | none,
                    objectTypes, sensitivity, triggerLight}
                   (x1, y1)-(x2, y2) is the line. (xa, ya) is Protect's "point A": midpoint +
                   (y2 - y1, -(x2 - x1)), so it marks side A. A2B = objects going from side A to side B;
                   `none` = both directions.
    loiterZones.N  {coord, loiterTriggerTimeMaps {i: {objectType, loiterTriggerTime ms}}, objectTypes,
                   sensitivity}  -> Frigate zones lN_<seconds> (Unifi/frigate_config.py loiter_zones)

  EventSmartDetect (what the camera sends back): Protect takes the event type from the first status map in
  the message (zonesStatus -> smartDetectZone, linesStatus -> smartDetectLine, loiterZonesStatus ->
  smartDetectLoiterZone) and keeps one enter / moving / leave sequence per camera and type. So line and
  loiter messages carry only their own map, never zonesStatus:
    linesStatus        {"<line>": {person|vehicle|animal: {crosslineA2B, crosslineB2A, crosslineA2BAdd,
                        crosslineB2AAdd}, level, status}}: crosslineA2B / B2A = crossings so far in this
                        event; *Add = crossings not yet added to Protect's line counter. DS adds the *Add
                        values of the `enter` and of the `leave` (not of `moving`), so those two carry each
                        crossing once: enter the crossings so far, leave those since. `moving` carries the
                        same not-yet-counted crossings for the live count, or 0 for a line that first shows
                        up in it (status enter; whether DS counts that is not known, so leave counts them).
    loiterZonesStatus  {"<zone>": {level, status}}
  Descriptors list the ids under `lines` / `loiterZones`, trackerIDAttrMap uses `line` / `loiter`, and the
  snapshot names start smartdetectsnap_line_ / smartdetectsnap_loiter_ (Protect then asks the camera for
  smartDetectLineSnapshot / smartDetectLoiterSnapshot, which Unifi/wss_manager.py serves by name).

Frigate's side:
  Lines: Frigate 0.18 has no line crossing. The Bridge follows each object's reference point, the bottom
  centre of its box (the point Frigate tests zones with), through Frigate's `events` updates (Frigate sends
  one at least every ~5 % of the frame the point moves). A crossing is counted when the point is clearly on
  one side, then clearly on the other, and the step between those two points cuts the drawn segment.
  Everything is in the camera's detect pixels (Protect's 0..1000 scaled by the detect width and height), so
  distances are true pixels whatever the aspect ratio. Debounce: a dead band either side of the line (5 %
  of the box height, 2 px .. 1 % of the shorter frame side) and at most one counted crossing per object and line every
  CROSS_COOLDOWN_S.
  Loiter: Frigate puts a loiter zone in the object's current_zones once the object has been in it for the
  zone's loitering_time; that object then loiters until the zone leaves its current_zones, it ends, or
  LOITER_MAX_S passes (then it must leave the zone before it can loiter there again).

One translator per camera; the Bridge (Web/frigate_bridge.py) feeds it the camera's Frigate events and
calls tick() every UPDATE_INTERVAL_S.
"""
from __future__ import annotations

import itertools
import math
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from Unifi.frigate_config import LABEL_TO_PROTECT, PROTECT_TO_LABELS, loiter_triggers, loiter_zone_id, score_threshold
from Unifi.frigate_events import protect_coord, zone_ids
from Unifi.sim.smart_detect import DISPLAY_TIMEOUT_MS, _descriptor
from Unifi.snapshot_crops import framing_rect

Point = Tuple[float, float]

LINE_HOLD_S = 2.0        # a line event ends this long after its last crossing
CROSS_COOLDOWN_S = 1.5   # per object and line: at most one counted crossing in this time
BAND_FRAC = 0.05         # dead band either side of a line: this share of the box height ...
BAND_MIN_PX = 2.0        # ... at least this many pixels ...
BAND_MAX_FRAC = 0.01     # ... and at most this share of the shorter frame side (7 px at 720)
LOITER_MAX_S = 300.0     # one loiter episode per object and zone lasts at most this long (Protect's 5 min)
SIDES_MAX = 512          # per-object line state kept; older entries go (Frigate sends no `end` for false positives)
SIDES_IDLE_S = 600.0
DIRECTIONS = {"A2B": "A2B", "B2A": "B2A"}  # crosslineDirection; anything else (none) = both


# --- Protect settings ------------------------------------------------------------------------------

@dataclass(frozen=True)
class LineSpec:
    """One Protect line as Protect sent it (0..1000 units)."""
    id: int
    coord: Tuple[float, ...]
    direction: str  # A2B | B2A | both
    types: Tuple[str, ...]
    sensitivity: int


@dataclass(frozen=True)
class LoiterSpec:
    """One Protect loiter zone: the types it loiter-detects and its sensitivity (times are Frigate's)."""
    id: int
    types: Tuple[str, ...]
    sensitivity: int


def _smart(settings: Dict[str, Any]) -> Dict[str, Any]:
    lr = settings.get("lastReceived") or {}
    val = lr.get("ChangeSmartDetectSettings") if isinstance(lr, dict) else None
    return val if isinstance(val, dict) else {}


def _sensitivity(v: Any) -> int:
    try:
        return max(0, min(100, int(v)))
    except (TypeError, ValueError):
        return 50


def protect_lines(settings: Dict[str, Any]) -> Tuple[LineSpec, ...]:
    """The camera's crossing lines from the last ChangeSmartDetectSettings."""
    smart = _smart(settings)
    enabled = smart.get("enableSmartDetect")
    enabled = [t for t in (enabled if isinstance(enabled, list) else PROTECT_TO_LABELS) if t in PROTECT_TO_LABELS]
    out = []
    lines = smart.get("lines")
    for key, ln in sorted(lines.items(), key=lambda kv: str(kv[0])) if isinstance(lines, dict) else []:
        if not isinstance(ln, dict) or not str(key).isdigit():
            continue
        vals = tuple(float(v) for v in (ln.get("coord") or []) if isinstance(v, (int, float)))
        if len(vals) < 4:
            continue
        types = [t for t in (ln.get("objectTypes") or enabled) if t in enabled]
        if not types:
            continue
        out.append(LineSpec(int(key), vals, DIRECTIONS.get(ln.get("crosslineDirection"), "both"), tuple(types),
                            _sensitivity(ln.get("sensitivity", 50))))
    return tuple(out)


def protect_loiter_zones(settings: Dict[str, Any]) -> Tuple[LoiterSpec, ...]:
    """The camera's loiter zones (those with at least one trigger) from the last ChangeSmartDetectSettings."""
    smart = _smart(settings)
    out = []
    zones = smart.get("loiterZones")
    for key, z in sorted(zones.items(), key=lambda kv: str(kv[0])) if isinstance(zones, dict) else []:
        if not isinstance(z, dict) or not str(key).isdigit():
            continue
        types = tuple(sorted(loiter_triggers(z)))
        if types:
            out.append(LoiterSpec(int(key), types, _sensitivity(z.get("sensitivity", 50))))
    return tuple(out)


# --- geometry (detect pixels) ----------------------------------------------------------------------

def _cross(o: Point, p: Point, q: Point) -> float:
    """z of (p - o) x (q - o)."""
    return (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])


def bottom_centre(box: Iterable[float]) -> Point:
    """Frigate's reference point of an object: the bottom centre of its box [x1, y1, x2, y2]."""
    x1, _y1, x2, y2 = (float(v) for v in list(box)[:4])
    return ((x1 + x2) / 2.0, y2)


def dead_band(box: Iterable[float], width: int, height: int) -> float:
    """Half-width (pixels) of the band around a line in which an object's side is not decided."""
    b = [float(v) for v in list(box)[:4]]
    return min(max(BAND_MIN_PX, BAND_FRAC * abs(b[3] - b[1])), BAND_MAX_FRAC * min(width, height))


@dataclass(frozen=True)
class Line:
    """A Protect line in a camera's detect pixels."""
    id: int
    a: Point
    b: Point
    a_sign: float  # sign of _cross(a, b, p) for points p on side A
    direction: str
    types: Tuple[str, ...]
    min_score: float

    @classmethod
    def from_spec(cls, spec: LineSpec, width: int, height: int) -> Optional["Line"]:
        """Scale Protect's 0..1000 coord by this camera's detect size. None for a line under 1 px."""
        sx, sy = width / 1000.0, height / 1000.0
        c = spec.coord
        a, b = (c[0] * sx, c[1] * sy), (c[2] * sx, c[3] * sy)
        if math.hypot(b[0] - a[0], b[1] - a[1]) < 1.0:
            return None
        # Side A: Protect's point A when sent, else Protect's rule (midpoint + (dy, -dx) in 0..1000 units).
        # Scaling x and y by positive factors keeps the side, so either works in pixels.
        s = _cross(a, b, (c[-2] * sx, c[-1] * sy)) if len(c) >= 6 else 0.0
        if s == 0.0:
            mx, my = (c[0] + c[2]) / 2.0, (c[1] + c[3]) / 2.0
            s = _cross(a, b, ((mx + c[3] - c[1]) * sx, (my - (c[2] - c[0])) * sy))
        return cls(spec.id, a, b, 1.0 if s > 0 else -1.0, spec.direction, spec.types, score_threshold(spec.sensitivity))

    @property
    def length(self) -> float:
        return math.hypot(self.b[0] - self.a[0], self.b[1] - self.a[1])

    def side_distance(self, p: Point) -> float:
        """Signed distance (pixels) of p from the line through a and b: > 0 on side A, < 0 on side B."""
        return self.a_sign * _cross(self.a, self.b, p) / self.length

    def crossing(self, p0: Point, p1: Point, tolerance: float = 0.0) -> Optional[str]:
        """"A2B" / "B2A" if the step p0 -> p1 goes from one side to the other through the drawn segment
        (extended by `tolerance` pixels at both ends), else None."""
        d0, d1 = self.side_distance(p0), self.side_distance(p1)
        if d0 * d1 >= 0:
            return None
        t = d0 / (d0 - d1)
        q = (p0[0] + t * (p1[0] - p0[0]), p0[1] + t * (p1[1] - p0[1]))
        ux, uy = self.b[0] - self.a[0], self.b[1] - self.a[1]
        u = ((q[0] - self.a[0]) * ux + (q[1] - self.a[1]) * uy) / (self.length ** 2)
        eps = tolerance / self.length
        if u < -eps or u > 1.0 + eps:
            return None
        return "A2B" if d0 > 0 else "B2A"


# --- translator ----------------------------------------------------------------------------------------

class FrigateLineLoiterTranslator:
    """One camera's Protect line and loiter events, fed by Frigate `events` messages."""

    def __init__(self, width: int, height: int, lines: Iterable[LineSpec] = (), loiter: Iterable[LoiterSpec] = (), *,
                 next_event_id: Optional[Callable[[], int]] = None,
                 clock: Optional[Callable[[], Dict[str, int]]] = None,
                 next_tracker: Optional[Callable[[], int]] = None,
                 now: Callable[[], float] = time.monotonic,
                 on_frame: Optional[Callable[[str, int, List[int]], None]] = None) -> None:
        self.width, self.height = int(width), int(height)
        lines, loiter = tuple(lines), tuple(loiter)
        self.key = (self.width, self.height, lines, loiter)  # the Bridge rebuilds the translator when it changes
        self.lines: Dict[int, Line] = {}
        for spec in lines:
            ln = Line.from_spec(spec, self.width, self.height)
            if ln is not None:
                self.lines[ln.id] = ln
        self.loiter: Dict[int, Tuple[Tuple[str, ...], float]] = {z.id: (z.types, score_threshold(z.sensitivity)) for z in loiter}
        counter = itertools.count(1)
        self._next_event_id = next_event_id or (lambda: next(counter))
        self._clock = clock or (lambda: {"clockMonotonic": 0, "clockStream": 0, "clockStreamRate": 1000, "clockWall": 0})
        self._next_tracker = next_tracker or itertools.count(1).__next__
        self._now = now
        # Called (kind "line" / "loiter", trackerID, coord) at the moment the thumbnail should show (the
        # crossing, the start of loitering). Must not block.
        self._on_frame = on_frame
        self._lock = threading.Lock()
        self._sides: Dict[Tuple[str, int], Dict[str, Any]] = {}  # (frigate id, line) -> side, anchor, last count
        self.line_event: Optional[Dict[str, Any]] = None
        self.loiter_event: Optional[Dict[str, Any]] = None
        self._loiter_done: Dict[str, set] = {}  # frigate id -> zones whose episode hit LOITER_MAX_S
        self.crossings = 0
        self.sent = 0

    # -- input ------------------------------------------------------------------------------------------
    def on_event(self, message: Dict[str, Any]) -> List[Dict[str, Any]]:
        """A Frigate `events` message -> Protect payloads to send now."""
        after = message.get("after") or {}
        fid = after.get("id")
        if not fid:
            return []
        with self._lock:
            clock, now = self._clock(), self._now()
            if message.get("type") == "end":
                for key in [k for k in self._sides if k[0] == fid]:
                    self._sides.pop(key, None)
                self._loiter_done.pop(fid, None)
                if self.line_event and fid in self.line_event["objects"]:
                    self.line_event["objects"][fid]["gone"] = True
                return self._loiter(fid, None, clock, now)
            box = after.get("box")
            if not box or len(box) < 4:
                return []
            ok = not after.get("false_positive", False) and after.get("label") in LABEL_TO_PROTECT
            out = self._lines(fid, after, ok, clock, now)
            out += self._loiter(fid, after if ok else None, clock, now)
            return out

    def tick(self) -> List[Dict[str, Any]]:
        """Every UPDATE_INTERVAL_S: `moving` for running events, `leave` when a line event's hold time is up
        or the last loiter episode ran out."""
        out = []
        with self._lock:
            clock, now = self._clock(), self._now()
            ev = self.line_event
            if ev is not None:
                out.append(self._line_payload("leave" if now - ev["last"] >= LINE_HOLD_S else "moving", clock))
            ev = self.loiter_event
            if ev is not None:
                for fid, st in list(ev["objects"].items()):
                    if now - st["since"] >= LOITER_MAX_S:
                        self._loiter_done.setdefault(fid, set()).update(st["loiterZones"])
                        ev["ended"].append(ev["objects"].pop(fid))
                out.append(self._loiter_payload("moving" if ev["objects"] else "leave", clock))
        return out

    def end(self) -> List[Dict[str, Any]]:
        """End running events now (settings changed, or Frigate's websocket went away)."""
        out = []
        with self._lock:
            clock = self._clock()
            if self.line_event is not None:
                out.append(self._line_payload("leave", clock))
            if self.loiter_event is not None:
                ev = self.loiter_event
                ev["ended"] += list(ev["objects"].values())
                ev["objects"].clear()
                out.append(self._loiter_payload("leave", clock))
            self._sides.clear()
            self._loiter_done.clear()
        return out

    # -- lines --------------------------------------------------------------------------------------------
    def _lines(self, fid: str, after: Dict[str, Any], ok: bool, clock: Dict[str, int], now: float) -> List[Dict[str, Any]]:
        if not self.lines:
            return []
        box = after["box"]
        p, band = bottom_centre(box), dead_band(box, self.width, self.height)
        ptype = LABEL_TO_PROTECT.get(after.get("label"))
        score = float(after.get("top_score") or after.get("score") or 0)
        crossed = []
        for ln in self.lines.values():
            st = self._sides.setdefault((fid, ln.id), {"side": 0, "anchor": None, "last": -math.inf})
            st["seen"] = now
            d = ln.side_distance(p)
            if abs(d) <= band:
                continue  # too close to the line to tell its side: wait for the next update
            side = 1 if d > 0 else -1
            if side == st["side"] or st["side"] == 0:
                st.update(side=side, anchor=p)
                continue
            direction = ln.crossing(st["anchor"], p, band)  # None: it went round the end of the line
            st.update(side=side, anchor=p)
            if direction is None or now - st["last"] < CROSS_COOLDOWN_S:
                continue
            if not ok or ptype not in ln.types or score < ln.min_score:
                continue
            if ln.direction != "both" and direction != ln.direction:
                continue
            st["last"] = now
            crossed.append((ln.id, direction))
        if len(self._sides) > SIDES_MAX:
            for key in [k for k, v in self._sides.items() if now - v["seen"] > SIDES_IDLE_S]:
                self._sides.pop(key, None)
        ev = self.line_event
        if not crossed:
            st = ev["objects"].get(fid) if ev else None
            if st is not None:  # keep its box current in the `moving` descriptors
                st.update(coord=protect_coord(box, self.width, self.height),
                          zones=zone_ids(after.get("current_zones") or []), gone=False)
            return []
        new_event = ev is None
        if new_event:
            ev = self.line_event = {"objects": {}, "counts": {}, "counted": {}, "levels": {}, "reported": set(),
                                    "last": now}
        coord = protect_coord(box, self.width, self.height)
        conf = max(1, min(100, int(round(100 * score))))
        st = ev["objects"].get(fid)
        if st is None:
            st = ev["objects"][fid] = {"type": ptype, "trackerID": self._next_tracker(),
                                       "firstShownMs": clock["clockWall"], "lines": []}
        st.update(coord=coord, confidence=conf, zones=zone_ids(after.get("current_zones") or []), gone=False,
                  best={"coord": coord, "confidence": conf, "clock": dict(clock)})  # thumbnail: the crossing
        for lid, direction in crossed:
            if lid not in st["lines"]:
                st["lines"].append(lid)
            counts = ev["counts"].setdefault(lid, {}).setdefault(ptype, {"A2B": 0, "B2A": 0})
            counts[direction] += 1
            ev["levels"][lid] = max(ev["levels"].get(lid, 0), conf)
            self.crossings += 1
        ev["last"] = now
        self._frame("line", st["trackerID"], coord)
        return [self._line_payload("enter" if new_event else "moving", clock)]

    def _line_payload(self, edge: str, clock: Dict[str, int]) -> Dict[str, Any]:
        """crosslineA2B / B2A: the event's crossings so far. *Add: those not yet in Protect's counter. DS adds
        the *Add values of the enter and of the leave to the line counter (live test 2026-11-29, Protect
        7.3.74), so only those two messages move crossings into `counted`."""
        ev = self.line_event
        counts_now = edge in ("enter", "leave")
        status = {}
        for lid, per_type in sorted(ev["counts"].items()):
            state = "leave" if edge == "leave" else ("enter" if lid not in ev["reported"] else edge)
            counted = ev["counted"].setdefault(lid, {})
            s: Dict[str, Any] = {}
            for t, c in sorted(per_type.items()):
                done = counted.setdefault(t, {"A2B": 0, "B2A": 0})
                if counts_now or state != "enter":
                    add = {k: c[k] - done[k] for k in ("A2B", "B2A")}
                else:  # a line joining a running event: leave counts its crossings, whatever DS does here
                    add = {"A2B": 0, "B2A": 0}
                s[t] = {"crosslineA2B": c["A2B"], "crosslineB2A": c["B2A"],
                        "crosslineA2BAdd": add["A2B"], "crosslineB2AAdd": add["B2A"]}
                if counts_now:
                    done.update(c)
            s["level"] = ev["levels"][lid]
            s["status"] = state
            status[str(lid)] = s
        ev["reported"].update(ev["counts"])
        objs = list(ev["objects"].values())
        live = [st for st in objs if not st["gone"]]
        p = self._base(edge, clock, live)
        p["linesStatus"] = status
        if edge == "leave":
            self._snapshots(p, objs, "line")
            self.line_event = None
        return p

    # -- loiter -------------------------------------------------------------------------------------------
    def _loiter(self, fid: str, after: Optional[Dict[str, Any]], clock: Dict[str, int], now: float) -> List[Dict[str, Any]]:
        if not self.loiter and self.loiter_event is None:
            return []
        zones: List[int] = []
        if after is not None:
            ptype = LABEL_TO_PROTECT.get(after.get("label"))
            score = float(after.get("top_score") or after.get("score") or 0)
            for name in after.get("current_zones") or []:
                zid = loiter_zone_id(name)
                spec = self.loiter.get(zid) if zid is not None else None
                if spec and ptype in spec[0] and score >= spec[1] and zid not in zones:
                    zones.append(zid)
        zones.sort()
        # A zone whose episode ran out (LOITER_MAX_S) counts again only after the object left it.
        done = self._loiter_done.get(fid, set()) & set(zones)
        if done:
            self._loiter_done[fid] = done
        else:
            self._loiter_done.pop(fid, None)
        zones = [z for z in zones if z not in done]
        ev = self.loiter_event
        st = ev["objects"].get(fid) if ev else None
        if not zones:
            if st is None:
                return []
            ev["ended"].append(ev["objects"].pop(fid))
            return [] if ev["objects"] else [self._loiter_payload("leave", clock)]
        coord = protect_coord(after["box"], self.width, self.height)
        conf = max(1, min(100, int(round(100 * float(after.get("top_score") or after.get("score") or 0)))))
        new_event = ev is None
        if new_event:
            ev = self.loiter_event = {"objects": {}, "ended": [], "reported": set()}
        if st is None:
            st = ev["objects"][fid] = {"type": LABEL_TO_PROTECT[after["label"]], "trackerID": self._next_tracker(),
                                       "firstShownMs": clock["clockWall"], "since": now,
                                       "best": {"coord": coord, "confidence": conf, "clock": dict(clock)}}
            self._frame("loiter", st["trackerID"], coord)  # thumbnail: when it started loitering
        st.update(coord=coord, confidence=conf, zones=zone_ids(after.get("current_zones") or []), loiterZones=zones)
        if new_event:
            return [self._loiter_payload("enter", clock)]
        if any(z not in ev["reported"] for z in zones):
            return [self._loiter_payload("moving", clock)]  # a zone joins: its status is enter
        return []

    def _loiter_payload(self, edge: str, clock: Dict[str, int]) -> Dict[str, Any]:
        ev = self.loiter_event
        status: Dict[str, Any] = {}
        objs = list(ev["objects"].values()) if edge != "leave" else ev["ended"]
        for st in objs:
            for z in st["loiterZones"]:
                lvl = max(st["confidence"], status.get(str(z), {}).get("level", 0))
                state = "leave" if edge == "leave" else ("enter" if z not in ev["reported"] else edge)
                status[str(z)] = {"level": lvl, "status": state}
        if edge != "leave":
            ev["reported"].update(z for st in objs for z in st["loiterZones"])
        p = self._base(edge, clock, list(ev["objects"].values()))
        p["loiterZonesStatus"] = status
        if edge == "leave":
            self._snapshots(p, ev["ended"], "loiter")
            self.loiter_event = None
        return p

    # -- payload parts --------------------------------------------------------------------------------------
    def _frame(self, kind: str, tid: int, coord: List[int]) -> None:
        if self._on_frame is not None:
            try:
                self._on_frame(kind, tid, list(coord))
            except Exception:
                pass

    def _base(self, edge: str, clock: Dict[str, int], live: List[Dict[str, Any]]) -> Dict[str, Any]:
        descriptors = []
        if edge != "leave":
            for st in live:
                d = _descriptor(st["type"], st["trackerID"], st["coord"], st["confidence"], 1, st["firstShownMs"])
                d.update({"zones": list(st.get("zones") or []), "lines": list(st.get("lines") or []),
                          "loiterZones": list(st.get("loiterZones") or [])})
                descriptors.append(d)
        p = dict(clock)
        p.update({
            "descriptors": descriptors,
            "displayTimeoutMSec": DISPLAY_TIMEOUT_MS,
            "edgeType": edge,
            "eventId": self._next_event_id(),
            "objectTypes": sorted({st["type"] for st in live}) if edge != "leave" else [],
            "smartDetectSnapshotFullFoV": "",
            "smartDetectSnapshotFullFoVHeight": 0,
            "smartDetectSnapshotFullFoVWidth": 0,
            "smartDetectSnapshots": [],
        })
        self.sent += 1
        return p

    @staticmethod
    def _snapshots(p: Dict[str, Any], objs: List[Dict[str, Any]], kind: str) -> None:
        """Leave: one snapshot per object (its best moment) under smartdetectsnap_<kind>_ names."""
        attr_key, ids_key = ("line", "lines") if kind == "line" else ("loiter", "loiterZones")
        snaps, attr = [], {}
        for st in objs:
            b, tid = st["best"], st["trackerID"]
            snaps.append({
                "clockBestMonotonic": b["clock"]["clockMonotonic"],
                "clockBestWall": b["clock"]["clockWall"],
                "confidenceLevel": b["confidence"],
                "coord": b["coord"],
                "framingRect": framing_rect(b["coord"]),
                "reVerifyEligible": False,
                "smartDetectSnapshot": f"smartdetectsnap_{kind}_{tid}{b['clock']['clockWall']}.jpg",
                "smartDetectSnapshotHeight": 360,
                "smartDetectSnapshotName": "",
                "smartDetectSnapshotType": st["type"],
                "smartDetectSnapshotWidth": 360,
                "trackerID": tid,
            })
            attr[str(tid)] = {"objectType": st["type"], attr_key: list(st.get(ids_key) or [])}
        first = objs[0]["trackerID"] if objs else 0
        p.update({
            "smartDetectSnapshotFullFoV": f"smartdetectsnap_{kind}_{first:08d}_fullfov.jpg" if objs else "",
            "smartDetectSnapshotFullFoVHeight": 360 if objs else 0,
            "smartDetectSnapshotFullFoVWidth": 640 if objs else 0,
            "smartDetectSnapshots": snaps,
            "trackerIDAttrMap": attr,
        })

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {"lines": sorted(self.lines), "loiterZones": sorted(self.loiter),
                    "lineEvent": self.line_event is not None, "loiterEvent": self.loiter_event is not None,
                    "crossings": self.crossings, "sent": self.sent}
