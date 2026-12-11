"""Is the camera behind this Bridge camera still there? (docs/source-health.md)

The controller connection to Protect doesn't need the video source, so a camera that lost power
stayed "connected" in Protect, showing its last picture. One SourceWatch per started camera reads
the High source, independently of Protect. After SOURCE_GONE_AFTER_S without video the source is
gone: WssManager closes the connection and connects again when video arrives.

Video data means video packets from either
- the connection's own High reader (SourceTap), while it delivers, or
- else the watch's own reader (SourceReader), so the check never depends on Protect.

Taking a healthy camera off Protect stops its recording. So whenever the check can't tell (no
source configured, ffmpeg can't be started, the check raises or stops running), the camera counts
as online.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set

from Unifi.drivers.source_audio import go2rtc_rtsp_url

SOURCE_GONE_AFTER_S = 30.0  # no video from the High source for this long, while reading it: gone
RETRY_S = 10.0              # while no video arrives, a new read attempt at least this often
RETRY_AFTER_END_S = 2.0     # after an attempt ended on its own (refused, end of stream)
ATTEMPT_S = 20.0            # one attempt waits this long for video (slow starts, long keyframe gaps)
TAP_FRESH_S = 5.0           # the connection's High reader delivered this recently: no second reader
ADOPTION_GRACE_S = 120.0    # after Protect (re)adopts, adoption must not depend on the source
STEP_S = 0.5
STEP_STALE_S = 10.0         # a check that has not run for this long can't tell

WAITING = "waiting"  # started, no video yet (an adopted camera does not connect)
ONLINE = "online"
GONE = "gone"


def probe_cmd(url: str, attempt: int = 0) -> List[str]:
    """ffmpeg that prints one line per video packet of `url` (framecrc: any codec, nothing decoded).

    Attempts alternate between the two ways the stream driver reads a source (the URL as it is, and
    RTSP over TCP): video through either one counts."""
    inputs = [(url, [])]
    rtsp = go2rtc_rtsp_url(url)
    if rtsp:
        inputs.append((rtsp.split("?")[0] + "?video", ["-rtsp_transport", "tcp"]))
    elif url.lower().startswith(("rtsp://", "rtsps://")):
        inputs.append((url, ["-rtsp_transport", "tcp"]))
    source, options = inputs[attempt % len(inputs)]
    return ["ffmpeg", "-nostdin", "-loglevel", "error", *options, "-analyzeduration", "2000000",
            "-i", source, "-map", "0:v:0", "-c", "copy", "-flush_packets", "1", "-f", "framecrc", "-"]


class SourceReader:
    """The watch's own reading of the High source. Lives on the watch's event loop."""

    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 command: Callable[[str, int], List[str]] = probe_cmd) -> None:
        self.clock = clock
        self.command = command
        self.last_video_at: Optional[float] = None
        self.error: Optional[str] = None  # why no reader could be started (the check can't tell)
        self._url: Optional[str] = None
        self._attempts: Set[asyncio.Task] = set()
        self._started_at: Optional[float] = None
        self._count = 0

    async def poll(self, url: str) -> None:
        """Keep reading `url`; call it every STEP_S. Never waits for the source."""
        if url != self._url:
            await self.close()
            self._url, self.last_video_at, self._started_at = url, None, None
        self._attempts = {t for t in self._attempts if not t.done()}
        now = self.clock()
        if self._attempts and self.last_video_at is not None and now - self.last_video_at < RETRY_S:
            return  # one of them delivers
        wait = RETRY_S if self._attempts else RETRY_AFTER_END_S
        if self._started_at is not None and now - self._started_at < wait:
            return
        self._started_at = now
        self._attempts.add(asyncio.create_task(self._attempt(self.command(url, self._count))))
        self._count += 1

    async def close(self) -> None:
        attempts, self._attempts = self._attempts, set()
        for task in attempts:
            task.cancel()
        if attempts:
            await asyncio.gather(*attempts, return_exceptions=True)
        self._started_at = None

    async def _attempt(self, cmd: List[str]) -> None:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        except Exception as exc:
            self.error = f"could not start ffmpeg: {type(exc).__name__}"  # no command: it holds the URL
            return
        self.error = None
        delivered = ended = False
        loop = asyncio.get_running_loop()

        def kill() -> None:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()

        try:
            while True:
                # A timer, not wait_for: on Python 3.11 wait_for can swallow the cancel from close()
                # when a line arrives at the same moment, which a delivering reader does all the time.
                timer = loop.call_later(ATTEMPT_S, kill)
                try:
                    line = await proc.stdout.readline()
                finally:
                    timer.cancel()
                if not line:
                    ended = True
                    return
                if not line[:1].isdigit():  # "#..." header lines
                    continue
                self.last_video_at = self.clock()
                if not delivered:
                    delivered = True
                    for other in self._attempts:
                        if other is not asyncio.current_task():
                            other.cancel()
        finally:
            # An ffmpeg that ended by itself is only waited for: kill() would reap it behind
            # asyncio's back ("Unknown child process" in the log at every retry).
            if not ended:
                kill()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except Exception:
                kill()


def _token(settings: Any) -> str:
    for key in ("management.token", "mgmt.token"):
        value = settings.get(key)
        if value:
            return str(value)
    return ""


class SourceWatch:
    """One camera's source state, updated by step() on the watch's own thread.

    status(), may_connect(), must_disconnect(), gone and waiting are safe from other threads."""

    def __init__(self, settings: Any, driver: Any, log: logging.Logger, reader: Any = None,
                 clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time) -> None:
        self.settings = settings
        self.driver = driver
        self.log = log
        self.clock = clock
        self.wall = wall
        self.reader = reader if reader is not None else SourceReader(clock)
        self._state = WAITING
        self._since: Optional[float] = None       # unix time the video stopped (GONE only)
        self._url: Optional[str] = None
        self._reading_since: Optional[float] = None
        self._video_at: Optional[float] = None    # newest video data seen
        self._stepped_at = clock()
        self._cant_tell_why: Optional[str] = None
        self._token = self._read_token()
        self._grace_until: Optional[float] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # --- what the rest of the Bridge asks ---------------------------------------
    @property
    def gone(self) -> bool:
        return self._state == GONE

    @property
    def waiting(self) -> bool:
        """The connection is held back because no video has arrived yet."""
        return self._state == WAITING and self._rule_applies()

    def status(self) -> Dict[str, Any]:
        since = self._since
        if self._state != GONE or since is None:
            return {"online": True, "since": None}
        return {"online": False, "since": int(since)}

    def may_connect(self) -> bool:
        return self._state == ONLINE or not self._rule_applies()

    def must_disconnect(self) -> bool:
        return self._state == GONE and self._rule_applies()

    def _read_token(self) -> str:
        try:
            return _token(self.settings)
        except Exception:
            return ""

    def _rule_applies(self) -> bool:
        """Only adopted cameras are ever kept from Protect, and only while the check is running."""
        now = self.clock()
        token = self._read_token()
        if token != self._token:
            self._grace_until = now + ADOPTION_GRACE_S  # first: other threads ask too
            self._token = token
        if not token or (self._grace_until is not None and now < self._grace_until):
            return False
        return now - self._stepped_at <= STEP_STALE_S

    # --- the check --------------------------------------------------------------
    async def step(self) -> None:
        """One check. Raising is allowed: the caller then treats it as "can't tell"."""
        now = self.clock()
        if now - self._stepped_at > STEP_STALE_S:
            self._reading_since = None  # nobody was looking: the SOURCE_GONE_AFTER_S start again
        self._stepped_at = now

        url = self.driver.get_stream_url("video1", quiet=True)
        if not url:
            await self.reader.close()
            self.cant_tell("no video source configured")
            return
        if url != self._url:
            self._url, self._reading_since, self._video_at = url, None, None

        tap_at = self.driver.last_video_at("video1")
        if tap_at is not None and now - tap_at < TAP_FRESH_S:
            await self.reader.close()
            seen = [tap_at]
        else:
            await self.reader.poll(url)
            if self.reader.error:
                self.cant_tell(self.reader.error)
                return
            seen = [t for t in (tap_at, self.reader.last_video_at) if t is not None]
        self._cant_tell_why = None
        if self._reading_since is None:
            self._reading_since = now

        newest = max(seen, default=None)
        if newest is not None and (self._video_at is None or newest > self._video_at):
            self._video_at = newest
            self._video_back()
        silent_from = max(self._reading_since, self._video_at or self._reading_since)
        if self._state != GONE and now - silent_from >= SOURCE_GONE_AFTER_S:
            self._video_gone(now - silent_from)

    def _video_back(self) -> None:
        if self._state == GONE:
            away = max(0.0, self.wall() - (self._since or self.wall()))
            self.log.info("SOURCE: the camera's video is back after %.0f s", away)
        self._state, self._since = ONLINE, None

    def _video_gone(self, silent_for: float) -> None:
        self._since = self.wall() - silent_for
        self._state = GONE
        self.log.warning(
            "SOURCE: the camera is not answering (no video for %.0f s); %s", silent_for,
            "disconnected from Protect until the video is back" if self._rule_applies()
            else "not adopted yet or just adopted, so the connection stays")
        drop = getattr(self.driver, "drop_snapshot", None)
        if drop is not None:
            drop()

    def cant_tell(self, why: str) -> None:
        if why != self._cant_tell_why:
            self._cant_tell_why = why
            self.log.warning("SOURCE: can't check the camera's video (%s); it counts as online", why)
        self._state, self._since, self._reading_since = ONLINE, None, None

    async def safe_step(self) -> None:
        try:
            await self.step()
        except Exception as exc:
            self.cant_tell(f"the check failed: {type(exc).__name__}: {exc}")

    # --- thread -----------------------------------------------------------------
    def start(self) -> None:
        self._stop.clear()
        self._stepped_at = self.clock()
        self._thread = threading.Thread(target=self._main, daemon=True, name="SourceWatch")
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def _main(self) -> None:
        try:
            asyncio.run(self.run())
        except Exception as exc:
            self.cant_tell(f"the watch stopped: {type(exc).__name__}: {exc}")

    async def run(self) -> None:
        try:
            while not self._stop.is_set():
                await self.safe_step()
                await asyncio.sleep(STEP_S)
        finally:
            await self.reader.close()
