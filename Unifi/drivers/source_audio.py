"""Real audio from the camera source, sent the way a real G4 sends it on port 7550.

go2rtc's FLV output (/api/stream.flv) drops audio it can't put in FLV, e.g. the Tapo's
G.711 A-law (PCMA/8000). Its RTSP output (rtsp://127.0.0.1:8554/<name>) keeps it. When a
go2rtc source has audio, the forwarder reads RTSP instead and produces:

- AAC 48 kHz mono inside the FLV (tag type 8; ffmpeg's AudioSpecificConfig is af 00 11 88,
  the same bytes a real G4 Dome sends), and
- Opus 48 kHz mono in 20 ms packets from a second ffmpeg (Ogg on stdout), which the rewriter
  sends as tag type 10 in place of the silent packets.

Sources without audio keep the original FLV path unchanged.

Protect's microphone volume (ChangeVideoSettings audio.volume 0..100; microphone off = 0) is applied
as a gain on every command that puts sound into a stream. At 100, or with nothing stored, the commands
have no filter; at 0 the tracks stay and carry silence.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

GO2RTC_RTSP = "rtsp://127.0.0.1:8554"
PROBE_TTL_SECONDS = 600.0
NO_AUDIO_TTL_SECONDS = 60.0
FULL_VOLUME = 100
_probe_cache: Dict[str, Tuple[float, bool]] = {}


def mic_volume(settings: Any) -> int:
    """Protect's stored microphone volume, 0..100; 100 when nothing (readable) is stored."""
    try:
        volume = settings.get("lastReceived")["ChangeVideoSettings"]["audio"]["volume"]
        return max(0, min(FULL_VOLUME, int(volume)))
    except Exception:
        return FULL_VOLUME


def gain_args(volume: int) -> List[str]:
    """ffmpeg audio filter for a microphone volume: none at 100, digital silence at 0."""
    return [] if volume >= FULL_VOLUME else ["-af", f"volume={max(0, volume) / FULL_VOLUME:.2f}"]


def go2rtc_rtsp_url(source_url: str) -> Optional[str]:
    """rtsp://127.0.0.1:8554/<name>?video&audio for a local go2rtc FLV URL, else None.

    `?video&audio` asks go2rtc for the camera's video and audio only. Without it the offer also
    carries a two-way-audio source's talk-back (sendonly) track, e.g. tapo://: ffmpeg's probe stalls
    on it (15 s vs 2 s on the Tapo C210), and the Tapo's main stream kept failing (2026-11-29).
    Talk-back gets its own, on-demand path (go2rtc "stream to camera"), never a reader."""
    u = urlparse(source_url)
    if u.scheme != "http" or u.hostname not in ("127.0.0.1", "localhost") or u.path != "/api/stream.flv":
        return None
    name = (parse_qs(u.query).get("src") or [""])[0]
    return f"{GO2RTC_RTSP}/{name}?video&audio" if name else None


async def _probe_once(rtsp_url: str, timeout: float) -> Optional[bool]:
    """True/False if ffprobe could read the stream, None if it could not (go2rtc not up yet)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-select_streams", "a",
            "-show_entries", "stream=codec_name", "-of", "csv=p=0", rtsp_url,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
    except Exception:
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return None
    if out.strip():
        return True
    return False if proc.returncode == 0 else None


async def has_audio(rtsp_url: str, timeout: float = 8.0, wait_for_source: float = 20.0) -> bool:
    """Whether the RTSP stream has an audio track.

    At container start the camera can connect before go2rtc is up; an unreachable stream is
    retried for up to wait_for_source seconds instead of being taken as "no audio". Found audio
    is cached for PROBE_TTL_SECONDS, a definite "no audio" for NO_AUDIO_TTL_SECONDS.
    """
    now = time.monotonic()
    hit = _probe_cache.get(rtsp_url)
    if hit and now - hit[0] < (PROBE_TTL_SECONDS if hit[1] else NO_AUDIO_TTL_SECONDS):
        return hit[1]
    deadline = now + wait_for_source
    while True:
        result = await _probe_once(rtsp_url, timeout)
        if result is not None:
            _probe_cache[rtsp_url] = (time.monotonic(), result)
            return result
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(1.0)


def av_cmd(rtsp_url: str, volume: int = FULL_VOLUME) -> List[str]:
    """Video copied, audio as AAC 48 kHz mono, in FLV on stdout."""
    return [
        # Probe at most 2 s (the default 5 s delayed every stream start by ~3 s).
        "ffmpeg", "-loglevel", "error", "-rtsp_transport", "tcp", "-analyzeduration", "2000000", "-i", rtsp_url,
        "-map", "0:v:0", "-map", "0:a:0",
        "-c:v", "copy",
        *gain_args(volume),
        "-c:a", "aac", "-ar", "48000", "-ac", "1", "-b:a", "64k",
        "-f", "flv", "-",
    ]


def copy_cmd(source_url: str, volume: int = FULL_VOLUME) -> List[str]:
    """The reader without the RTSP audio path: everything copied, in FLV on stdout. Such a stream can
    still carry the source's own sound (AAC in go2rtc's FLV), so below 100 that is re-encoded."""
    gain = gain_args(volume)
    audio = [*gain, "-c:a", "aac", "-ar", "48000", "-ac", "1", "-b:a", "64k"] if gain else []
    return [
        "ffmpeg", "-loglevel", "error", "-analyzeduration", "2000000",
        "-i", source_url, "-c", "copy", *audio, "-f", "flv", "-",
    ]


def opus_cmd(rtsp_url: str, volume: int = FULL_VOLUME) -> List[str]:
    """Audio as Opus 48 kHz mono, 20 ms packets, in Ogg on stdout."""
    return [
        "ffmpeg", "-loglevel", "error", "-rtsp_transport", "tcp", "-analyzeduration", "2000000", "-i", rtsp_url,
        "-map", "0:a:0", "-vn",
        *gain_args(volume),
        "-c:a", "libopus", "-ar", "48000", "-ac", "1", "-b:a", "32k",
        "-frame_duration", "20", "-application", "lowdelay",
        # Flush an Ogg page per packet: the default (1 s pages) delivered Opus in bursts of
        # ~50 packets, which overflowed the rewriter's queue and dropped most of the audio.
        "-page_duration", "20000", "-flush_packets", "1",
        "-f", "ogg", "-",
    ]


class OggPacketReader:
    """Streaming Ogg parser: feed bytes, get complete packets (OpusHead/OpusTags skipped)."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._partial = bytearray()
        self._skip_headers = 2

    def feed(self, data: bytes) -> List[bytes]:
        self._buf.extend(data)
        packets: List[bytes] = []
        while True:
            start = self._buf.find(b"OggS")
            if start < 0:
                if len(self._buf) > 3:
                    del self._buf[:-3]
                return packets
            if start:
                del self._buf[:start]
            if len(self._buf) < 27:
                return packets
            nseg = self._buf[26]
            if len(self._buf) < 27 + nseg:
                return packets
            lacing = self._buf[27:27 + nseg]
            body_len = sum(lacing)
            if len(self._buf) < 27 + nseg + body_len:
                return packets
            pos = 27 + nseg
            for seg in lacing:
                self._partial += self._buf[pos:pos + seg]
                pos += seg
                if seg < 255:
                    pkt = bytes(self._partial)
                    self._partial.clear()
                    if self._skip_headers and (pkt.startswith(b"OpusHead") or pkt.startswith(b"OpusTags")):
                        self._skip_headers -= 1
                        continue
                    if pkt:
                        packets.append(pkt)
            del self._buf[:pos]
