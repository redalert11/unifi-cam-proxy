#!/usr/bin/env python3
"""Video player feed: one emulated camera channel as an endless H.264 stream (docs/simulation.md,
"Video player").

go2rtc runs one feed per player stream as an `exec:` source (Unifi/sim/player.py writes the
config) and keeps it running while anything reads the stream (the Bridge's warm reader, Frigate).

How it stays continuous: the feed never re-encodes the output. It splices pre-encoded pieces of
H.264 (Annex-B access units) into ONE copy-only ffmpeg that publishes to go2rtc:

    idle loop (cached encode) --+                                 +--> ffmpeg -f h264 -c copy
                                 +--> this feed, paced at fps  -->+     -f rtsp {output}
    clip (live encode, cached) -+     (one access unit per tick)

Every piece is encoded with the same encoder settings (size, fps, bitrate, x264 options, colour
tags), so the SPS/PPS are identical and each piece starts with an IDR frame: a switch is a legal
H.264 splice. Switches happen only on GOP boundaries (each piece is handed out in whole GOPs and
ends on one, see GopSource), so the output keeps one IDR every second across switches, like a
real G4. The feed stamps frame n with n/fps (FLV), so the timestamps rise by 1/fps per frame
forever, whatever is spliced in. A switch never restarts the output process, so go2rtc, the
Bridge's reader, Protect's forwarder and Frigate never see the source change.

Pieces are encoded like a real G4 (one slice per frame, no B-frames, keyframe every second) with
an access unit delimiter in front of every frame, which makes splitting the byte stream trivial.
Encodes are cached under <media>/player/cache, so the idle loop costs no CPU after its first pass
and a clip costs one encode per channel the first time it plays.

Control: <media>/player/control/<MAC>.json (written by the Bridge API), polled a few times a
second. Status: <media>/player/status/<MAC>_<channel>.json (written here).

Standard library only: go2rtc starts this file directly with the Bridge's Python.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

ENCODER_VERSION = "2"  # bump when encode_args() changes, so old cache files are not spliced in
IDLE_LOOP_SECONDS = 30
CONTROL_POLL_S = 0.2
STATUS_EVERY_S = 1.0
CLIP_STALL_S = 5.0  # a clip that delivers nothing for this long is given up (back to idle)
RESYNC_AFTER_S = 1.0  # pacing falls this far behind (a stall) -> re-anchor instead of bursting
# First-frame hold: a clip starts with its first frame frozen for this many seconds (whole GOPs).
# Frigate suppresses motion while it recalibrates after a whole-frame change (idle -> clip), so
# anything that moved in a clip's first ~3 s and then stopped was never detected (car-wash clip:
# no event twice; with the first frame held 4 s: vehicle + licensePlate). Per request: "hold".
DEFAULT_HOLD_S = 3
MAX_HOLD_S = 30
AUD = b"\x00\x00\x01\x09"
FFMPEG = os.environ.get("UCP_FFMPEG", "ffmpeg")  # --ffmpeg overrides


# --------------------------------------------------------------------------- encoding
def gop_frames(fps: float) -> int:
    """Frames per GOP: one keyframe per second, as a real G4."""
    return max(1, int(round(fps)))


def encode_args(width: int, height: int, fps: int, bitrate: int, first_frame: bool = False) -> List[str]:
    """Output options shared by every piece of one channel (idle loop and clips): identical
    options give identical SPS/PPS, which is what makes the splice seamless.

    `tpad` adds keyint - 1 copies of the last frame (encoded as P frames, nearly free), so the
    real frames always end inside a complete GOP; the feed plays whole GOPs only (GopSource) and
    drops the incomplete tail of copies. Every piece therefore ends on a GOP boundary.

    first_frame: the hold piece, one GOP of the input's first frame (IDR + keyint - 1 P copies).
    Only the filter chain differs, the x264 options are the same, so are the SPS/PPS."""
    keyint = gop_frames(fps)
    hold = f"trim=end_frame=1,tpad=stop_mode=clone:stop={keyint - 1}," if first_frame else ""
    vf = (f"fps={fps},{hold}scale={width}:{height}:force_original_aspect_ratio=decrease,"
          f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p")
    if keyint > 1:
        vf += f",tpad=stop_mode=clone:stop={keyint - 1}"
    return [
        "-an", "-sn", "-dn", "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
        "-x264-params", f"sliced-threads=0:keyint={keyint}:min-keyint={keyint}:scenecut=0:aud=1:repeat-headers=1",
        "-b:v", str(bitrate), "-maxrate", str(bitrate), "-bufsize", str(bitrate), "-bf", "0",
        "-profile:v", "high",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
        "-f", "h264", "-",
    ]


def idle_input_args(width: int, height: int, fps: int, idle_clip: Optional[str]) -> List[str]:
    if idle_clip:
        return ["-i", idle_clip]
    return ["-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate={fps}"]


def encoder_cmd(input_args: List[str], width: int, height: int, fps: int, bitrate: int,
                seek: float = 0.0, seconds: Optional[float] = None, first_frame: bool = False) -> List[str]:
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin"]
    if seek > 0:
        cmd += ["-ss", f"{seek:.3f}"]
    cmd += input_args
    if seconds:
        cmd += ["-t", str(seconds)]
    return cmd + ["-threads", "2"] + encode_args(width, height, fps, bitrate, first_frame=first_frame)


def output_cmd(output: str, audio: bool) -> List[str]:
    """The one long-running process: FLV from this feed on stdin (H.264 copied; PCM, when the
    channel carries audio, encoded to AAC 48 kHz mono), published to go2rtc."""
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
           "-analyzeduration", "0", "-flv_metadata", "1",
           "-f", "flv", "-i", "pipe:0", "-map", "0:v:0"]
    if audio:
        cmd += ["-map", "0:a:0", "-c:a", "aac", "-ar", "48000", "-ac", "1", "-b:a", "64k"]
    cmd += ["-c:v", "copy"]
    if output.startswith("rtsp://"):
        cmd += ["-f", "rtsp", "-rtsp_transport", "tcp", output]
    else:  # tests: a file ffmpeg can write (MPEG-TS)
        cmd += ["-y", "-f", "mpegts", output]
    return cmd


# --------------------------------------------------------------------------- FLV
# The feed hands ffmpeg FLV, not raw H.264: a raw H.264 pipe has no timestamps, and ffmpeg 8's
# scheduler then holds the audio back forever (seen: stalled after 12 frames). FLV carries the
# feed's own clock: frame n at round(n * 1000 / fps) ms, audio by its sample count.
FLV_PCM_RATE = 44100  # FLV's PCM rates are 5.5/11/22/44 kHz; ffmpeg resamples to 48 kHz for AAC


def _amf_string(value: str) -> bytes:
    raw = value.encode()
    return len(raw).to_bytes(2, "big") + raw


def flv_header(audio: bool) -> bytes:
    return b"FLV\x01" + bytes([0x05 if audio else 0x01]) + (9).to_bytes(4, "big") + b"\x00\x00\x00\x00"


def flv_tag(tag_type: int, ts_ms: int, body: bytes) -> bytes:
    ts_ms = int(ts_ms) & 0xFFFFFFFF
    head = (bytes([tag_type]) + len(body).to_bytes(3, "big") + (ts_ms & 0xFFFFFF).to_bytes(3, "big")
            + bytes([ts_ms >> 24]) + b"\x00\x00\x00")
    return head + body + (11 + len(body)).to_bytes(4, "big")


def flv_metadata(width: int, height: int, fps: int, audio: bool) -> bytes:
    import struct

    fields = {"width": width, "height": height, "framerate": fps, "videocodecid": 7}
    if audio:
        fields.update({"audiocodecid": 3, "audiosamplerate": FLV_PCM_RATE, "audiosamplesize": 16, "stereo": 0})
    body = b"\x02" + _amf_string("onMetaData") + b"\x08" + len(fields).to_bytes(4, "big")
    for key, value in fields.items():
        body += _amf_string(key) + b"\x00" + struct.pack(">d", float(value))
    body += b"\x00\x00\x09"
    return flv_tag(18, 0, body)


def nal_units(au: bytes) -> List[bytes]:
    out, starts, i = [], [], 0
    while True:
        i = au.find(b"\x00\x00\x01", i)
        if i < 0:
            break
        starts.append(i + 3)
        i += 3
    for n, s in enumerate(starts):
        end = starts[n + 1] - 3 if n + 1 < len(starts) else len(au)
        nal = au[s:end]
        if n + 1 < len(starts):
            nal = nal.rstrip(b"\x00")  # trailing zero of the next 4-byte start code
        if nal:
            out.append(nal)
    return out


def avc_config(sps: bytes, pps: bytes) -> bytes:
    """AVCDecoderConfigurationRecord (FLV sequence header body after the 5-byte video header)."""
    return (bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1]) + len(sps).to_bytes(2, "big") + sps
            + b"\x01" + len(pps).to_bytes(2, "big") + pps)


class FlvWriter:
    """Access units + PCM -> FLV tags with the feed's own monotonic clock."""

    def __init__(self, width: int, height: int, fps: int, audio: bool) -> None:
        self.fps = fps
        self.audio = audio
        self.frames = 0
        self.samples = 0
        self._config: Optional[bytes] = None
        self._started = False
        self._meta = (width, height, fps, audio)

    def video(self, au: bytes, prefix: bytes = b"") -> bytes:
        """Tags for one access unit; `prefix` (tags of the same instant) goes after the header."""
        nals = [n for n in nal_units(au) if (n[0] & 0x1F) != 9]  # AUDs are not carried in FLV
        sps = next((n for n in nals if (n[0] & 0x1F) == 7), None)
        pps = next((n for n in nals if (n[0] & 0x1F) == 8), None)
        ts = int(round(self.frames * 1000 / self.fps))
        out = b""
        if not self._started:
            out += flv_header(self.audio) + flv_metadata(*self._meta)
            self._started = True
        out += prefix
        if sps and pps:
            config = avc_config(sps, pps)
            if config != self._config:  # identical encodes: sent once
                self._config = config
                out += flv_tag(9, ts, b"\x17\x00\x00\x00\x00" + config)
        key = any((n[0] & 0x1F) == 5 for n in nals)
        body = bytes([0x17 if key else 0x27, 1, 0, 0, 0]) + b"".join(len(n).to_bytes(4, "big") + n for n in nals)
        out += flv_tag(9, ts, body)
        self.frames += 1
        return out

    def pcm(self, data: bytes) -> bytes:
        """16-bit mono PCM at FLV_PCM_RATE."""
        ts = int(round(self.samples * 1000 / FLV_PCM_RATE))
        self.samples += len(data) // 2
        return flv_tag(8, ts, b"\x3e" + data)  # PCM little-endian, 44 kHz, 16 bit, mono


