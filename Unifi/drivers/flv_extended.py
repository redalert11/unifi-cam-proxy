"""Rewrite a plain FLV byte stream (ffmpeg -f flv) into Protect's extended liveFLV layout.

Protect 7.x media server (port 7550, "InboundLiveFLVProtocol") expects every tag, from the
initial onMetaData on, to be FOLLOWED by a 16-byte block that describes that tag:

    tag (11-byte header + body + 4-byte PreviousTagSize), then
    clock rate   u32 BE   90000 for video and script tags, 48000 for audio (AAC and Opus)
    reserved     8 bytes  zero (as sent by real cameras)
    timestamp    u32 BE   the tag's time in clock-rate ticks

Source: capture of a real G4 Dome reconnecting to Protect 7.3.74 (the "G4 capture", see docs/simulation.md).
Paired with the tag before it, every block in that capture has the right clock for the tag type
and ticks = (tag ms + one constant) x rate; paired with the tag after it, video gets 48 kHz
blocks and AAC 90 kHz ones. Without the blocks the media server reads a tag header as a block and
drops the stream ("Unexpected CTS value received from camera ... clockrate=151039802").

The proxy used to send each block BEFORE its tag, so the media server stamped every tag with the
next tag's block. Live view hardly notices (neighbouring tags have similar times), but the
recorder does: AAC frames got the Opus slot times (a 20 ms grid for 21.3 ms frames) or, when a
video tag came next, a 90 kHz time; the AAC track in the segment went backwards and the recorder
dropped every segment of a camera with real audio ("UbvIoAppend::AppendPartition ... content
verification failed: Bad message", Driveway, 2026-11-29).
"""
from __future__ import annotations

import struct
import time
from collections import deque
from typing import Callable, Deque, Dict, List, Optional, Tuple

VIDEO_CLOCK = 90000
AUDIO_CLOCK = 48000
TAG_AUDIO = 0x08
TAG_VIDEO = 0x09
_FLV_HEADER_LEN = 13  # 9-byte header + PreviousTagSize0
CODEC_AVC = 7
# A real H.264 SPS is at least 8 bytes. go2rtc's FLV output for sources that don't announce
# SPS/PPS up front (e.g. tapo://) starts with a 7-byte placeholder (67 42 00 0a f8 41 a2,
# Baseline L1.0) and sends the real SPS/PPS in-band with the first keyframe. Protect's media
# server rejects the placeholder ("Invalid SPS/PPS lengths") and drops the connection.
MIN_SPS_LEN = 8


def ext_block(clock_rate: int, ticks: int) -> bytes:
    return clock_rate.to_bytes(4, "big") + bytes(8) + (ticks & 0xFFFFFFFF).to_bytes(4, "big")


def parse_avcc(avcc: bytes) -> Tuple[Optional[bytes], Optional[bytes], int]:
    """Return (first SPS, first PPS, NALU length size) from an AVCDecoderConfigurationRecord."""
    try:
        length_size = (avcc[4] & 0x03) + 1
        n_sps = avcc[5] & 0x1F
        pos = 6
        sps = None
        for _ in range(n_sps):
            ln = int.from_bytes(avcc[pos:pos + 2], "big")
            sps = sps or avcc[pos + 2:pos + 2 + ln]
            pos += 2 + ln
        n_pps = avcc[pos]
        pos += 1
        pps = None
        for _ in range(n_pps):
            ln = int.from_bytes(avcc[pos:pos + 2], "big")
            pps = pps or avcc[pos + 2:pos + 2 + ln]
            pos += 2 + ln
        return sps, pps, length_size
    except IndexError:
        return None, None, 4


def build_avcc(sps: bytes, pps: bytes) -> bytes:
    return (
        bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1])
        + len(sps).to_bytes(2, "big") + sps
        + b"\x01" + len(pps).to_bytes(2, "big") + pps
    )


def inband_sps_pps(nalus: bytes, length_size: int) -> Tuple[Optional[bytes], Optional[bytes]]:
    """Find SPS (type 7) and PPS (type 8) among length-prefixed NAL units."""
    sps = pps = None
    pos = 0
    while pos + length_size <= len(nalus):
        ln = int.from_bytes(nalus[pos:pos + length_size], "big")
        pos += length_size
        nal = nalus[pos:pos + ln]
        pos += ln
        if not nal:
            continue
        kind = nal[0] & 0x1F
        if kind == 7 and sps is None:
            sps = nal
        elif kind == 8 and pps is None:
            pps = nal
    return sps, pps


