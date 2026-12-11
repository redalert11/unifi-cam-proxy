"""Warm source readers: start a channel for Protect without waiting for ffmpeg.

A real camera's encoder is always running, so when Protect asks for a stream (opening live view
asks for the Medium channel) it answers within half a second. Starting ffmpeg on request took
2-6 s here (input probing, then waiting for a keyframe), and Protect re-asked meanwhile.

A SourceTap runs one channel's ffmpeg (FLV on stdout) for as long as the camera is connected,
remembers the FLV header, the metadata and codec headers, and every tag since the last video
keyframe (one GOP). A new push connection subscribes and immediately gets header + codec headers
+ that GOP, then the live tags: the same byte stream ffmpeg would have produced, minus the wait.

The reader also watches its video clock. When go2rtc restarts a stream's producer (an exec source
that sent nothing for 15 s, a camera that dropped), it keeps the long-lived reader attached, but
the reader's timestamps jump: go2rtc's FLV output stamps each frame (RTP time - first RTP time
of this reader) / 90 in uint32, and the new producer starts at a new random RTP time. Forward,
the jump passes through ffmpeg -c copy; backward, ffmpeg clamps every frame to the last time
("Non-monotonic DTS"), so the clock stands still. The same happens without a restart once a reader
has run 2^32 / 90 kHz = 13.25 h. Protect's recording of that channel then fell minutes behind
until the container was restarted (Test Camera, 2026-11-30). So a reader whose video time jumps
forward by more than TS_JUMP_MS or stops advancing for TS_STUCK_S restarts: the push sessions
end, as for any reader restart, and the next one starts on a fresh go2rtc consumer at time 0.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import List, Optional, Set

FLV_HEADER_LEN = 13  # 9-byte header + PreviousTagSize0
TAG_HEADER_LEN = 11
GOP_MAX_BYTES = 16 * 1024 * 1024
QUEUE_MAX_TAGS = 4000  # ~2-4 minutes of tags; a subscriber this far behind is dropped
# Video clock checks (see the module doc). Between two frames of a live source the time goes up by
# one frame (<= 1 s); go2rtc drops a silent producer after 5 s (camera) or 15 s (exec), and a new
# producer's random RTP start lands within 30 s of the old clock once in ~1,600 restarts.
TS_JUMP_MS = 30_000
TS_BACK_MS = 1_000  # a jump back that reaches us unclamped
TS_STUCK_S = 5.0  # frames keep coming, their time does not move (ffmpeg clamped a jump back)
_END = None


def tag_time(tag: bytes) -> int:
    """FLV tag timestamp in ms (24 bits + extension byte)."""
    return int.from_bytes(tag[4:7], "big") | (tag[7] << 24)


def is_video_keyframe(tag: bytes) -> bool:
    """AVC keyframe NALU tag (not the sequence header)."""
    return len(tag) > TAG_HEADER_LEN + 1 and tag[0] == 9 and (tag[11] >> 4) == 1 and tag[12] == 1


def is_codec_header(tag: bytes) -> bool:
    """AVC sequence header or AAC sequence header."""
    if len(tag) <= TAG_HEADER_LEN + 1:
        return False
    if tag[0] == 9:
        return (tag[11] & 0x0F) == 7 and tag[12] == 0
    if tag[0] == 8:
        return (tag[11] >> 4) == 10 and tag[12] == 0
    return False


class FlvTagSplitter:
    """Splits an FLV byte stream into the header and whole tags (each with its 4-byte trailer)."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self.header: Optional[bytes] = None

    def feed(self, data: bytes) -> List[bytes]:
        self._buf += data
        tags: List[bytes] = []
        if self.header is None:
            if len(self._buf) < FLV_HEADER_LEN:
                return tags
            if bytes(self._buf[:3]) != b"FLV":
                raise ValueError("not an FLV stream")
            self.header = bytes(self._buf[:FLV_HEADER_LEN])
            del self._buf[:FLV_HEADER_LEN]
        while len(self._buf) >= TAG_HEADER_LEN:
            size = int.from_bytes(self._buf[1:4], "big")
            total = TAG_HEADER_LEN + size + 4
            if len(self._buf) < total:
                break
            tags.append(bytes(self._buf[:total]))
            del self._buf[:total]
        return tags