def cache_prefix(kind: str, name: str) -> str:
    """Start of every cache file name of one clip (or of the test pattern), whatever the channel:
    a readable part plus a hash of the exact name, so no clip's prefix matches another's."""
    readable = re.sub(r"[^A-Za-z0-9]+", "-", Path(name).stem).strip("-")[:40] or "x"
    return f"{kind}_{readable}-{hashlib.sha1(name.encode()).hexdigest()[:8]}_"


def cache_key(kind: str, name: str, identity: str, width: int, height: int, fps: int, bitrate: int) -> str:
    """Cache file stem of one encode. `identity` changes when the input file does (size, mtime)."""
    raw = "|".join([ENCODER_VERSION, kind, identity, f"{width}x{height}", str(fps), str(bitrate)])
    return (cache_prefix(kind, name) + f"{width}x{height}_{fps}_{bitrate}_"
            + hashlib.sha1(raw.encode()).hexdigest()[:10])


def clip_identity(path: Path) -> str:
    try:
        st = path.stat()
        return f"{path.name}|{st.st_size}|{int(st.st_mtime)}"
    except OSError:
        return path.name


# --------------------------------------------------------------------------- bitstream
def split_access_units(chunks: Iterator[bytes]) -> Iterator[bytes]:
    """Annex-B byte chunks -> access units, each starting at its access unit delimiter (AUD).
    Start-code emulation prevention guarantees 00 00 01 never occurs inside a NAL unit."""
    buf = bytearray()
    for chunk in chunks:
        buf += chunk
        while True:
            first = _find_aud(buf, 0)
            if first < 0:
                break
            if first:
                del buf[:first]  # bytes before the first AUD (none with x264 aud=1)
            nxt = _find_aud(buf, 4)
            if nxt < 0:
                break
            yield bytes(buf[:nxt])
            del buf[:nxt]
    first = _find_aud(buf, 0)
    if first >= 0 and len(buf) > first + 5:
        yield bytes(buf[first:])


