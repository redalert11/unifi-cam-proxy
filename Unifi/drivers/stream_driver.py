from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import ssl
import struct
import sys
import time
from collections import deque
from typing import Any, Dict, Optional, Tuple

from Unifi.drivers.flv_extended import ExtendedFlvRewriter
from Unifi.drivers.source_audio import (
    FULL_VOLUME, OggPacketReader, av_cmd, copy_cmd, gain_args, go2rtc_rtsp_url, has_audio, mic_volume, opus_cmd,
)
from Unifi.drivers.source_tap import SourceTap
from urllib.parse import parse_qs, urlparse

# 11-byte prefix older Protect versions expected before the FLV header on port 7550.
# Protect 7.x rejects it ("InboundLiveFLVProtocol ... Invalid liveFLV header"); real 7.x-era
# G4 Domes start the stream directly with "FLV\x01". Off by default; setting
# stream.upflvPrefix=true (or STREAM_UPFLV_PREFIX=1) turns it back on for older NVRs.
UPFLV_PREFIX = bytes.fromhex("de1916154717de19167550")
OPEN_HISTORY = 200  # forwarder starts remembered per channel for the health view


def _truthy(value: Any) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")
_TELEMETRY_SENTINEL = bytes.fromhex("00015f90000000000000000000319a83")
_REFERENCE_ONMPMA = {
    "cs": {"cur": 10000000.0, "max": 10000000.0, "min": 32000.0},
    "m": {"cur": 3062500.0, "max": 10000000.0, "min": 2000000.0},
    "r": 0.0,
    "sp": {"cur": 10000000.0, "max": 10000000.0, "min": 0.0},
    "t": 3062500.0,
}


def push_target(url: Any) -> Optional[Tuple[str, int, bool, str]]:
    """Protect's push destination (avSerializer.destinations[0]) as (host, port, encrypted,
    display form "tcp|tls://host:port/path?query"); None when it has no host or port."""
    try:
        u = urlparse(str(url))
        host, port = u.hostname, u.port
    except ValueError:
        return None
    if not host or not port:
        return None
    encrypted = parse_qs(u.query).get("encrypted", ["false"])[0].lower() == "true"
    suffix = (u.path or "") + (f"?{u.query}" if u.query else "")
    return host, port, encrypted, f"{'tls' if encrypted else 'tcp'}://{host}:{port}{suffix}"


def _coerce_cfg(cfg: Any) -> Dict[str, Any]:
    if isinstance(cfg, (bytes, bytearray)):
        try:
            cfg = cfg.decode("utf-8", "ignore")
        except Exception:
            return {}
    if isinstance(cfg, str):
        try:
            return json.loads(cfg)
        except Exception:
            return {}
    return cfg if isinstance(cfg, dict) else {}


def _copy_dict(value: Any) -> Dict[str, Any]:
    """Copy of a dict another thread may be changing (retries if it changed size meanwhile)."""
    if not isinstance(value, dict):
        return {}
    for _ in range(5):
        try:
            return dict(value)
        except RuntimeError:
            continue
    return {}


