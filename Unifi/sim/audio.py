"""Simulated audio detections: builds the EventSmartAudio messages a real camera sends.

Unlike motion and smart detections, Protect 7.x handles EventSmartAudio in its main application
(not the Device Server). The format Protect 7.3.74 accepts:

  clockMonotonic, clockStream, clockStreamRate, clockWall, eventId   numbers
  leveldB, levels                                                     numbers
  loudNoise, soundLoss                                                strings
  alrmSmoke, alrmCmonx, alrmSiren, alrmBabyCry, alrmSpeak, alrmBark,
  alrmBurglar, alrmCarHorn, alrmGlassBreak                            "enter"|"moving"|"leave"|"none"

Protect starts an audio event on a message with any type not "none", adds
every type that is "enter" to the event, and ends it when every type is "leave" or "none". It also
skips the event while the camera's recording has not started or recording mode is "never".
No real camera payloads were available (the cameras here have audio detection off).
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, Optional

FUNCTION_NAME = "EventSmartAudio"
UPDATE_INTERVAL_S = 1.0
AUDIO_TYPES = (
    "alrmSmoke",
    "alrmCmonx",
    "alrmSiren",
    "alrmBabyCry",
    "alrmSpeak",
    "alrmBark",
    "alrmBurglar",
    "alrmCarHorn",
    "alrmGlassBreak",
)
DEFAULT_LEVEL_DB = 78
DEFAULT_LEVEL = 80
QUIET_LEVEL_DB = 30


def audio_payload(clock: Dict[str, int], event_id: int, states: Dict[str, str], level: int = DEFAULT_LEVEL) -> Dict[str, Any]:
    """One EventSmartAudio payload: the camera clock, the eventId and each audio type's state
    ("enter" | "moving" | "leave"; types not in `states` are "none"). Also used for Frigate's real
    audio detections (Unifi/frigate_events.py)."""
    heard = any(a in ("enter", "moving") for a in states.values())
    p: Dict[str, Any] = dict(clock)
    p.update({
        "eventId": event_id,
        "leveldB": DEFAULT_LEVEL_DB if heard else QUIET_LEVEL_DB,
        "levels": level if heard else 0,
        "loudNoise": "none",
        "soundLoss": "none",
    })
    for t in AUDIO_TYPES:
        p[t] = states.get(t, "none")
    return p


class AudioStateError(RuntimeError):
    """A simulated audio detection is already running (or none is)."""


class AudioSimulator:
    """Builds the messages of one simulated audio detection at a time."""

    def __init__(
        self,
        wall_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        monotonic_ms: Callable[[], int] = lambda: int(time.monotonic() * 1000),
    ) -> None:
        self._wall_ms = wall_ms
        self._monotonic_ms = monotonic_ms
        self._t0 = monotonic_ms()
        self._lock = threading.Lock()
        self._id_lock = threading.Lock()
        self.event_id = 0
        self.active: Optional[str] = None
        self.last: Optional[Dict[str, Any]] = None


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

    # One eventId counter and one clock per camera, shared with Frigate's audio detections.
    def _next_event_id(self) -> int:
        with self._id_lock:
            self.event_id += 1
            return self.event_id

    def _clock(self) -> Dict[str, int]:
        up = self._camera_clock_ms()
        return {"clockMonotonic": up, "clockStream": up, "clockStreamRate": 1000, "clockWall": self._wall_ms()}

    def _payload(self, audio_type: str, action: str, level: int) -> Dict[str, Any]:
        event_id = self._next_event_id()
        return audio_payload(self._clock(), event_id, {audio_type: action}, level)

    def enter(self, audio_type: str, level: int = DEFAULT_LEVEL) -> Dict[str, Any]:
        if audio_type not in AUDIO_TYPES:
            raise ValueError(f"type must be one of {', '.join(AUDIO_TYPES)}")
        if not 1 <= int(level) <= 100:
            raise ValueError("level must be 1-100")
        with self._lock:
            if self.active is not None:
                raise AudioStateError(f"audio detection {self.active} already running")
            self.active = audio_type
            self._level = int(level)
            return self._payload(audio_type, "enter", self._level)

    def moving(self) -> Dict[str, Any]:
        with self._lock:
            if self.active is None:
                raise AudioStateError("no simulated audio detection running")
            return self._payload(self.active, "moving", self._level)

    def leave(self) -> Dict[str, Any]:
        with self._lock:
            if self.active is None:
                raise AudioStateError("no simulated audio detection running")
            p = self._payload(self.active, "leave", 0)
            self.last = {"type": self.active, "endedAtMs": p["clockWall"]}
            self.active = None
            return p

    def reset(self) -> None:
        with self._lock:
            self.active = None

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {"active": self.active, "eventId": self.event_id, "last": self.last}