def _find_aud(buf: bytearray, start: int) -> int:
    i = buf.find(AUD, start)
    if i < 0:
        return -1
    return i - 1 if i > 0 and buf[i - 1] == 0 else i  # include the 4th zero of a 00 00 00 01 start code


def nal_types(au: bytes) -> List[int]:
    out, i = [], 0
    while True:
        i = au.find(b"\x00\x00\x01", i)
        if i < 0 or i + 3 >= len(au):
            return out
        out.append(au[i + 3] & 0x1F)
        i += 3


def is_idr(au: bytes) -> bool:
    return 5 in nal_types(au)


def parameter_sets(au: bytes) -> List[bytes]:
    """SPS and PPS NAL units of an access unit (to compare two encodes)."""
    return [n for n in nal_units(au) if (n[0] & 0x1F) in (7, 8)]


def _read_chunks(f, size: int = 64 * 1024) -> Iterator[bytes]:
    while True:
        data = f.read(size)
        if not data:
            return
        yield data


def _popen(cmd: List[str], **kw) -> subprocess.Popen:
    """Children need no kill-on-exit hook: when go2rtc kills the feed, the output ffmpeg reads EOF
    on stdin and the encoders/decoders get EPIPE on stdout, so they all end with it."""
    return subprocess.Popen(cmd, **kw)


