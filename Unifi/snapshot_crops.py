"""Smart-detect thumbnails cut around the object, from a frame of the detection's best moment.

After an EventSmartDetect `leave`, Protect asks the camera (GetRequest) for each object's
`smartDetectZoneSnapshot` (360x360) and the event's `smartDetectZoneSnapshotFullFoV` (640x360), by
the file names the camera put in the leave payload (`smartDetectSnapshots[].smartDetectSnapshot`,
`smartDetectSnapshotFullFoV`). A real camera crops its stored best frame to the object's
`framingRect` (0..1000 [x, y, w, h], a 9:16 rectangle in those units: square in pixels on a 16:9
frame).

For Frigate detections the Bridge does the same (Web/frigate_bridge.py): whenever an object's best
score improves, it grabs Frigate's current detect frame (`/api/<camera>/latest.jpg`, the frame the
box belongs to, a few ms) together with the box at that moment; at `leave` it files each object's
frame under the snapshot name Protect will ask for. The camera's GetRequest handler
(Unifi/wss_manager.py) looks the name up here and falls back to a centre crop of the live frame
when nothing is filed (simulated events, a failed grab).

Line and loiter events (Unifi/frigate_lines.py) file the same way, with the frame of the crossing or of
the start of loitering, kept under (kind, trackerID) so they never take a zone event's frame.

One store per camera (by MAC). Frames are grabbed off the camera's event loop; lookups are a
dict read, the crop itself runs in a worker thread.
"""
from __future__ import annotations

import io
import re
import threading
import time
from collections import OrderedDict
from typing import Dict, Hashable, List, Optional, Tuple

from PIL import Image

FILE_TTL_S = 300.0  # Protect asks within seconds of the leave (seen: 0-20 s)
FRAME_TTL_S = 900.0  # a tracked object's best frame while its event runs
MAX_FILES = 64
MAX_FRAMES = 64