class StreamDriver:
    def __init__(self, settings: Dict[str, Any], log) -> None:
        self.settings = settings
        self.log = log
        self._push_sessions: Dict[str, Dict[str, Any]] = {}
        # Warm source readers per channel (see Unifi/drivers/source_tap.py).
        self._taps: Dict[str, SourceTap] = {}
        self._tap_locks: Dict[str, asyncio.Lock] = {}
        self._tap_loop: Optional[asyncio.AbstractEventLoop] = None
        self._warm_tasks: set = set()
        self._apply_lock: Optional[asyncio.Lock] = None  # per connection loop; see apply_video_settings
        self._snapshot_task: Optional[asyncio.Task] = None
        self._snapshot_proc: Optional[asyncio.subprocess.Process] = None
        self._snapshot_url: Optional[str] = None
        self._snapshot_latest: Optional[bytes] = None
        self._snapshot_latest_ts: float = 0.0
        self._snapshot_lock: Optional[asyncio.Lock] = None
        self._snapshot_frame_event: Optional[asyncio.Event] = None
        self._snapshot_stop_event: Optional[asyncio.Event] = None
        self._clock_sync_stream_base = time.monotonic()
        self._clock_sync_wall_base = time.time() * 1000.0
        self.source_watch = None  # SourceWatch of the running camera (Unifi/drivers/source_watch.py)

    async def _ensure_snapshot_state(self) -> None:
        if self._snapshot_lock is None:
            self._snapshot_lock = asyncio.Lock()
        if self._snapshot_frame_event is None:
            self._snapshot_frame_event = asyncio.Event()

    async def ensure_ingest(self, force: bool = False) -> bool:
        await self._ensure_snapshot_state()
        stream_url = self._get_stream_url(None)
        if not stream_url:
            self.log.debug("Stream ingest not started: no stream URL")
            return False
        if not shutil.which("ffmpeg"):
            self.log.error("ffmpeg not found in PATH; cannot start ingest")
            return False

        async with self._snapshot_lock:
            needs_restart = (
                force
                or self._snapshot_task is None
                or self._snapshot_task.done()
                or self._snapshot_url != stream_url
            )
            if not needs_restart:
                return True
            await self._stop_ingest_locked()
            self._snapshot_url = stream_url
            self._snapshot_stop_event = asyncio.Event()
            self._snapshot_task = asyncio.create_task(self._snapshot_worker(stream_url, self._snapshot_stop_event))
            self.log.info("Snapshot ingest started for %s", stream_url)
            return True

    async def stop_ingest(self) -> None:
        await self._ensure_snapshot_state()
        async with self._snapshot_lock:
            await self._stop_ingest_locked()

    async def _stop_ingest_locked(self) -> None:
        if self._snapshot_stop_event is not None:
            self._snapshot_stop_event.set()
        task = self._snapshot_task
        self._snapshot_task = None
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self._snapshot_proc and self._snapshot_proc.returncode is None:
            self._snapshot_proc.terminate()
            try:
                await asyncio.wait_for(self._snapshot_proc.wait(), timeout=2)
            except asyncio.TimeoutError:
                self._snapshot_proc.kill()
        self._snapshot_proc = None

    def get_stream_url(self, vid: Optional[str], quiet: bool = False) -> Optional[str]:
        return self._get_stream_url(vid, quiet=quiet)

    def last_video_at(self, vid: str = "video1") -> Optional[float]:
        """time.monotonic() of the last video frame vid's source reader got from its current source;
        None without such a reader. Safe from any thread."""
        tap = getattr(self, "_taps", {}).get(vid)
        if tap is None or getattr(tap, "source_url", None) != self._get_stream_url(vid, quiet=True):
            return None
        return getattr(tap, "last_video_at", None)

    def drop_snapshot(self) -> None:
        """Forget the cached frame, so it is never shown as the camera's current picture."""
        self._snapshot_latest = None

    async def get_snapshot_jpeg(self, timeout_s: int = 3) -> bytes:
        watch = getattr(self, "source_watch", None)
        if watch is not None and watch.gone:
            self.drop_snapshot()
            raise RuntimeError("the camera is not answering; no picture")
        await self.ensure_ingest()
        await self._ensure_snapshot_state()
        async with self._snapshot_lock:
            if self._snapshot_latest:
                return self._snapshot_latest

        if self._snapshot_frame_event is None:
            raise RuntimeError("snapshot ingest not initialized")
        self._snapshot_frame_event.clear()
        try:
            await asyncio.wait_for(self._snapshot_frame_event.wait(), timeout=timeout_s)
        except asyncio.TimeoutError:
            raise RuntimeError("snapshot frame not available")
        async with self._snapshot_lock:
            if not self._snapshot_latest:
                raise RuntimeError("snapshot frame missing after ingest")
            return self._snapshot_latest

    async def _snapshot_worker(self, source_url: str, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            cmd = [
                "ffmpeg",
                "-loglevel",
                "error",
                "-reconnect",
                "1",
                "-reconnect_streamed",
                "1",
                "-reconnect_at_eof",
                "1",
                "-reconnect_delay_max",
                "2",
                "-i",
                source_url,
                "-vf",
                "fps=1",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-",
            ]
            try:
                self._snapshot_proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                if self._snapshot_proc.stdout:
                    await self._read_jpeg_stream(self._snapshot_proc.stdout, stop_event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log.error("Snapshot ingest failed: %s", exc)
            finally:
                if self._snapshot_proc and self._snapshot_proc.returncode is None:
                    self._snapshot_proc.terminate()
                    try:
                        await asyncio.wait_for(self._snapshot_proc.wait(), timeout=2)
                    except asyncio.TimeoutError:
                        self._snapshot_proc.kill()
                self._snapshot_proc = None

            if not stop_event.is_set():
                await asyncio.sleep(1)

    async def _read_jpeg_stream(self, stdout: asyncio.StreamReader, stop_event: asyncio.Event) -> None:
        buffer = bytearray()
        while not stop_event.is_set():
            chunk = await stdout.read(64 * 1024)
            if not chunk:
                break
            buffer.extend(chunk)
            while True:
                start = buffer.find(b"\xff\xd8")
                if start == -1:
                    if len(buffer) > 1:
                        buffer = buffer[-1:]
                    break
                end = buffer.find(b"\xff\xd9", start + 2)
                if end == -1:
                    if start > 0:
                        del buffer[:start]
                    break
                frame = bytes(buffer[start : end + 2])
                del buffer[: end + 2]
                await self._update_snapshot(frame)

    async def _update_snapshot(self, jpeg: bytes) -> None:
        await self._ensure_snapshot_state()
        async with self._snapshot_lock:
            self._snapshot_latest = jpeg
            self._snapshot_latest_ts = time.monotonic()
            if self._snapshot_frame_event:
                self._snapshot_frame_event.set()

    async def apply_isp_settings(self, payload: Dict[str, Any], previous: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Image (ISP) settings from Protect: brightness, contrast, IR mode, exposure, ...

        The caller stores the settings and echoes them back like a real camera. With an ONVIF
        backend and settings["onvif"]["applySettings"], what changed since `previous` is applied
        to the camera in the background (Unifi/drivers/onvif_settings.py, docs/onvif-settings.md);
        nothing here waits on the camera. Protect 7.3.74 reads only mountPosition from this reply.
        Restored after the stream driver refactor dropped it (Protect got an error reply).
        """
        settings = getattr(self, "settings", None)
        if settings is not None:
            try:
                from Unifi.drivers.onvif_settings import schedule_isp

                schedule_isp(settings, self.log, payload, previous)
            except Exception as exc:  # never fail the reply because of the camera backend
                self.log.warning("ONVIF image settings not scheduled: %s", exc)
        return {}

    def apply_encoder_settings(self, incoming_video: Dict[str, Any], previous_video: Optional[Dict[str, Any]]) -> None:
        """ChangeVideoSettings bitrate/fps/keyframe interval -> the camera's ONVIF encoders, in the
        background (same switch as apply_isp_settings). Never blocks the connection loop."""
        settings = getattr(self, "settings", None)
        if settings is None:
            return
        try:
            from Unifi.drivers.onvif_settings import schedule_video

            schedule_video(settings, self.log, incoming_video, previous_video)
        except Exception as exc:
            self.log.warning("ONVIF encoder settings not scheduled: %s", exc)

    # A running forwarder counts as healthy if it wrote to Protect within this many seconds.
    PUSH_STALL_SECONDS = 5.0

    def _push_key(self, vid: str, ser: Dict[str, Any], source_url: str, push_mode: str) -> Tuple:
        params = ser.get("parameters") or {}
        dests = ser.get("destinations") or []
        return (push_mode, dests[0] if dests else "", params.get("streamName"), source_url)

    def _healthy_push(self, vid: str, key: Tuple) -> bool:
        """True when vid already pushes with the same key and has written recently."""
        session = self._push_sessions.get(vid)
        if not session or session.get("key") != key:
            return False
        task = session.get("task")
        if task is None or task.done():
            return False
        last = session.get("last_write") or session.get("started", 0.0)
        return (time.monotonic() - last) < self.PUSH_STALL_SECONDS

    def stream_clock_ms(self, vid: str = "video1") -> Optional[int]:
        """The stream clock (ms) of channel vid right now, as its last onClockSync told Protect:
        stream ms = base + rel at that sync, plus the wall time since. Camera events carry this as
        clockStream; a real camera uses one clock for its video and its events. None when the
        channel isn't pushing (yet)."""
        session = getattr(self, "_push_sessions", {}).get(vid)
        rewriter = (session or {}).get("rewriter")
        sync = getattr(rewriter, "last_sync", None)
        if not sync:
            return None
        stream_ms, wall_ms = sync
        return int(stream_ms + (time.time() * 1000.0 - wall_ms))

    # --- health view (Web/bridge_health.py) -------------------------------------
    def _note_open(self, vid: str, by_protect: bool) -> None:
        """Remember a forwarder (re)start: by_protect when Protect asked for the channel
        (ChangeVideoSettings with a destination), else the Bridge's own re-apply."""
        hist = getattr(self, "_open_history", None)
        if hist is None:
            hist = self._open_history = {}
        hist.setdefault(vid, deque(maxlen=OPEN_HISTORY)).append((time.time(), bool(by_protect)))

    def _note_end(self, vid: str, reason: str) -> None:
        ends = getattr(self, "_push_ends", None)
        if ends is None:
            ends = self._push_ends = {}
        ends[vid] = (time.time(), reason)

    def health_snapshot(self) -> Dict[str, Any]:
        """Per channel (video1..3): forwarder, warm source reader and Protect's (re)opens.

        Called from web threads while the camera's own event loop runs: copies plain values only
        (no awaits, no loop calls). Ages are seconds; None means "never"."""
        now_m, now_w = time.monotonic(), time.time()
        sessions = _copy_dict(getattr(self, "_push_sessions", None))
        taps = _copy_dict(getattr(self, "_taps", None))
        hist = _copy_dict(getattr(self, "_open_history", None))
        ends = _copy_dict(getattr(self, "_push_ends", None))
        out: Dict[str, Any] = {}
        for vid in sorted(set(sessions) | set(taps) | set(hist) | set(ends)):
            entry: Dict[str, Any] = {"forwarder": None, "source": None, "opens": [], "lastEnd": None}
            session = sessions.get(vid)
            if session:
                task = session.get("task")
                rewriter = session.get("rewriter")
                last = session.get("last_write")
                entry["forwarder"] = {
                    "running": task is not None and not task.done(),
                    "startedAgo": max(0.0, now_m - float(session.get("started") or now_m)),
                    "lastWriteAgo": None if last is None else max(0.0, now_m - last),
                    "opusEncoder": session.get("opus_proc") is not None,
                    "opusReal": getattr(rewriter, "opus_real_out", None),
                    "opusSilent": getattr(rewriter, "opus_silent_out", None),
                }
            tap = taps.get(vid)
            if tap is not None and hasattr(tap, "health"):
                try:
                    entry["source"] = tap.health()
                except Exception:
                    entry["source"] = None
            entry["opens"] = [(max(0.0, now_w - ts), by) for ts, by in list(hist.get(vid) or ())]
            end = ends.get(vid)
            if end:
                entry["lastEnd"] = {"ago": max(0.0, now_w - end[0]), "reason": end[1]}
            out[vid] = entry
        return out

    async def shutdown(self) -> None:
        """Stop everything this camera's controller connection started: warm-up tasks, push
        forwarders (and their ffmpeg), the warm source readers and the snapshot ingest.

        Each controller connection runs on its own event loop (asyncio.run per connection). The
        ffmpeg processes don't die with that loop: without this, every reconnect and every camera
        stop left readers running (27 consumers on one Tapo stream, 2026-11-29, until the camera
        refused new sessions). Call it on the connection's own loop before the loop ends."""
        for task in list(self._warm_tasks):
            task.cancel()
        for task in list(self._warm_tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._warm_tasks.clear()
        for vid in list(self._push_sessions):
            with contextlib.suppress(Exception):
                await self._stop_push(vid)
        taps, self._taps, self._tap_locks, self._tap_loop = dict(self._taps), {}, {}, None
        for tap in taps.values():
            with contextlib.suppress(Exception):
                await tap.close()
        with contextlib.suppress(Exception):
            await self.stop_ingest()
        self.drop_snapshot()  # the next connection must not start with this one's picture
        # Loop-bound primitives: the next connection (new loop) creates its own.
        self._apply_lock = None
        self._snapshot_lock = None
        self._snapshot_frame_event = None
        self._snapshot_stop_event = None

    def _stream_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if getattr(self, "_apply_lock", None) is None or getattr(self, "_apply_lock_loop", None) is not loop:
            self._apply_lock, self._apply_lock_loop = asyncio.Lock(), loop
        return self._apply_lock

    async def apply_video_settings(self, cfg: Any, only: Optional[set] = None, restart: bool = False) -> Dict[str, Any]:
        """Serialised: the settings re-applied at connect run in the background (so the
        handshake is answered at once) and must not race a ChangeVideoSettings from Protect."""
        async with self._stream_lock():
            return await self._apply_video_settings(cfg, only=only, restart=restart)

    async def apply_audio_volume(self) -> None:
        """Bring the running streams to the stored microphone volume. ffmpeg's gain is fixed when it
        starts, so a reader that carries sound at another volume restarts, with its push session (the
        new reader's clock starts at 0). Video-only streams and an unchanged volume: nothing restarts."""
        async with self._stream_lock():
            volume = mic_volume(self.settings)
            for vid in sorted(set(getattr(self, "_taps", {})) | set(self._push_sessions)):
                try:
                    await self._apply_channel_volume(vid, volume)
                except Exception as exc:  # one channel must not keep the others at the old volume
                    self.log.error("Microphone volume not applied to %s: %s", vid, exc)

    async def _apply_channel_volume(self, vid: str, volume: int) -> None:
        tap = getattr(self, "_taps", {}).get(vid)
        session = self._push_sessions.get(vid)
        if session is None:
            if tap is not None and tap.volume != volume:  # warm reader only: _get_tap replaces it
                await self._get_tap(vid, tap.source_url)
            return
        if session.get("volume", volume) == volume:
            return
        if tap is not None and self._retune_silent_tap(tap, volume):
            session["volume"] = volume
            return
        self.log.info("Microphone volume %d: restarting the stream of %s", volume, vid)
        key = session.get("key")
        start = self._start_push_upstream_compat if session.get("mode") == "upstream_compat" else self._start_push
        self._note_open(vid, by_protect=False)
        if await start(vid, *session["target"]) and vid in self._push_sessions:
            self._push_sessions[vid]["key"] = key

    @staticmethod
    def _reader_cmd(source_url: str, rtsp_url: Optional[str], use_audio: bool, volume: int) -> list[str]:
        return av_cmd(rtsp_url, volume) if use_audio else copy_cmd(source_url, volume)

    def _retune_silent_tap(self, tap: SourceTap, volume: int) -> bool:
        """A video-only reader needs no restart for a new volume: only its next start gets it."""
        if tap.may_carry_audio:
            return False
        tap.cmd = self._reader_cmd(tap.source_url, tap.rtsp_url, tap.has_audio, volume)
        tap.volume = volume
        return True

    async def _apply_video_settings(self, cfg: Any, only: Optional[set] = None, restart: bool = False) -> Dict[str, Any]:
        """Start forwarders for the channels in cfg["video"].

        only: if given, touch just these channels (the ones Protect asked about); the
        others keep running.
        restart: reconnect each touched channel even if it is healthy. Protect sends
        ChangeVideoSettings for a channel to (re)open it and waits ~40 s for a NEW push
        connection ("Timed out waiting for <mac>_<n> to open. Deleting" in
        video.ems.streams.log); keeping the old connection made it delete and retry forever.
        Without restart (the proxy's own reconnect), a healthy channel is left alone.
        """
        cfg = _coerce_cfg(cfg)
        video = (cfg or {}).get("video") or {}
        applied: Dict[str, Any] = {"video": {}}
        if not video:
            return applied

        if not shutil.which("ffmpeg"):
            self.log.error("ffmpeg not found in PATH; cannot push stream")
            return applied
        push_mode = self._get_push_mode()
        if push_mode == "protect_native" and hasattr(self, "_taps"):
            # Keep every channel's source warm, also those Protect only opens on demand (Medium
            # for live view), so a request is answered from the cached GOP within ~0.5 s.
            for warm_vid, warm_cfg in video.items():
                if isinstance(warm_cfg, dict) and warm_vid.startswith("video"):
                    url = self._get_stream_url(warm_vid)
                    if url:
                        task = asyncio.create_task(self._warm(warm_vid, url))
                        self._warm_tasks.add(task)
                        task.add_done_callback(self._warm_tasks.discard)

        for vid, vcfg in video.items():
            if only is not None and vid not in only:
                continue
            if not isinstance(vcfg, dict):
                await self._stop_push(vid)
                continue

            ser = vcfg.get("avSerializer") or {}
            dests = ser.get("destinations") or []
            if ser.get("type") != "extendedFlv" or not dests:
                await self._stop_push(vid)
                continue

            url = dests[0]
            target = push_target(url)
            if target is None:
                self.log.error("Bad destination for %s: %r", vid, url)
                await self._stop_push(vid)
                continue
            host, port, encrypted, dest_display = target

            source_url = self._get_stream_url(vid)
            if not source_url:
                self.log.error("No stream URL configured for %s", vid)
                await self._stop_push(vid)
                continue

            key = self._push_key(vid, ser, source_url, push_mode)
            if not restart and self._healthy_push(vid, key):
                self.log.debug("FLV forwarder for %s already running and healthy; kept", vid)
                ok = True
            else:
                self._note_open(vid, by_protect=restart)
                if push_mode == "upstream_compat":
                    ok = await self._start_push_upstream_compat(vid, source_url, host, port, encrypted, dest_display)
                else:
                    ok = await self._start_push(vid, source_url, host, port, encrypted, dest_display)
                if ok and vid in self._push_sessions:
                    self._push_sessions[vid]["key"] = key
            if ok:
                applied["video"][vid] = {
                    "status": "started",
                    "destination": dest_display,
                    "pushMode": push_mode,
                    "type": vcfg.get("type", "h264"),
                    "avSerializer": ser,
                }
            else:
                applied["video"][vid] = {
                    "status": "stopped",
                    "reason": "failed to start stream forwarder",
                    "pushMode": push_mode,
                    "type": vcfg.get("type", "h264"),
                    "avSerializer": ser,
                }

        return applied

    async def capture_stream_to_file(
        self,
        vid: str,
        out_path: str,
        max_seconds: Optional[float] = 15.0,
        max_bytes: Optional[int] = 2_000_000,
        raw: bool = False,
    ) -> bool:
        source_url = self._get_stream_url(vid)
        if not source_url:
            self.log.error("No stream URL configured for %s", vid)
            return False
        if not shutil.which("ffmpeg"):
            self.log.error("ffmpeg not found in PATH; cannot capture stream")
            return False

        cmd = [
            "ffmpeg",
            "-loglevel",
            "error",
            "-i",
            source_url,
            "-c",
            "copy",
            "-f",
            "flv",
            "-",
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception as exc:
            self.log.error("Failed to start ffmpeg for capture: %s", exc)
            return False

        out_file = None
        try:
            out_file = open(out_path, "wb")
            bytes_written = 0
            start = time.monotonic()
            bootstrap = b""
            if not raw:
                prefix = self._stream_prefix()
                out_file.write(prefix)
                bytes_written += len(prefix)
                bootstrap = self._build_bootstrap(vid)
                if bootstrap:
                    out_file.write(bootstrap)
                    bytes_written += len(bootstrap)

            if not proc.stdout:
                self.log.error("Capture failed: ffmpeg stdout unavailable")
                return False

            if not raw:
                seq_tag, remainder = await self._read_ffmpeg_first_video(proc.stdout)
                if seq_tag:
                    out_file.write(seq_tag)
                    bytes_written += len(seq_tag)
                    out_file.write(_TELEMETRY_SENTINEL)
                    bytes_written += len(_TELEMETRY_SENTINEL)
                    if remainder:
                        out_file.write(remainder)
                        bytes_written += len(remainder)
            while True:
                chunk = await proc.stdout.read(64 * 1024)
                if not chunk:
                    break
                out_file.write(chunk)
                bytes_written += len(chunk)
                if max_bytes and bytes_written >= max_bytes:
                    break
                if max_seconds and time.monotonic() - start >= max_seconds:
                    break
            self.log.info("Capture complete for %s -> %s (%d bytes)", vid, out_path, bytes_written)
            return True
        except Exception as exc:
            self.log.error("Capture failed for %s: %s", vid, exc)
            return False
        finally:
            if out_file:
                out_file.close()
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2)
                except asyncio.TimeoutError:
                    proc.kill()

    def _get_stream_url(self, vid: Optional[str], quiet: bool = False) -> Optional[str]:
        """quiet: for the source watch, which asks twice a second (no debug line each time)."""
        note = (lambda *_: None) if quiet else self.log.debug
        direct = self.settings.get("stream.url") or self.settings.get("streamUrl")
        if isinstance(direct, str) and direct:
            note("Stream mapping: %s -> direct streamUrl", vid or "<none>")
            return direct

        streams = self.settings.get("streams")
        if isinstance(streams, dict):
            preferred_key = None
            if vid == "video1":
                preferred_key = "stream0"
            elif vid == "video2":
                preferred_key = "stream1"
            elif vid == "video3":
                preferred_key = "stream2"
            if preferred_key and isinstance(streams.get(preferred_key), dict):
                url = streams.get(preferred_key, {}).get("streamUrl")
                if isinstance(url, str) and url:
                    note("Stream mapping: %s -> %s (%s)", vid, preferred_key, url)
                    return url
            for entry in streams.values():
                if isinstance(entry, dict):
                    url = entry.get("streamUrl")
                    if isinstance(url, str) and url:
                        note("Stream mapping: %s -> fallback streamUrl", vid or "<none>")
                        return url
        return None

    def _stream_prefix(self) -> bytes:
        """Bytes sent before the FLV header on 7550: empty for Protect 7.x (default)."""
        setting = None
        try:
            setting = self.settings.get("stream.upflvPrefix")
        except Exception:
            setting = None
        if setting is None:
            setting = os.environ.get("STREAM_UPFLV_PREFIX", "")
        return UPFLV_PREFIX if _truthy(setting) else b""

    def _source_audio_enabled(self) -> bool:
        try:
            setting = self.settings.get("stream.sourceAudio")
        except Exception:
            setting = None
        return True if setting is None else _truthy(setting)

    async def _warm(self, vid: str, source_url: str) -> None:
        try:
            await self._get_tap(vid, source_url)
        except Exception as exc:
            self.log.warning("Could not warm source for %s: %s", vid, exc)

    async def _get_tap(self, vid: str, source_url: str) -> SourceTap:
        """The running warm reader for vid, started (with its audio probe) if needed."""
        loop = asyncio.get_running_loop()
        if self._tap_loop is not loop:
            # A new controller connection runs on a new event loop; the old readers died with it.
            self._taps, self._tap_locks, self._tap_loop = {}, {}, loop
        lock = self._tap_locks.setdefault(vid, asyncio.Lock())
        async with lock:
            tap = self._taps.get(vid)
            if tap is not None and tap.alive and getattr(tap, "source_url", None) == source_url:
                volume = mic_volume(self.settings)
                # A reader with a running push is left to apply_audio_volume, which restarts both.
                if tap.volume == volume or vid in self._push_sessions or self._retune_silent_tap(tap, volume):
                    return tap
            if tap is not None:
                await tap.close()
            rtsp_url = go2rtc_rtsp_url(source_url) if self._source_audio_enabled() else None
            use_audio = bool(rtsp_url) and await has_audio(rtsp_url)
            volume = mic_volume(self.settings)  # read after the probe: Protect may change it meanwhile
            cmd = self._reader_cmd(source_url, rtsp_url, use_audio, volume)
            tap = SourceTap(cmd, self.log, name=vid, has_audio=use_audio)
            tap.source_url, tap.rtsp_url, tap.volume = source_url, rtsp_url, volume
            tap.start()
            self._taps[vid] = tap
            return tap

    async def _start_push(self, vid: str, source_url: str, host: str, port: int, encrypted: bool, dest_display: str) -> bool:
        await self._stop_push(vid)
        # Warm reader first (before connecting, so Protect never sees an idle socket while we probe).
        tap = await self._get_tap(vid, source_url)
        rtsp_url = tap.rtsp_url
        use_audio = tap.has_audio
        volume = tap.volume
        ssl_ctx = None
        if encrypted:
            ssl_ctx = ssl.create_default_context()
            ssl_ctx.check_hostname = False
            ssl_ctx.verify_mode = ssl.CERT_NONE

        try:
            reader, writer = await asyncio.open_connection(host, port, ssl=ssl_ctx)
        except Exception as exc:
            self.log.error("Failed to connect to %s: %s", dest_display, exc)
            return False

        try:
            prefix = self._stream_prefix()
            if prefix:
                writer.write(prefix)
                await writer.drain()
        except Exception as exc:
            self.log.error("Failed to send uPFLV prefix for %s: %s", dest_display, exc)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return False

        bootstrap = self._build_bootstrap(vid)
        warm = tap.warm
        queue = tap.subscribe()

        opus_proc = None
        if use_audio:
            try:
                opus_proc = await asyncio.create_subprocess_exec(
                    *opus_cmd(rtsp_url, volume),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
            except Exception as exc:
                self.log.warning("Opus encoder for %s failed to start (silent Opus instead): %s", vid, exc)

        task = asyncio.create_task(self._pump_stream(vid, tap, queue, writer, dest_display, bootstrap, opus_proc))
        self._push_sessions[vid] = {
            "proc": None, "opus_proc": opus_proc, "writer": writer, "task": task, "started": time.monotonic(),
            "volume": volume, "target": (source_url, host, port, encrypted, dest_display),
        }
        self.log.info(
            "FLV forwarder started for %s -> %s%s%s", vid, dest_display,
            " with source audio (AAC + Opus)" if use_audio else "",
            " (warm: cached keyframe sent now)" if warm else " (waiting for the first keyframe)",
        )
        return True

    async def _start_push_upstream_compat(
        self,
        vid: str,
        source_url: str,
        host: str,
        port: int,
        encrypted: bool,
        dest_display: str,
    ) -> bool:
        await self._stop_push(vid)
        ssl_ctx = None
        if encrypted:
            ssl_ctx = ssl.create_default_context()
            ssl_ctx.check_hostname = False
            ssl_ctx.verify_mode = ssl.CERT_NONE

        try:
            reader, writer = await asyncio.open_connection(host, port, ssl=ssl_ctx)
            del reader
        except Exception as exc:
            self.log.error("Failed to connect to %s: %s", dest_display, exc)
            return False

        stream_name = self._resolve_stream_meta(vid, self._get_video_cfg(vid)).get("stream_name", "stream")
        volume = mic_volume(self.settings)
        ffmpeg_cmd = self._build_upstream_compat_ffmpeg_cmd(source_url, stream_name, volume)
        try:
            ffmpeg_proc = await asyncio.create_subprocess_exec(
                *ffmpeg_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            transform_proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "Unifi.clock_sync",
                "--timestamp-modifier",
                "90",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except Exception as exc:
            self.log.error("Failed to start upstream-compatible forwarder for %s: %s", dest_display, exc)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return False

        task = asyncio.create_task(
            self._pump_stream_upstream_compat(vid, ffmpeg_proc, transform_proc, writer, dest_display)
        )
        self._push_sessions[vid] = {
            "proc": ffmpeg_proc,
            "transform_proc": transform_proc,
            "writer": writer,
            "task": task,
            "started": time.monotonic(),
            "mode": "upstream_compat",
            "volume": volume,
            "target": (source_url, host, port, encrypted, dest_display),
        }
        self.log.info("FLV forwarder started for %s -> %s (mode=upstream_compat)", vid, dest_display)
        return True

    async def _pump_stream(
        self,
        vid: str,
        tap: SourceTap,
        queue: asyncio.Queue,
        writer: asyncio.StreamWriter,
        dest_display: str,
        bootstrap: bytes,
        opus_proc: Optional[asyncio.subprocess.Process] = None,
    ) -> None:
        bytes_sent = 0
        opus_task: Optional[asyncio.Task] = None
        seq_tag_len = 0
        seq_tag_head = b""
        remainder_head = b""
        started = time.monotonic()
        end_reason = "stopped"
        try:
            # Protect 7.x extended liveFLV: every tag is followed by its 16-byte block. The
            # bootstrap ends with onClockSync's block (its ticks are the stream's tick base); the
            # rewriter emits tag + block for every audio/video tag from ffmpeg.
            base_ticks = 0
            if len(bootstrap) >= 16 and bootstrap[-16:-12] == _TELEMETRY_SENTINEL[:4]:
                base_ticks = int.from_bytes(bootstrap[-4:], "big")
            if bootstrap:
                writer.write(bootstrap)
                await writer.drain()
                bytes_sent += len(bootstrap)
            rewriter = ExtendedFlvRewriter(base_ticks=base_ticks, onmpma_tag=self._build_onmpma_tag())
            session = self._push_sessions.get(vid)
            if session is not None and session.get("writer") is writer:
                session["rewriter"] = rewriter
            if opus_proc is not None and opus_proc.stdout is not None:
                opus_task = asyncio.create_task(self._pump_opus(vid, opus_proc, rewriter))
            first_logged = False
            clock_restarts = getattr(tap, "clock_restarts", 0)
            while True:
                chunk = await queue.get()
                if chunk is None:  # source restarted or closed
                    end_reason = "source reader ended"
                    if getattr(tap, "clock_restarts", 0) != clock_restarts:
                        # The source's timestamps jumped (go2rtc restarted its producer): this
                        # session ends so the next one starts on a fresh clock (source_tap.py).
                        end_reason = f"source reader restarted: {tap.last_clock_reason}"
                        self.log.warning("FLV forwarder for %s ends: %s", vid, end_reason)
                    break
                out = rewriter.feed(chunk)
                if not out:
                    continue
                if not first_logged:
                    seq_tag_head = out[:32]
                    seq_tag_len = len(out)
                    self.log.debug(
                        "FLV forwarder init %s after %.2fs: bootstrap=%d base_ticks=%d first_out=%s",
                        vid, time.monotonic() - started, len(bootstrap), base_ticks, out[:32].hex(),
                    )
                    first_logged = True
                writer.write(out)
                await writer.drain()
                bytes_sent += len(out)
                session = self._push_sessions.get(vid)
                if session is not None and session.get("writer") is writer:
                    session["last_write"] = time.monotonic()
        except Exception as exc:
            end_reason = f"send error: {exc}"
            self.log.error(
                "Stream forwarder error for %s: %s (bytes_sent=%d bootstrap=%d seq_tag=%d seq_head=%s)",
                dest_display,
                exc,
                bytes_sent,
                len(bootstrap),
                seq_tag_len,
                seq_tag_head.hex(),
            )
        finally:
            if opus_task is not None:
                opus_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await opus_task
            tap.unsubscribe(queue)
            self._note_end(vid, end_reason)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            for p in (opus_proc,):
                if p is not None and p.returncode is None:
                    p.terminate()
                    try:
                        await asyncio.wait_for(p.wait(), timeout=2)
                    except asyncio.TimeoutError:
                        p.kill()
            session = self._push_sessions.get(vid)
            if session is not None and session.get("writer") is writer:
                self._push_sessions.pop(vid, None)

    async def _pump_opus(self, vid: str, opus_proc: asyncio.subprocess.Process, rewriter: ExtendedFlvRewriter) -> None:
        """Feed real Opus packets from the source's audio into the rewriter."""
        reader = OggPacketReader()
        packets = 0
        try:
            while True:
                chunk = await opus_proc.stdout.read(4096)
                if not chunk:
                    break
                for pkt in reader.feed(chunk):
                    rewriter.push_opus(pkt)
                    packets += 1
                    if packets == 1:
                        self.log.debug("Source Opus started for %s (%d bytes first packet)", vid, len(pkt))
                    if packets % 1500 == 0:  # every ~30 s
                        self.log.debug(
                            "Source Opus %s: in=%d sent_real=%d sent_silent=%d dropped=%d queued=%d",
                            vid, packets, rewriter.opus_real_out, rewriter.opus_silent_out,
                            rewriter.opus_dropped, len(rewriter._opus_queue),
                        )
        finally:
            self.log.debug("Source Opus ended for %s after %d packets", vid, packets)

    async def _pump_stream_upstream_compat(
        self,
        vid: str,
        ffmpeg_proc: asyncio.subprocess.Process,
        transform_proc: asyncio.subprocess.Process,
        writer: asyncio.StreamWriter,
        dest_display: str,
    ) -> None:
        bytes_sent = 0
        feeder: Optional[asyncio.Task] = None
        try:
            if not ffmpeg_proc.stdout or not transform_proc.stdin or not transform_proc.stdout:
                return
            feeder = asyncio.create_task(self._relay_stream(ffmpeg_proc.stdout, transform_proc.stdin))
            while True:
                chunk = await transform_proc.stdout.read(64 * 1024)
                if not chunk:
                    break
                writer.write(chunk)
                await writer.drain()
                bytes_sent += len(chunk)
                session = self._push_sessions.get(vid)
                if session is not None and session.get("writer") is writer:
                    session["last_write"] = time.monotonic()
            if feeder:
                await feeder
        except Exception as exc:
            self.log.error(
                "Stream forwarder error for %s: %s (bytes_sent=%d mode=upstream_compat)",
                dest_display,
                exc,
                bytes_sent,
            )
        finally:
            if feeder:
                feeder.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await feeder
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            for proc in (transform_proc, ffmpeg_proc):
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2)
                    except asyncio.TimeoutError:
                        proc.kill()
            session = self._push_sessions.get(vid)
            if session is not None and session.get("writer") is writer:
                self._push_sessions.pop(vid, None)

    async def _stop_push(self, vid: str) -> None:
        session = self._push_sessions.pop(vid, None)
        if not session:
            return
        task = session.get("task")
        writer = session.get("writer")
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        # The forwarder task ends its own Opus encoder, but a task cancelled before it first ran
        # (Protect re-asks for a channel right after the connect re-applied it) never enters its
        # finally: the encoder and its RTSP reader stayed behind, one per quick restart.
        for proc in (session.get("proc"), session.get("opus_proc")):
            if proc is not None and getattr(proc, "returncode", 0) is None:
                with contextlib.suppress(Exception):
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2)
                    except asyncio.TimeoutError:
                        proc.kill()
        if writer:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _relay_stream(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                chunk = await reader.read(64 * 1024)
                if not chunk:
                    break
                writer.write(chunk)
                await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    def _build_upstream_compat_ffmpeg_cmd(
        self, source_url: str, stream_name: str, volume: int = FULL_VOLUME
    ) -> list[str]:
        cmd = [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
        ]
        if source_url.lower().startswith(("rtsp://", "rtsps://")):
            cmd.extend(["-rtsp_transport", "tcp"])
        cmd.extend(
            [
                "-i",
                source_url,
                "-c:v",
                "copy",
                *gain_args(volume),
                "-ar",
                "32000",
                "-ac",
                "1",
                "-codec:a",
                "aac",
                "-b:a",
                "32k",
                "-metadata",
                f"streamName={stream_name}",
                "-f",
                "flv",
                "-",
            ]
        )
        return cmd

    def _get_push_mode(self) -> str:
        raw = str(
            self.settings.get("stream.pushMode")
            or self.settings.get("streamPushMode")
            or "protect_native"
        ).strip().lower()
        aliases = {
            "protect_native": "protect_native",
            "native": "protect_native",
            "default": "protect_native",
            "upstream_compat": "upstream_compat",
            "upstream": "upstream_compat",
            "junkman690": "upstream_compat",
        }
        return aliases.get(raw, "protect_native")

    def _get_video_cfg(self, vid: str) -> Dict[str, Any]:
        video_cfg = (self.settings.get("videoSettings") or {}).get("video") or {}
        if isinstance(video_cfg, dict) and isinstance(video_cfg.get(vid), dict):
            return video_cfg.get(vid) or {}
        last = (self.settings.get("lastReceived") or {}).get("ChangeVideoSettings") or {}
        if isinstance(last, dict):
            vcfg = (last.get("video") or {}).get(vid) if isinstance(last.get("video"), dict) else None
            if isinstance(vcfg, dict):
                return vcfg
        return {}

    def _build_bootstrap(self, vid: str) -> bytes:
        vcfg = self._get_video_cfg(vid)
        if (vcfg.get("avSerializer") or {}).get("type") != "extendedFlv":
            return b""
        audio_meta = self._resolve_audio_meta(vid)
        header = self._build_flv_header(audio_meta["has_audio"])
        onmetadata = self._build_onmetadata_tag(vid, audio_meta)
        onmpma = self._build_onmpma_tag()
        onclock = self._build_onclocksync_tag()
        return header + onmetadata + _TELEMETRY_SENTINEL + onmpma + _TELEMETRY_SENTINEL + onclock + _TELEMETRY_SENTINEL

    def _build_flv_header(self, has_audio: bool) -> bytes:
        flags = 0x07 if has_audio else 0x05
        header = bytearray()
        header.extend(b"FLV")
        header.append(0x01)
        header.append(flags)
        header.extend((9).to_bytes(4, "big"))
        header.extend((0).to_bytes(4, "big"))
        return bytes(header)

    def _build_onmetadata_tag(self, vid: str, audio_meta: Dict[str, Any]) -> bytes:
        vcfg = self._get_video_cfg(vid)
        stream_meta = self._resolve_stream_meta(vid, vcfg)
        fields: Dict[str, Any] = {
            "audioBandwidth": float(audio_meta["bit_rate"]),
            "audioChannels": float(audio_meta["channels"]),
            "audioFrequency": float(audio_meta["sample_rate"]),
            "channelId": float(stream_meta["stream_id"]),
            "extendedFormat": True,
            "hasAudio": bool(audio_meta["has_audio"]),
            "hasVideo": True,
            "streamId": float(stream_meta["stream_id"]),
            "streamName": stream_meta["stream_name"],
            "videoBandwidth": float(stream_meta["video_bandwidth"]),
            "videoFps": float(stream_meta["fps"]),
            "videoHeight": float(stream_meta["height"]),
            "videoWidth": float(stream_meta["width"]),
        }
        return self._build_script_tag("onMetaData", fields)

    def _build_onmpma_tag(self) -> bytes:
        return self._build_script_tag("onMpma", _REFERENCE_ONMPMA)

    def _build_onclocksync_tag(self) -> bytes:
        # Maps stream ticks to wall time. Real G4 Dome on Protect 7.3.74: streamClock 0,
        # streamClockBase = (90 kHz tick base of the stream) / 90 in ms, wallClock = now in ms.
        # The media server drops frames whose derived wall time is off ("Video frame wc=... diff=...").
        base_ticks = int.from_bytes(_TELEMETRY_SENTINEL[-4:], "big")
        fields = {
            "streamClock": 0.0,
            "streamClockBase": float(base_ticks // 90),
            "wallClock": float(int(time.time() * 1000)),
        }
        return self._build_script_tag("onClockSync", fields)

    def _build_script_tag(self, name: str, fields: Dict[str, Any]) -> bytes:
        payload = bytearray()
        payload.extend(self._amf0_string(name))
        payload.extend(self._amf0_object(fields))
        tag = bytearray()
        tag.append(0x12)
        tag.extend(len(payload).to_bytes(3, "big"))
        tag.extend((0).to_bytes(3, "big"))
        tag.append(0x00)
        tag.extend((0).to_bytes(3, "big"))
        tag.extend(payload)
        tag.extend((len(payload) + 11).to_bytes(4, "big"))
        return bytes(tag)

    def _amf0_string(self, value: str) -> bytes:
        raw = value.encode("utf-8")
        return b"\x02" + len(raw).to_bytes(2, "big") + raw

    def _amf0_object(self, fields: Dict[str, Any]) -> bytes:
        payload = bytearray()
        payload.append(0x03)
        for key, value in fields.items():
            key_raw = key.encode("utf-8")
            payload.extend(len(key_raw).to_bytes(2, "big"))
            payload.extend(key_raw)
            payload.extend(self._amf0_value(value))
        payload.extend(b"\x00\x00\x09")
        return bytes(payload)

    def _amf0_value(self, value: Any) -> bytes:
        if isinstance(value, bool):
            return b"\x01" + (b"\x01" if value else b"\x00")
        if isinstance(value, (int, float)):
            return b"\x00" + struct.pack(">d", float(value))
        if isinstance(value, str):
            raw = value.encode("utf-8")
            return b"\x02" + len(raw).to_bytes(2, "big") + raw
        if isinstance(value, dict):
            payload = bytearray()
            payload.append(0x03)
            for key, item in value.items():
                key_raw = str(key).encode("utf-8")
                payload.extend(len(key_raw).to_bytes(2, "big"))
                payload.extend(key_raw)
                payload.extend(self._amf0_value(item))
            payload.extend(b"\x00\x00\x09")
            return bytes(payload)
        raw = str(value).encode("utf-8")
        return b"\x02" + len(raw).to_bytes(2, "big") + raw

    def _resolve_stream_meta(self, vid: str, vcfg: Dict[str, Any]) -> Dict[str, Any]:
        streams = self.settings.get("streams")
        stream_key = {"video1": "stream0", "video2": "stream1", "video3": "stream2"}.get(vid)
        stream_info = streams.get(stream_key) if isinstance(streams, dict) and stream_key else None
        if not isinstance(stream_info, dict):
            stream_info = {}

        stream_name = ""
        last_change = (self.settings.get("lastReceived") or {}).get("ChangeVideoSettings") or {}
        last_video = (last_change.get("video") or {}).get(vid) if isinstance(last_change.get("video"), dict) else None
        if isinstance(last_video, dict):
            last_ser = last_video.get("avSerializer") or {}
            last_params = last_ser.get("parameters") or {}
            if isinstance(last_params.get("streamName"), str):
                stream_name = last_params.get("streamName", "")
        if not stream_name:
            ser = vcfg.get("avSerializer") or {}
            params = ser.get("parameters") or {}
            if isinstance(params.get("streamName"), str):
                stream_name = params.get("streamName", "")

        stream_id = None
        if isinstance(last_video, dict):
            stream_id = last_video.get("streamId") or last_video.get("streamOrdinal")
        if stream_id is None:
            stream_id = vcfg.get("streamId")
        if stream_id is None:
            stream_id = vcfg.get("streamOrdinal")
        if stream_id is None:
            stream_id = {"video1": 0, "video2": 1, "video3": 2}.get(vid, 0)
            self.log.debug("streamId missing for %s; defaulting to %s", vid, stream_id)

        width = vcfg.get("width") or stream_info.get("width")
        if width is None:
            primary = ((self.settings.get("videoSettings") or {}).get("video") or {}).get("video1")
            if isinstance(primary, dict):
                width = primary.get("width")
        if width is None:
            width = 1920
            self.log.debug("width missing for %s; defaulting to %s", vid, width)

        height = vcfg.get("height") or stream_info.get("height")
        if height is None:
            primary = ((self.settings.get("videoSettings") or {}).get("video") or {}).get("video1")
            if isinstance(primary, dict):
                height = primary.get("height")
        if height is None:
            height = 1080
            self.log.debug("height missing for %s; defaulting to %s", vid, height)

        fps = vcfg.get("fps") or stream_info.get("fps") or stream_info.get("avgFps")
        if fps is None:
            primary = ((self.settings.get("videoSettings") or {}).get("video") or {}).get("video1")
            if isinstance(primary, dict):
                fps = primary.get("fps")
        if fps is None:
            fps = 24
            self.log.debug("fps missing for %s; defaulting to %s", vid, fps)

        video_bandwidth = vcfg.get("bitRateVbrMax") or vcfg.get("bitRate") or stream_info.get("bitrate")
        if video_bandwidth is None:
            video_bandwidth = 10_000_000
            self.log.debug("video bandwidth missing for %s; defaulting to %s", vid, video_bandwidth)

        return {
            "stream_name": stream_name or "stream",
            "stream_id": stream_id,
            "width": width,
            "height": height,
            "fps": fps,
            "video_bandwidth": video_bandwidth,
        }

    def _resolve_audio_meta(self, vid: str) -> Dict[str, Any]:
        audio_cfg = self.settings.get("audio") or {}
        streams = self.settings.get("streams")
        stream_key = {"video1": "stream0", "video2": "stream1", "video3": "stream2"}.get(vid)
        stream_info = streams.get(stream_key) if isinstance(streams, dict) and stream_key else None
        if not isinstance(stream_info, dict):
            stream_info = {}
        last_change = (self.settings.get("lastReceived") or {}).get("ChangeVideoSettings") or {}
        last_video = (last_change.get("video") or {}).get(vid) if isinstance(last_change.get("video"), dict) else None
        last_params = {}
        if isinstance(last_video, dict):
            last_params = (last_video.get("avSerializer") or {}).get("parameters") or {}

        bit_rate = audio_cfg.get("bitRate")
        if bit_rate is None:
            bit_rate = audio_cfg.get("bitrate")
        if bit_rate is None:
            bit_rate = 64000
            self.log.debug("audio bitRate missing for %s; defaulting to %s", vid, bit_rate)

        channels = audio_cfg.get("channels")
        if channels is None:
            channels = stream_info.get("audioChannels")
        if channels is None:
            channels = self.settings.get("channels")
        if channels is None and last_params.get("withOpus") is True:
            channels = 1
        if channels is None:
            channels = 1
            self.log.debug("audio channels missing for %s; defaulting to %s", vid, channels)

        sample_rate = audio_cfg.get("sampleRate")
        if sample_rate is None:
            sample_rate = audio_cfg.get("samplingRate")
        if sample_rate is None:
            sample_rate = stream_info.get("audioSampleRate")
        if sample_rate is None:
            sample_rate = self.settings.get("samplingRate")
        if isinstance(last_params.get("opusSampleRate"), (int, float)):
            sample_rate = last_params.get("opusSampleRate")
        if sample_rate is None:
            sample_rate = 48000
            self.log.debug("audio sampleRate missing for %s; defaulting to %s", vid, sample_rate)

        has_audio = audio_cfg.get("enabled")
        if has_audio is None:
            if last_params.get("withOpus") is True:
                has_audio = True
            else:
                has_audio = bool(bit_rate or channels or sample_rate)

        return {
            "bit_rate": bit_rate,
            "channels": channels,
            "sample_rate": sample_rate,
            "has_audio": bool(has_audio),
        }

    async def _read_ffmpeg_first_video(self, stdout: asyncio.StreamReader) -> Tuple[bytes, bytes]:
        buffer = bytearray()
        flv_found = False
        while True:
            chunk = await stdout.read(64 * 1024)
            if not chunk:
                return b"", b""
            buffer.extend(chunk)
            if not flv_found:
                idx = buffer.find(b"FLV")
                if idx == -1:
                    if len(buffer) > 1024:
                        buffer = buffer[-2:]
                    continue
                if idx > 0:
                    del buffer[:idx]
                flv_found = True
            if len(buffer) < 13:
                continue
            offset = 13
            while True:
                if len(buffer) < offset + 11:
                    break
                data_size = int.from_bytes(buffer[offset + 1 : offset + 4], "big")
                payload_end = offset + 11 + data_size
                tag_end = payload_end + 4
                if len(buffer) < tag_end:
                    break
                tag_type = buffer[offset]
                payload = buffer[offset + 11 : payload_end]
                if tag_type == 0x09 and len(payload) >= 2 and payload[1] == 0x00:
                    return bytes(buffer[offset:tag_end]), bytes(buffer[tag_end:])
                offset = tag_end
        return b"", b""