def _reap(proc: subprocess.Popen) -> None:
    """End a child without blocking the feed loop. An encoder or audio decoder being closed is
    usually blocked writing to its full stdout pipe (its reader thread has stopped), so SIGTERM
    alone does not end it and the old `wait(timeout=2)` held the feed for 2 s per process: up to
    8 s without a frame when a clip was stopped or replaced, while go2rtc drops an exec source
    that sends nothing for 15 s."""
    if proc.poll() is not None:
        return

    def run() -> None:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except Exception:
                pass

    threading.Thread(target=run, daemon=True).start()


# --------------------------------------------------------------------------- sources
class Source:
    """A run of access units starting with an IDR frame."""

    name = "source"
    frames_total: Optional[int] = None

    def get(self, timeout: float) -> Optional[bytes]:
        """Next access unit; None at the end. Raises queue.Empty when not ready within timeout."""
        raise NotImplementedError

    def ready(self) -> bool:
        return True

    def close(self) -> None:
        pass


class FileSource(Source):
    """Access units from a cached encode, optionally starting at the first IDR at/after a frame."""

    def __init__(self, path: Path, start_frame: int = 0, name: str = "file") -> None:
        self.name = name
        self._f = open(path, "rb")
        self._units = split_access_units(_read_chunks(self._f))
        self._first: Optional[bytes] = None
        index = 0
        for au in self._units:
            if index >= start_frame and is_idr(au):
                self._first = au
                break
            index += 1
        self.start_frame = index

    def get(self, timeout: float) -> Optional[bytes]:
        if self._first is not None:
            au, self._first = self._first, None
            return au
        return next(self._units, None)

    def close(self) -> None:
        try:
            self._f.close()
        except Exception:
            pass