# Protect's live view relay opens each viewer with {"cmd":"play","params":{"audiocodec":"opus"}}
# and hangs up after ~2 s when the stream carries no Opus (viewer dropped and retried forever).
# A real G4 sends Opus as FLV tag type 10 on the 48 kHz clock (G4 capture): one header tag
# with body cf 00 03 00, then one raw Opus packet per 20 ms. We send silence the same way.
TAG_OPUS = 0x0A
OPUS_HEADER_BODY = bytes.fromhex("cf000300")
OPUS_SILENCE = b"\xf8\xff\xfe"  # TOC: CELT fullband 20 ms mono, then a silent frame
OPUS_FRAME_MS = 20
# Real Opus packets queue up (source audio, see source_audio.py). If more than this many are
# waiting, the oldest are dropped so audio stays close to the video.
OPUS_QUEUE_MAX = 50  # 1 s
OPUS_QUEUE_KEEP = 10


TAG_SCRIPT = 0x12
# A real G4 Dome sends onMpma (tag timestamp 0) and onClockSync (streamClock = the keyframe's
# timestamp, same streamClockBase, wallClock = now) immediately before EVERY keyframe
# (real-camera capture: ... A, S onMpma, S onClockSync@1869, V keyframe@1869, ...). A new viewer
# starts at that sync point. Sent only at stream start, viewers that re-open or join a stream
# another device watches were dropped every ~2 s (#30); sent on a 1 s timer unrelated to the
# keyframes (#30), they started slowly and the phone failed to re-join.


def _amf0_object(fields: Dict[str, float]) -> bytes:
    out = bytearray(b"\x03")
    for key, value in fields.items():
        k = key.encode()
        out += len(k).to_bytes(2, "big") + k + b"\x00" + struct.pack(">d", float(value))
    out += b"\x00\x00\x09"
    return bytes(out)


def clocksync_body(stream_clock_ms: int, base_ms: int, wall_ms: int) -> bytes:
    name = b"onClockSync"
    return (
        b"\x02" + len(name).to_bytes(2, "big") + name
        + _amf0_object({"streamClock": stream_clock_ms, "streamClockBase": base_ms, "wallClock": wall_ms})
    )


def with_timestamp(tag: bytes, ts_ms: int) -> bytes:
    """Copy of an FLV tag with its timestamp replaced."""
    ts_ms &= 0xFFFFFFFF
    return tag[:4] + (ts_ms & 0xFFFFFF).to_bytes(3, "big") + bytes([(ts_ms >> 24) & 0xFF]) + tag[8:]


# NAL types a real G4 never sends inside frames: SPS (7), PPS (8), access unit delimiter (9).
# Its keyframes carry only the IDR slice (real-camera capture: every keyframe = [5]); SPS/PPS
# come once in the AVC sequence header. go2rtc's FLV repeats SPS/PPS in each keyframe.
STRIP_NAL_TYPES = (7, 8, 9)


def strip_param_nals(body: bytes, length_size: int = 4) -> bytes:
    """AVC NALU video tag body without SPS/PPS/AUD NAL units (unchanged if nothing to strip)."""
    if len(body) < 5 or (body[0] & 0x0F) != CODEC_AVC or body[1] != 1:
        return body
    pos, keep, dropped = 5, [], False
    while pos + length_size <= len(body):
        ln = int.from_bytes(body[pos:pos + length_size], "big")
        nal = body[pos:pos + length_size + ln]
        if ln and (body[pos + length_size] & 0x1F) in STRIP_NAL_TYPES:
            dropped = True
        else:
            keep.append(nal)
        pos += length_size + ln
    if not dropped or not keep:
        return body
    return body[:5] + b"".join(keep)


def build_tag(tag_type: int, ts_ms: int, body: bytes) -> bytes:
    size = len(body)
    head = (
        bytes([tag_type]) + size.to_bytes(3, "big")
        + (ts_ms & 0xFFFFFF).to_bytes(3, "big") + bytes([(ts_ms >> 24) & 0xFF])
        + bytes(3)
    )
    return head + body + (11 + size).to_bytes(4, "big")