class SourceTap:
    """One channel's always-on ffmpeg with a one-GOP cache and fan-out to push sessions."""

    def __init__(self, cmd: List[str], log: logging.Logger, name: str, has_audio: bool = False,
                 restart_delay: float = 1.0) -> None:
        self.cmd = list(cmd)
        self.log = log
        self.name = name
        self.has_audio = has_audio
        self.volume = 100  # microphone volume cmd was built with (source_audio.py)
        self.saw_audio = False  # an audio tag came through (also without has_audio: copied source sound)
        self.restart_delay = restart_delay
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._task: Optional[asyncio.Task] = None
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._closed = False
        self._header: Optional[bytes] = None
        self._script: List[bytes] = []
        self._codec: dict = {}
        self._gop: List[bytes] = []
        self._gop_bytes = 0
        self._subs: Set[asyncio.Queue] = set()
        self._primed: Set[asyncio.Queue] = set()  # got header + metadata + codec headers
        self._synced: Set[asyncio.Queue] = set()  # got a keyframe: video may flow
        # Health (read from other threads by health(); plain values only).
        self.last_data_at: Optional[float] = None  # time.monotonic() of the last tag from ffmpeg
        self.last_video_at: Optional[float] = None  # same, of the last video frame (source_watch.py)
        self.reader_starts = 0  # ffmpeg starts; more than 1 means the source reader restarted
        self.clock_restarts = 0  # of those, restarts because the video clock jumped or stood still
        self.last_clock_reason: Optional[str] = None  # why the reader last restarted for its clock
        self._video_ts: Optional[int] = None  # last video frame time (ms) of this reader
        self._video_moved_at = 0.0  # time.monotonic() when it last went up

    # --- lifecycle -------------------------------------------------------------
    def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self._task = asyncio.create_task(self._run())

    @property
    def alive(self) -> bool:
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        return not self._closed and self._task is not None and not self._task.done() and self.loop is current

    @property
    def may_carry_audio(self) -> bool:
        """False only when the stream is known to be video only (a keyframe came, no audio did)."""
        return self.has_audio or self.saw_audio or not self.warm

    @property
    def warm(self) -> bool:
        """True once a keyframe is cached (a subscriber gets a picture immediately)."""
        return bool(self._gop) and is_video_keyframe(self._gop[0])

    def health(self) -> dict:
        """Reader state for the health view. Safe to call from any thread: reads plain attributes
        only, never touches the event loop (alive/warm above need the tap's own loop)."""
        task, gop, last = self._task, self._gop, self.last_data_at
        return {
            "running": not self._closed and task is not None and not task.done(),
            "warm": bool(gop) and is_video_keyframe(gop[0]),
            "lastDataAgo": None if last is None else max(0.0, time.monotonic() - last),
            "hasAudio": bool(self.has_audio),
            "restarts": max(0, self.reader_starts - 1),
            "clockRestarts": self.clock_restarts,
        }

    async def close(self) -> None:
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        await self._stop_proc()
        self._end_subscribers()

    # --- subscribers -----------------------------------------------------------
    def subscribe(self) -> asyncio.Queue:
        """Queue of FLV bytes: header, metadata, codec headers and the cached GOP, then live tags.
        `None` marks the end (source restarted or tap closed)."""
        q: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAX_TAGS)
        self._subs.add(q)
        self._prime(q)
        if q in self._primed and self.warm:
            for tag in self._gop:
                q.put_nowait(tag)
            self._synced.add(q)
        return q

    def _prime(self, q: asyncio.Queue) -> None:
        if q in self._primed or self._header is None:
            return
        q.put_nowait(self._header)
        for tag in self._script:
            q.put_nowait(tag)
        for tag in self._codec.values():
            q.put_nowait(tag)
        self._primed.add(q)

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)
        self._primed.discard(q)
        self._synced.discard(q)

    def _end_subscribers(self) -> None:
        for q in list(self._subs):
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(_END)
        self._subs.clear()
        self._primed.clear()
        self._synced.clear()

    def _publish(self, tag: bytes, keyframe: bool) -> None:
        for q in list(self._subs):
            self._prime(q)  # subscribed before the header existed
            if q not in self._synced:
                if tag[0] == 9 and not keyframe:
                    continue  # wait for a keyframe before sending video
                if keyframe:
                    self._synced.add(q)
            try:
                q.put_nowait(tag)
            except asyncio.QueueFull:
                self.log.warning("source %s: push session fell behind; dropping it", self.name)
                self.unsubscribe(q)
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
                q.put_nowait(_END)

    # --- reading ---------------------------------------------------------------
    def check_clock(self, tag: bytes, now: float) -> Optional[str]:
        """Why this video frame's time can't follow the previous one (see the module doc), or None."""
        if tag[0] != 9 or is_codec_header(tag) or len(tag) <= TAG_HEADER_LEN + 1:
            return None
        ts, last = tag_time(tag), self._video_ts
        if last is None or ts > last:
            if last is not None and ts - last > TS_JUMP_MS:
                return f"video time jumped from {last} to {ts} ms"
            self._video_ts, self._video_moved_at = ts, now
            return None
        if last - ts > TS_BACK_MS:
            return f"video time went back from {last} to {ts} ms"
        if now - self._video_moved_at > TS_STUCK_S:
            return f"video time stuck at {last} ms for {now - self._video_moved_at:.0f} s"
        return None

    def _on_tag(self, tag: bytes) -> Optional[str]:
        """Cache and publish one tag. Returns a reason when the reader must restart (the tag is
        then not published)."""
        now = time.monotonic()
        self.last_data_at = now
        if tag[0] == 9 and len(tag) > TAG_HEADER_LEN + 1 and not is_codec_header(tag):
            self.last_video_at = now
        if tag[0] == 8:
            self.saw_audio = True
        reason = self.check_clock(tag, now)
        if reason:
            return reason
        if tag[0] == 18 and not self._gop:
            self._script.append(tag)
            self._script = self._script[-2:]
            return
        if is_codec_header(tag):
            self._codec[tag[0]] = tag
            for q in list(self._subs):
                if q in self._primed:  # new or changed SPS/PPS/AAC config reaches running sessions
                    with contextlib.suppress(asyncio.QueueFull):
                        q.put_nowait(tag)
                else:
                    self._prime(q)
            return
        keyframe = is_video_keyframe(tag)
        if keyframe:
            self._gop = [tag]
            self._gop_bytes = len(tag)
        elif self._gop:
            self._gop.append(tag)
            self._gop_bytes += len(tag)
            if self._gop_bytes > GOP_MAX_BYTES:
                self._gop, self._gop_bytes = [], 0
        self._publish(tag, keyframe)
        return None

    async def _run(self) -> None:
        while not self._closed:
            splitter = FlvTagSplitter()
            self._header, self._script, self._codec = None, [], {}
            self._gop, self._gop_bytes = [], 0
            self._video_ts = None
            clock_reason: Optional[str] = None
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    *self.cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
                self.reader_starts += 1
                self.log.info("source %s: reader started%s", self.name, " (with audio)" if self.has_audio else "")
                assert self._proc.stdout is not None
                while True:
                    chunk = await self._proc.stdout.read(64 * 1024)
                    if not chunk:
                        break
                    for tag in splitter.feed(chunk):
                        if self._header is None:
                            self._header = splitter.header
                        clock_reason = self._on_tag(tag)
                        if clock_reason:
                            break
                    if clock_reason:
                        break
                    if self._header is None and splitter.header is not None:
                        self._header = splitter.header
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log.warning("source %s: reader error: %s", self.name, exc)
            finally:
                await self._stop_proc()
            if self._closed:
                break
            # Sessions on the old stream end; Protect reconnects and gets the new one.
            if clock_reason:
                self.clock_restarts += 1
                self.last_clock_reason = clock_reason
                self.log.warning("source %s: %s; restarting the reader", self.name, clock_reason)
            self._end_subscribers()
            self.log.warning("source %s: reader ended; restarting in %.0fs", self.name, self.restart_delay)
            await asyncio.sleep(self.restart_delay)

    async def _stop_proc(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except (asyncio.TimeoutError, Exception):
                with contextlib.suppress(Exception):
                    proc.kill()