class EncodeSource(Source):
    """A live encode (ffmpeg -> stdout), read by a thread into a small queue. The encoder is only
    as far ahead as the queue and the pipe allow, so it runs at real-time speed, not in a burst.
    With `cache`, a complete encode is kept (atomically) for the next time."""

    def __init__(self, cmd: List[str], fps: int, cache: Optional[Path] = None, name: str = "encode") -> None:
        self.name = name
        self.cache = cache
        self._q: "queue.Queue[Optional[bytes]]" = queue.Queue(maxsize=max(4, int(fps) * 2))
        self._peek: Optional[bytes] = None
        self._closed = False
        self._proc = _popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read(self) -> None:
        tmp = None
        if self.cache is not None:
            self.cache.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.cache.with_name(f".{self.cache.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                tmp = open(tmp_path, "wb")
            except OSError:
                tmp = None
        count = 0
        try:
            assert self._proc.stdout is not None
            for au in split_access_units(_read_chunks(self._proc.stdout)):
                if tmp is not None:
                    tmp.write(au)
                count += 1
                while not self._closed:
                    try:
                        self._q.put(au, timeout=0.5)
                        break
                    except queue.Full:
                        continue
                if self._closed:
                    break
        except Exception:
            pass
        finally:
            rc = self._proc.wait()
            if tmp is not None:
                tmp.close()
                if not self._closed and rc == 0 and count:
                    os.replace(tmp.name, self.cache)
                else:
                    try:
                        os.unlink(tmp.name)
                    except OSError:
                        pass
            if not self._closed:
                self._q.put(None)

    def ready(self) -> bool:
        if self._peek is None:
            try:
                self._peek = self._q.get_nowait()
            except queue.Empty:
                return False
        return True

    def get(self, timeout: float) -> Optional[bytes]:
        if self._peek is not None:
            au, self._peek = self._peek, None
            return au
        return self._q.get(timeout=timeout)

    def close(self) -> None:
        self._closed = True
        _reap(self._proc)
        # unblock the reader if it waits on a full queue
        try:
            while True:
                self._q.get_nowait()
        except queue.Empty:
            pass


class GopSource(Source):
    """A piece handed out in whole GOPs. An access unit leaves only once its GOP is complete
    (`gop` frames from an IDR, or the next IDR), and an incomplete GOP at the end of the piece is
    dropped: encode_args pads every piece with gop - 1 copies of its last frame, so that tail holds
    copies only. A piece therefore always ends on a GOP boundary, and the feed switches pieces only
    there (at_boundary), which keeps one IDR every `gop` frames in the output across switches.

    Costs one GOP of read-ahead: a live encode is ready once its first GOP is encoded."""

    def __init__(self, inner: Source, gop: int) -> None:
        self.inner = inner
        self.name = inner.name
        self.gop = max(1, int(gop))
        self.start_frame = getattr(inner, "start_frame", 0)
        self._gops: "deque[List[bytes]]" = deque()  # complete GOPs, not yet handed out
        self._building: List[bytes] = []
        self._current: "deque[bytes]" = deque()  # rest of the GOP being handed out
        self._ended = False

    def _pull(self, timeout: Optional[float]) -> bool:
        """Read until one more GOP is complete: True; False at the end of the piece. With timeout
        None only what is there already (non-blocking). Raises queue.Empty when the inner source
        has nothing in time; what was read so far is kept for the next call."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if len(self._building) >= self.gop:
                self._gops.append(self._building)
                self._building = []
                return True
            if self._ended:
                self._building = []  # incomplete last GOP: padding copies (see encode_args)
                return False
            if deadline is None:
                if not self.inner.ready():
                    raise queue.Empty
                au = self.inner.get(0.0)
            else:
                au = self.inner.get(max(0.0, deadline - time.monotonic()))
            if au is None:
                self._ended = True
                continue
            if is_idr(au):
                if self._building:  # shorter GOP than expected: complete at the next IDR
                    self._gops.append(self._building)
                    self._building = [au]
                    return True
            elif not self._building:
                continue  # never start a GOP without its IDR
            self._building.append(au)

    def ready(self) -> bool:
        if self._current or self._gops:
            return True
        try:
            return self._pull(None)
        except queue.Empty:
            return False

    def get(self, timeout: float) -> Optional[bytes]:
        if not self._current:
            if not self._gops and not self._pull(timeout):
                return None
            self._current = deque(self._gops.popleft())
        return self._current.popleft()

    def at_boundary(self) -> bool:
        """True when the next access unit starts a GOP (or the piece is over)."""
        return not self._current

    def close(self) -> None:
        self.inner.close()


class ChainSource(Source):
    """Pieces played one after the other: the first-frame hold (`holds` one-GOP pieces), then the
    clip. Parts are Sources or factories (made when their turn comes). Every part is a GopSource,
    so the chain switches parts and ends on GOP boundaries. `holding`: the last access unit handed
    out came from the hold."""

    def __init__(self, parts: List, holds: int, name: str = "clip") -> None:
        self.name = name
        self._parts = list(parts)
        self._holds = holds
        self._idx = 0
        self.holding = holds > 0

    def _current(self) -> Optional[Source]:
        if self._idx >= len(self._parts):
            return None
        part = self._parts[self._idx]
        if not isinstance(part, Source):
            part = self._parts[self._idx] = part()
        return part

    def ready(self) -> bool:
        cur = self._current()
        return True if cur is None else cur.ready()

    def get(self, timeout: float) -> Optional[bytes]:
        while True:
            cur = self._current()
            if cur is None:
                return None
            au = cur.get(timeout)
            if au is not None:
                self.holding = self._idx < self._holds
                return au
            cur.close()
            self._idx += 1

    def at_boundary(self) -> bool:
        cur = self._current() if self._idx < len(self._parts) and isinstance(self._parts[self._idx], Source) else None
        at = getattr(cur, "at_boundary", None)
        return True if at is None else bool(at())

    def close(self) -> None:
        for part in self._parts[self._idx:]:
            if isinstance(part, Source):
                part.close()
        self._idx = len(self._parts)


class PcmSource:
    """A clip's audio as 48 kHz mono s16le, buffered by a thread (at most ~2 s ahead)."""

    def __init__(self, clip: str, seek: float = 0.0) -> None:
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin"]
        if seek > 0:
            cmd += ["-ss", f"{seek:.3f}"]
        cmd += ["-i", clip, "-vn", "-ac", "1", "-ar", str(FLV_PCM_RATE), "-f", "s16le", "-"]
        self._buf = bytearray()
        self._lock = threading.Condition()
        self._closed = False
        self._proc = _popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        limit = FLV_PCM_RATE * 2 * 2
        assert self._proc.stdout is not None
        while not self._closed:
            data = self._proc.stdout.read(8192)
            if not data:
                break
            with self._lock:
                self._buf += data
                while len(self._buf) > limit and not self._closed:
                    self._lock.wait(0.5)

    def take(self, nbytes: int) -> bytes:
        with self._lock:
            out = bytes(self._buf[:nbytes])
            del self._buf[:nbytes]
            self._lock.notify_all()
        return out + b"\x00" * (nbytes - len(out))

    def close(self) -> None:
        self._closed = True
        with self._lock:
            self._lock.notify_all()
        _reap(self._proc)


# --------------------------------------------------------------------------- control
def read_json(path: Path) -> Dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_json(path: Path, data: Dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def hold_seconds(value) -> int:
    """A request's first-frame hold in whole seconds (= whole GOPs): rounded up, 0..MAX_HOLD_S."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value <= 0:
        return 0
    return min(MAX_HOLD_S, int(-(-float(value) // 1)))


def clip_plan(control: Dict, channel: int, now: float) -> Optional[Tuple[str, float, bool, int]]:
    """(clip file name, start offset in seconds, loop, hold seconds) this channel should play for a
    control document, or None for idle. The clip's timeline starts `hold` seconds after playAt
    (first-frame hold). A feed that (re)starts while a clip plays joins where the others are: in
    the hold with the rest of it, or in the clip at its current position, so channels stay in
    step."""
    clip = control.get("clip")
    if not clip:
        return None
    channels = control.get("channels")
    if isinstance(channels, list) and channel not in channels:
        return None
    loop = bool(control.get("loop"))
    try:
        offset = max(0.0, now - float(control.get("playAt") or now))
    except (TypeError, ValueError):
        offset = 0.0
    duration = control.get("duration")
    duration = float(duration) if isinstance(duration, (int, float)) and duration > 0 else None
    hold = hold_seconds(control.get("hold"))
    if offset < 2.0:
        return clip, 0.0, loop, hold
    if offset < hold:
        rest = int(round(hold - offset))
        if rest > 0:
            return clip, 0.0, loop, rest
    offset = max(0.0, offset - hold)
    if duration:
        if loop:
            offset = offset % duration
        elif offset >= duration:
            return None
    return clip, offset, loop, 0


class Feed:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.media = Path(args.media)
        self.clips_dir = self.media / "clips"
        self.cache_dir = self.media / "player" / "cache"
        self.control_path = self.media / "player" / "control" / f"{args.camera}.json"
        self.status_path = self.media / "player" / "status" / f"{args.camera}_{args.channel}.json"
        self.fps = int(args.fps)
        self.w, self.h, self.bitrate = int(args.width), int(args.height), int(args.bitrate)
        self.audio = bool(args.audio)
        self.samples_per_frame = FLV_PCM_RATE / self.fps
        self._sample_debt = 0.0
        self.source: Optional[Source] = None
        self.gop = gop_frames(self.fps)
        self.pending: Optional[Source] = None
        self.pending_kind: Optional[str] = None  # "clip" or "idle": switched to at the next GOP boundary
        self.pending_pcm: Optional[PcmSource] = None
        self.pcm: Optional[PcmSource] = None
        self.state = "idle"
        self.clip: Optional[str] = None
        self.loop = False
        self.seq = None
        self.applied_mtime = None
        self.clip_started: Optional[float] = None
        self.clip_frames = 0
        self.hold = 0  # first-frame hold of the clip that plays (s)
        self.holding = False  # its hold is on screen now
        self.clip_offset = 0.0
        self.frames = 0
        self.last_error = ""
        self._stop = False

    # --- sources -------------------------------------------------------------
    def _idle_source(self) -> Source:
        idle_clip = None
        if self.args.idle_clip:
            p = self.clips_dir / self.args.idle_clip
            idle_clip = str(p) if p.is_file() else None
        name = self.args.idle_clip if idle_clip else "testsrc2"
        ident = clip_identity(Path(idle_clip)) if idle_clip else "testsrc2"
        cache = self.cache_dir / (cache_key("idle", name, ident, self.w, self.h, self.fps, self.bitrate) + ".h264")
        if cache.is_file():
            return GopSource(FileSource(cache, name="idle"), self.gop)
        seconds = None if idle_clip else IDLE_LOOP_SECONDS
        cmd = encoder_cmd(idle_input_args(self.w, self.h, self.fps, idle_clip), self.w, self.h, self.fps,
                          self.bitrate, seconds=seconds)
        return GopSource(EncodeSource(cmd, self.fps, cache=cache, name="idle"), self.gop)

    def _clip_source(self, clip: str, offset: float) -> Source:
        path = self.clips_dir / clip
        cache = self.cache_dir / (cache_key("clip", clip, clip_identity(path), self.w, self.h, self.fps, self.bitrate)
                                  + ".h264")
        if cache.is_file():
            return GopSource(FileSource(cache, start_frame=int(offset * self.fps), name="clip"), self.gop)
        cmd = encoder_cmd(["-i", str(path)], self.w, self.h, self.fps, self.bitrate, seek=offset)
        return GopSource(EncodeSource(cmd, self.fps, cache=cache if offset == 0 else None, name="clip"), self.gop)

    def _hold_source(self, clip: str) -> Source:
        """One GOP of the clip's first frame (IDR + P copies); the hold plays it once per second."""
        path = self.clips_dir / clip
        cache = self.cache_dir / (cache_key("hold", clip, clip_identity(path), self.w, self.h, self.fps, self.bitrate)
                                  + ".h264")
        if cache.is_file():
            return GopSource(FileSource(cache, name="hold"), self.gop)
        cmd = encoder_cmd(["-i", str(path)], self.w, self.h, self.fps, self.bitrate, first_frame=True)
        return GopSource(EncodeSource(cmd, self.fps, cache=cache, name="hold"), self.gop)

    def _drop_pending(self) -> None:
        for s in (self.pending, self.pending_pcm):
            if s is not None:
                s.close()
        self.pending, self.pending_pcm, self.pending_kind = None, None, None

    def _set_idle(self, keep_pending: bool = False) -> None:
        """Idle loop from the next frame on (start, a stalled source, the end of a clip). Mid-GOP
        only when the old source broke; a clip that ended did so on a GOP boundary."""
        for s in (self.source, self.pcm):
            if s is not None:
                s.close()
        if not keep_pending or self.pending_kind != "clip":
            self._drop_pending()
        self.pcm = None
        self.source = self._idle_source()
        self.state, self.clip, self.clip_started, self.clip_frames = "idle", None, None, 0
        self.hold, self.holding = 0, False

    def _request_idle(self) -> None:
        """Back to idle (stop): the clip plays on to the end of its current GOP."""
        if self.state == "idle":
            self._drop_pending()  # a clip that has not started yet is simply dropped
            return
        if self.pending_kind == "idle":
            return
        self._drop_pending()
        self.pending, self.pending_kind = self._idle_source(), "idle"
        self.pending_since = time.monotonic()

    def _start_clip(self, clip: str, offset: float, loop: bool, hold: int = 0) -> None:
        if not (self.clips_dir / clip).is_file() or "/" in clip or clip.startswith("."):
            self.last_error = f"clip not found: {clip}"
            self._request_idle()
            return
        self._drop_pending()
        source = self._clip_source(clip, offset)
        if hold > 0:  # first hold GOP and the clip start encoding now; later hold GOPs replay the cache
            parts = [self._hold_source(clip)] + [lambda: self._hold_source(clip)] * (hold - 1) + [source]
            source = ChainSource(parts, holds=hold)
        self.pending, self.pending_kind = source, "clip"
        self.pending_hold = hold
        self.pending_pcm = PcmSource(str(self.clips_dir / clip), offset) if self.audio else None
        self.pending_clip, self.pending_loop, self.pending_offset = clip, loop, offset
        self.pending_since = time.monotonic()

    def _promote_pending(self) -> None:
        """Switch to the pending piece. Called on a GOP boundary only, so the output keeps one
        IDR every `gop` frames."""
        old = (self.source, self.pcm)
        kind = self.pending_kind
        self.source, self.pcm = self.pending, self.pending_pcm
        self.pending, self.pending_pcm, self.pending_kind = None, None, None
        for s in old:
            if s is not None:
                s.close()
        if kind == "idle":
            self.state, self.clip, self.loop, self.clip_started, self.clip_frames = "idle", None, False, None, 0
            self.hold, self.holding = 0, False
            return
        self.state, self.clip, self.loop = "clip", self.pending_clip, self.pending_loop
        self.hold, self.holding = self.pending_hold, self.pending_hold > 0
        self.clip_offset = self.pending_offset
        self.clip_started = None if self.holding else time.time() - self.pending_offset
        self.clip_frames = 0

    def _at_boundary(self) -> bool:
        at = getattr(self.source, "at_boundary", None)
        return self.source is None or at is None or bool(at())

    # --- control -------------------------------------------------------------
    def poll_control(self) -> None:
        try:
            mtime = self.control_path.stat().st_mtime_ns
        except OSError:
            mtime = None
        if mtime == self.applied_mtime:
            return
        self.applied_mtime = mtime
        control = read_json(self.control_path) if mtime is not None else {}
        seq = control.get("seq")
        if seq == self.seq and self.seq is not None:
            return
        self.seq = seq
        plan = clip_plan(control, self.args.channel, time.time())
        if plan is None:
            self._request_idle()
        else:
            self._start_clip(*plan)
        self.write_status()

    def write_status(self) -> None:
        try:
            write_json(self.status_path, {
                "pid": os.getpid(), "camera": self.args.camera, "channel": self.args.channel,
                "state": self.state, "clip": self.clip, "loop": self.loop, "seq": self.seq,
                "clipStartedAt": self.clip_started, "clipFrames": self.clip_frames,
                "hold": self.hold, "holding": self.holding,
                "pending": getattr(self, "pending_clip", None) if self.pending_kind == "clip" else None,
                "frames": self.frames, "fps": self.fps, "size": [self.w, self.h], "bitrate": self.bitrate,
                "audio": self.audio, "lastError": self.last_error, "updatedAt": time.time(),
            })
        except OSError:
            pass

    # --- main loop -----------------------------------------------------------
    def _next_unit(self) -> bytes:
        """The next access unit to send. Pieces change only on GOP boundaries: a new clip (or a
        stop) waits for the end of the current GOP, a piece ends on one (GopSource)."""
        if self.pending is not None:
            if self.pending.ready():
                if self._at_boundary():
                    self._promote_pending()
            elif self.pending_kind == "clip" and time.monotonic() - self.pending_since > CLIP_STALL_S:
                self.last_error = f"clip {self.pending_clip} did not start"
                self._drop_pending()
        while True:
            if self.source is None:
                self._set_idle()
            try:
                au = self.source.get(timeout=CLIP_STALL_S if self.state == "clip" else 30.0)
            except queue.Empty:
                self.last_error = f"{self.source.name} stalled"
                self._set_idle(keep_pending=True)
                continue
            if au is not None:
                if self.holding and not getattr(self.source, "holding", False):
                    self.holding = False  # the hold is over: the clip's own timeline starts now
                    self.clip_started = time.time() - self.clip_offset
                return au
            # end of a piece: always on a GOP boundary
            if self.pending is not None and (self.pending_kind == "idle" or self.pending.ready()):
                self._promote_pending()
            elif self.state == "clip" and self.loop:
                clip = self.clip
                self.source.close()
                if self.pcm is not None:
                    self.pcm.close()
                self.source = self._clip_source(clip, 0.0)  # a loop restart does not hold again
                self.pcm = PcmSource(str(self.clips_dir / clip)) if self.audio else None
                self.clip_started, self.clip_frames, self.holding, self.clip_offset = time.time(), 0, False, 0.0
            elif self.state == "clip":
                self._set_idle(keep_pending=True)
                self.write_status()
            else:
                self.source.close()
                self.source = self._idle_source()

    def _pcm_bytes(self) -> bytes:
        self._sample_debt += self.samples_per_frame
        n = int(self._sample_debt)
        self._sample_debt -= n
        if self.state == "clip" and self.pcm is not None and not self.holding:
            return self.pcm.take(n * 2)
        return b"\x00" * (n * 2)

    def run(self) -> int:
        out = _popen(output_cmd(self.args.output, self.audio), stdin=subprocess.PIPE)
        assert out.stdin is not None
        fd = out.stdin.fileno()
        try:
            import fcntl

            fcntl.fcntl(fd, 1031, 1 << 20)  # F_SETPIPE_SZ: a keyframe fits in the pipe
        except Exception:
            pass
        flv = FlvWriter(self.w, self.h, self.fps, self.audio)
        self._set_idle()
        self.poll_control()
        t0 = None
        sent = 0
        last_poll = last_status = 0.0
        try:
            while not self._stop:
                now = time.monotonic()
                if now - last_poll >= CONTROL_POLL_S:
                    last_poll = now
                    self.poll_control()
                au = self._next_unit()
                now = time.monotonic()
                if t0 is None:
                    t0, sent = now, 0
                due = t0 + sent / self.fps
                if now < due:
                    time.sleep(due - now)
                elif now - due > RESYNC_AFTER_S:
                    t0, sent = now, 0  # after a stall: carry on from now, no burst to catch up
                # audio first: ffmpeg's short probe then sees both streams in the first tags
                data = flv.pcm(self._pcm_bytes()) if self.audio else b""
                data = flv.video(au, prefix=data)
                _write_all(fd, data)
                sent += 1
                self.frames += 1
                if self.state == "clip":
                    self.clip_frames += 1
                if now - last_status >= STATUS_EVERY_S:
                    last_status = now
                    self.write_status()
                if self.args.max_frames and self.frames >= self.args.max_frames:
                    break
        except (BrokenPipeError, OSError):
            pass
        finally:
            for s in (self.source, self.pending):
                if s is not None:
                    s.close()
            for p in (self.pcm, self.pending_pcm):
                if p is not None:
                    p.close()
            try:
                out.stdin.close()
            except Exception:
                pass
            try:
                out.wait(timeout=5)
            except Exception:
                out.kill()
            self.state = "stopped"
            self.write_status()
        return 0


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--media", required=True, help="media folder (clips/, player/)")
    p.add_argument("--camera", required=True, help="camera MAC (control/status file names)")
    p.add_argument("--channel", type=int, required=True)
    p.add_argument("--width", type=int, required=True)
    p.add_argument("--height", type=int, required=True)
    p.add_argument("--fps", type=int, required=True)
    p.add_argument("--bitrate", type=int, required=True)
    p.add_argument("--audio", action="store_true", help="carry an AAC track (clip audio, else silence)")
    p.add_argument("--idle-clip", default="", help="clip to loop when idle instead of the test pattern")
    p.add_argument("--max-frames", type=int, default=0, help="stop after this many frames (tests)")
    p.add_argument("--ffmpeg", default="", help="ffmpeg binary (default: ffmpeg on PATH)")
    p.add_argument("--output", required=True, help="go2rtc's {output} (rtsp://...) or a file for tests")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    global FFMPEG
    args = parse_args(argv)
    if args.ffmpeg:
        FFMPEG = args.ffmpeg
    feed = Feed(args)

    def _term(*_):
        feed._stop = True
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    return feed.run()


if __name__ == "__main__":
    sys.exit(main())