def framing_rect(coord: List[int]) -> List[int]:
    """Protect's framingRect for an object box (both 0..1000 [x, y, w, h]): 2.15 x the box height,
    9:16 in 0..1000 units, centred on the box and kept inside the frame (as Unifi/sim/smart_detect.py
    and real G4 payloads)."""
    x, y, w, h = (int(v) for v in coord[:4])
    frame_h = min(1000, int(h * 2.15))
    frame_w = min(1000, frame_h * 9 // 16)
    fx = max(0, min(1000 - frame_w, x + w // 2 - frame_w // 2))
    fy = max(0, min(1000 - frame_h, y + h // 2 - frame_h // 2))
    return [fx, fy, frame_w, frame_h]


def crop_box(rect: Optional[List[int]], src_w: int, src_h: int, out_w: int, out_h: int) -> Tuple[int, int, int, int]:
    """Pixel box (left, top, right, bottom) in a src_w x src_h frame for an out_w x out_h thumbnail.

    rect is 0..1000 [x, y, w, h] (None: the whole frame). The box is centred on rect, covers it, has
    the thumbnail's aspect ratio and lies inside the frame (shifted, or shrunk if the frame is too
    small in one direction)."""
    aspect = out_w / out_h
    if rect is None:
        cx, cy, rw, rh = src_w / 2, src_h / 2, float(src_w), float(src_h)
    else:
        x, y, w, h = (float(v) for v in rect[:4])
        rw, rh = max(1.0, w * src_w / 1000), max(1.0, h * src_h / 1000)
        cx, cy = (x + w / 2) * src_w / 1000, (y + h / 2) * src_h / 1000
    if rw / rh < aspect:
        rw = rh * aspect
    else:
        rh = rw / aspect
    scale = min(1.0, src_w / rw, src_h / rh)
    rw, rh = rw * scale, rh * scale
    left = min(max(0.0, cx - rw / 2), src_w - rw)
    top = min(max(0.0, cy - rh / 2), src_h - rh)
    return int(round(left)), int(round(top)), int(round(left + rw)), int(round(top + rh))


def crop_jpeg(jpeg: bytes, rect: Optional[List[int]], out_w: int, out_h: int, quality: int = 90) -> bytes:
    with Image.open(io.BytesIO(jpeg)) as img:
        img = img.convert("RGB")
        box = crop_box(rect, img.size[0], img.size[1], out_w, out_h)
        out = io.BytesIO()
        img.crop(box).resize((out_w, out_h), Image.LANCZOS).save(out, format="JPEG", quality=quality)
        return out.getvalue()


class SnapshotCrops:
    """Best-moment frames of one camera's tracked objects, and the snapshot files Protect may ask for."""

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        # trackerID (zone events) or (kind, trackerID) (line / loiter events) -> (t, jpeg, coord)
        self._frames: "OrderedDict[Hashable, Tuple[float, bytes, List[int]]]" = OrderedDict()
        self._files: "OrderedDict[str, Tuple[float, bytes, Optional[List[int]]]]" = OrderedDict()  # name -> (t, jpeg, rect)

    @staticmethod
    def _key(tracker_id: int, kind: Optional[str] = None) -> Hashable:
        return int(tracker_id) if kind is None else (kind, int(tracker_id))

    def put_frame(self, tracker_id: int, jpeg: bytes, coord: List[int], kind: Optional[str] = None) -> None:
        """The frame grabbed for an object when its best score improved (kind "line" / "loiter": at the
        crossing / when loitering started), with its box then."""
        key = self._key(tracker_id, kind)
        with self._lock:
            self._frames[key] = (self._clock(), jpeg, list(coord))
            self._frames.move_to_end(key)
            self._prune()

    def reset_frames(self) -> None:
        """Tracker IDs start again (new translator): forget the frames of the old ones."""
        with self._lock:
            self._frames.clear()

    def has_frame(self, tracker_id: int, kind: Optional[str] = None) -> bool:
        with self._lock:
            return self._key(tracker_id, kind) in self._frames

    def file_leave(self, snapshots: List[Dict], fullfov: str = "", fullfov_tracker: Optional[int] = None,
                   kind: Optional[str] = None) -> int:
        """At `leave`: file each object's frame under its snapshot name (crop around the box it had in
        that frame), and the event's full view under the FullFoV name. Returns how many were filed."""
        filed = 0
        with self._lock:
            now = self._clock()
            for snap in snapshots:
                name, tid = snap.get("smartDetectSnapshot"), snap.get("trackerID")
                frame = self._frames.pop(self._key(tid, kind), None) if tid is not None else None
                if not name or frame is None:
                    continue
                self._files[name] = (now, frame[1], framing_rect(frame[2]))
                self._files.move_to_end(name)
                if fullfov and fullfov_tracker is not None and int(tid) == int(fullfov_tracker):
                    self._files[fullfov] = (now, frame[1], None)
                    self._files.move_to_end(fullfov)
                    filed += 1
                filed += 1
            self._prune()
        return filed

    def file_frame(self, name: str, jpeg: bytes, rect: Optional[List[int]] = None) -> None:
        """File one frame directly under a snapshot name (rect: crop, None: full view). Used for
        package detections, whose frame is the detector's own look (Unifi/package_check.py)."""
        with self._lock:
            self._files[name] = (self._clock(), jpeg, list(rect) if rect else None)
            self._files.move_to_end(name)
            self._prune()

    def lookup(self, filename: str) -> Optional[Tuple[bytes, Optional[List[int]]]]:
        """(frame, crop rect or None for the full view) filed under the name, if still fresh."""
        if not filename:
            return None
        with self._lock:
            self._prune()
            hit = self._files.get(filename)
            return (hit[1], hit[2]) if hit else None

    def render(self, filename: str, out_w: int, out_h: int) -> Optional[bytes]:
        """The thumbnail Protect asked for by name, or None (not filed here)."""
        hit = self.lookup(filename)
        if hit is None:
            return None
        return crop_jpeg(hit[0], hit[1], out_w, out_h)

    def _prune(self) -> None:
        now = self._clock()
        for store, ttl, cap in ((self._files, FILE_TTL_S, MAX_FILES), (self._frames, FRAME_TTL_S, MAX_FRAMES)):
            while store and (len(store) > cap or now - next(iter(store.values()))[0] > ttl):
                store.popitem(last=False)


_registry: Dict[str, SnapshotCrops] = {}
_registry_lock = threading.Lock()


def mac_key(mac: str) -> str:
    return re.sub(r"[^0-9A-Fa-f]", "", str(mac or "")).upper()


def for_camera(mac: str) -> SnapshotCrops:
    """The camera's store, created on first use (Frigate side)."""
    key = mac_key(mac)
    with _registry_lock:
        store = _registry.get(key)
        if store is None:
            store = _registry[key] = SnapshotCrops()
        return store


def find(mac: str) -> Optional[SnapshotCrops]:
    """The camera's store if Frigate filed anything for it (GetRequest side)."""
    with _registry_lock:
        return _registry.get(mac_key(mac))