class ExtendedFlvRewriter:
    """Feed plain FLV bytes in, get extended-layout bytes out (audio and video tags only).

    The FLV file header and ffmpeg's own script tags (onMetaData) are dropped: the proxy sends
    its own bootstrap first. ``base_ticks`` is the 90 kHz time of tag timestamp 0, matching the
    value used in the bootstrap's blocks.
    """

    def __init__(
        self,
        base_ticks: int = 0,
        silent_opus: bool = True,
        sync_on_keyframe: bool = True,
        strip_inband_params: bool = True,
        wall_clock_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        onmpma_tag: bytes = b"",
    ) -> None:
        self._buf = bytearray()
        self._header_done = False
        self._first_ts: int | None = None
        self.base_ticks = base_ticks
        self.tags_out = 0
        # Set when the source's AVC sequence header was a placeholder: video is held back
        # until a keyframe with in-band SPS/PPS lets us send a real one.
        self._await_avcc = False
        self._nalu_len = 4
        self.avcc_rebuilt = False
        self.silent_opus = silent_opus
        # onMpma + onClockSync before each keyframe (the bootstrap sent both at stream time 0).
        self.sync_on_keyframe = sync_on_keyframe
        self.strip_inband_params = strip_inband_params
        self._wall_clock_ms = wall_clock_ms
        self.onmpma_tag = onmpma_tag  # complete FLV script tag (from the bootstrap builder)
        self.clocksyncs_out = 0
        self.last_sync: Optional[Tuple[int, int]] = None  # (stream ms, wall ms) of the last onClockSync
        self._opus_next_ms: Optional[int] = None  # next 20 ms slot (stream time) to fill
        self._opus_header_sent = False
        self.opus_out = 0
        self._opus_queue: Deque[bytes] = deque()
        self.opus_real_out = 0
        self.opus_silent_out = 0
        self.opus_dropped = 0

    def push_opus(self, packet: bytes) -> None:
        """Queue a real 20 ms Opus packet; it replaces silence in the next free slot."""
        self._opus_queue.append(packet)
        if len(self._opus_queue) > OPUS_QUEUE_MAX:
            while len(self._opus_queue) > OPUS_QUEUE_KEEP:
                self._opus_queue.popleft()
                self.opus_dropped += 1

    def _opus_header(self) -> List[bytes]:
        """The Opus header tag (stream time 0), once."""
        if not self.silent_opus or self._opus_header_sent:
            return []
        self._opus_header_sent = True
        return [build_tag(TAG_OPUS, 0, OPUS_HEADER_BODY), ext_block(AUDIO_CLOCK, self._ticks_rel(0, AUDIO_CLOCK))]

    def _opus_tags(self, rel: int) -> List[bytes]:
        """Extended-layout Opus tags (header first) covering stream time up to rel ms."""
        if not self.silent_opus:
            return []
        out: List[bytes] = self._opus_header()
        if self._opus_next_ms is None:
            self._opus_next_ms = rel
        while self._opus_next_ms <= rel:
            slot = self._opus_next_ms
            if self._opus_queue:
                body = self._opus_queue.popleft()
                self.opus_real_out += 1
            else:
                body = OPUS_SILENCE
                self.opus_silent_out += 1
            out.append(build_tag(TAG_OPUS, slot, body))
            out.append(ext_block(AUDIO_CLOCK, self._ticks_rel(slot, AUDIO_CLOCK)))
            self._opus_next_ms += OPUS_FRAME_MS
            self.opus_out += 1
        return out

    def _sync_tags(self, rel: int) -> List[bytes]:
        """onMpma then onClockSync, sent right before a keyframe at stream time rel ms."""
        if not self.sync_on_keyframe:
            return []
        self.clocksyncs_out += 1
        # Remember the mapping Protect just got: stream time (base + rel ms) <-> wall time.
        # Camera events must be stamped on this clock (clockStream), as a real camera does.
        self.last_sync = (self.base_ticks // 90 + rel, self._wall_clock_ms())
        out: List[bytes] = []
        block = ext_block(VIDEO_CLOCK, self._ticks_rel(rel, VIDEO_CLOCK))  # script tags: 90 kHz (G4)
        if self.onmpma_tag:
            out += [with_timestamp(self.onmpma_tag, 0), block]
        out += [build_tag(TAG_SCRIPT, rel, clocksync_body(rel, self.base_ticks // 90, self._wall_clock_ms())), block]
        return out

    def _strip(self, tag: bytes) -> bytes:
        body = tag[11:-4]
        new = strip_param_nals(body, self._nalu_len)
        if new is body:
            return tag
        ts = int.from_bytes(tag[4:7], "big") | (tag[7] << 24)
        return build_tag(tag[0], ts, new)

    @staticmethod
    def _is_codec_header(tag: bytes) -> bool:
        """AVC or AAC sequence header (codec config, not a frame)."""
        if len(tag) <= 12:
            return False
        if tag[0] == TAG_VIDEO:
            return (tag[11] & 0x0F) == CODEC_AVC and tag[12] == 0
        return tag[0] == TAG_AUDIO and (tag[11] >> 4) == 10 and tag[12] == 0

    @staticmethod
    def _is_keyframe(tag: bytes) -> bool:
        return len(tag) > 13 and tag[0] == TAG_VIDEO and (tag[11] >> 4) == 1 and tag[12] == 1

    def _ticks_rel(self, rel_ms: int, clock: int) -> int:
        return self.base_ticks * clock // VIDEO_CLOCK + rel_ms * clock // 1000

    def _video_tags(self, tag: bytes, ts: int) -> List[bytes]:
        """Tags to emit for one source video tag (fixing a placeholder sequence header)."""
        body = tag[11:-4]
        if len(body) < 5 or (body[0] & 0x0F) != CODEC_AVC:
            return [tag]
        packet_type = body[1]
        if packet_type == 0:  # AVC sequence header
            sps, pps, self._nalu_len = parse_avcc(body[5:])
            # Only a header that parses and carries a too-short SPS is a placeholder;
            # anything else is passed on unchanged.
            if sps is not None and len(sps) < MIN_SPS_LEN:
                self._await_avcc = True
                return []
            self._await_avcc = False
            return [tag]
        if not self._await_avcc:
            return [tag]
        if packet_type != 1 or (body[0] >> 4) != 1:  # wait for a keyframe
            return []
        sps, pps = inband_sps_pps(body[5:], self._nalu_len)
        if sps is None or pps is None or len(sps) < MIN_SPS_LEN:
            return []
        self._await_avcc = False
        self.avcc_rebuilt = True
        seq = build_tag(TAG_VIDEO, ts, bytes([0x17, 0, 0, 0, 0]) + build_avcc(sps, pps))
        return [seq, tag]

    def feed(self, data: bytes) -> bytes:
        self._buf.extend(data)
        out: List[bytes] = []
        if not self._header_done:
            idx = self._buf.find(b"FLV")
            if idx < 0:
                if len(self._buf) > 1024:
                    del self._buf[:-2]
                return b""
            if len(self._buf) < idx + _FLV_HEADER_LEN:
                return b""
            del self._buf[: idx + _FLV_HEADER_LEN]
            self._header_done = True
        while len(self._buf) >= 11:
            tag_type = self._buf[0]
            size = int.from_bytes(self._buf[1:4], "big")
            end = 11 + size + 4
            if len(self._buf) < end:
                break
            tag = bytes(self._buf[:end])
            del self._buf[:end]
            if tag_type not in (TAG_AUDIO, TAG_VIDEO):
                continue
            ts = int.from_bytes(tag[4:7], "big") | (tag[7] << 24)
            if tag_type == TAG_VIDEO:
                emit = self._video_tags(tag, ts)
            else:
                emit = [tag]
            # Every audio tag, the AAC sequence header too, gets a 48 kHz block (G4 capture).
            clock = VIDEO_CLOCK if tag_type == TAG_VIDEO else AUDIO_CLOCK
            if emit:
                # The stream timeline (rel 0) starts at the first audio or video FRAME, not at the
                # codec headers: a forwarder on a warm reader gets the codec headers (ts 0) and
                # then the cached keyframe at the reader's current time (e.g. 29760 ms after the
                # reader started). Anchored at the headers, the keyframe went out at 29.76 s and
                # the Opus track was filled with 1488 silent packets at once to catch up (Protect:
                # "Video frame wc ... last audio frame wc ... diff > 1000 ms").
                if self._first_ts is None and not self._is_codec_header(tag):
                    self._first_ts = ts
                if self._first_ts is None:
                    out.extend(self._opus_header())
                else:
                    # Fill Opus slots up to this tag's time before every audio/video tag: the
                    # media server checks AAC and Opus as one audio timeline ("Backward timestamp
                    # ... on audio track"), and AAC can run ahead of the first video keyframe.
                    out.extend(self._opus_tags(max(0, ts - self._first_ts)))
            rel = max(0, ts - self._first_ts) if self._first_ts is not None else 0
            if self.strip_inband_params and tag_type == TAG_VIDEO:
                emit = [self._strip(t) for t in emit]
            for t in emit:
                if self._is_keyframe(t):
                    out.extend(self._sync_tags(rel))
                # Tag timestamps start at 0 so they match onClockSync's streamClock and the
                # block ticks ((streamClockBase + streamClock) * 90), as on a real camera.
                # The block comes right after the tag it describes.
                out.append(with_timestamp(t, rel))
                out.append(ext_block(clock, self._ticks_rel(rel, clock)))
                self.tags_out += 1
        return b"".join(out)
