"""Simulated motion: builds the EventSmartMotion messages a real camera sends.

Protect 7.x: the camera control websocket on port 7442 ends at the
Device Server (DS), which handles motion itself.

Format taken from real G4 Dome payloads (firmware 5.5.51) that DS logged
(see docs/simulation.md):

  start    eventId = counter+1, levels {"1": 0-100}
  unknown  every ~2 s while active, eventId = 2**64-1, levels {"1": current}
  stop     eventId = counter+1 again, no "levels", snapshot/heatmap file names

The older EventAnalytics message is ignored by DS on 7.3.74 (verified: nothing in
its log, no event in Protect), so it is not used.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, Optional

FUNCTION_NAME = "EventSmartMotion"
UPDATE_EVENT_ID = 2**64 - 1  # what real cameras put in the periodic "unknown" updates
UPDATE_INTERVAL_S = 2.0
DEFAULT_LEVEL = 100
ZONE_KEY = "1"


class MotionStateError(RuntimeError):
    """Requested edge does not fit the current state (e.g. stop while idle)."""


class MotionSimulator:
    """Tracks one camera's simulated motion and builds its payloads.

    Use ``payload_for(edge)`` to build, send it, then ``commit(edge, payload)``; a
    failed send leaves the state unchanged. Edges: "start", "update", "stop".
    """

    def __init__(
        self,
        wall_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        monotonic_ms: Callable[[], int] = lambda: int(time.monotonic() * 1000),
    ) -> None:
        self._wall_ms = wall_ms
        self._monotonic_ms = monotonic_ms
        self._t0 = monotonic_ms()
        self._lock = threading.Lock()
        self.event_id = 0  # counter; real cameras bump it on start and on stop
        self.active = False
        self.level = DEFAULT_LEVEL
        self.started_at_ms: Optional[int] = None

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

    def _uptime_ms(self) -> int:
        return self._camera_clock_ms()

    def _base(self, edge: str, event_id: int) -> Dict[str, Any]:
        up = self._uptime_ms()
        return {
            "clockBestMonotonic": 0,
            "clockBestWall": 0,
            "clockMonotonic": up,
            "clockStream": up,
            "clockStreamRate": 1000,
            "clockWall": self._wall_ms(),
            "edgeType": edge,
            "eventId": event_id,
            "eventType": "motion",
            "motionHeatmap": "",
            "motionHeatmapHeight": 0,
            "motionHeatmapWidth": 0,
            "motionRawHeatmapNPZ": "",
            "motionSnapshot": "",
            "motionSnapshotFullFoV": "",
            "motionSnapshotFullFoVHeight": 0,
            "motionSnapshotFullFoVWidth": 0,
            "motionSnapshotHeight": 0,
            "motionSnapshotWidth": 0,
        }

    def payload_for(self, edge: str, level: Optional[int] = None) -> Dict[str, Any]:
        with self._lock:
            if level is not None and not 0 <= int(level) <= 100:
                raise ValueError("level must be 0-100")
            if edge == "start":
                if self.active:
                    raise MotionStateError(f"motion event {self.event_id} already active")
                p = self._base("start", self.event_id + 1)
                p["levels"] = {ZONE_KEY: DEFAULT_LEVEL if level is None else int(level)}
            elif edge == "update":
                if not self.active:
                    raise MotionStateError("no active motion event to update")
                p = self._base("unknown", UPDATE_EVENT_ID)
                p["levels"] = {ZONE_KEY: self.level if level is None else int(level)}
            elif edge == "stop":
                if not self.active:
                    raise MotionStateError("no active motion event to stop")
                p = self._base("stop", self.event_id + 1)
            else:
                raise ValueError(f"edge must be 'start', 'update' or 'stop', got {edge!r}")
            return p

    def commit(self, edge: str, payload: Dict[str, Any]) -> None:
        with self._lock:
            if edge == "start":
                self.event_id = int(payload["eventId"])
                self.active = True
                self.level = int(payload["levels"][ZONE_KEY])
                self.started_at_ms = int(payload["clockWall"])
            elif edge == "update":
                self.level = int(payload["levels"][ZONE_KEY])
            else:
                self.event_id = int(payload["eventId"])
                self.active = False
                self.started_at_ms = None

    def reset(self) -> None:
        """Forget an active event (e.g. the connection dropped mid-event)."""
        with self._lock:
            self.active = False
            self.started_at_ms = None

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "active": self.active,
                "eventId": self.event_id,
                "level": self.level,
                "startedAtMs": self.started_at_ms,
            }
