"""onMpma + onClockSync right before every keyframe, as a real G4 Dome sends them.

Real-camera capture (60 s mid-stream): ... A, S onMpma (ts 0), S onClockSync@1869, V keyframe@1869 ...
A new viewer starts at that sync point. On a 1 s timer unrelated to keyframes, live view started
slowly and the phone could not re-join a stream another device was watching.
"""
import struct

from Unifi.drivers.flv_extended import (
    TAG_SCRIPT,
    TAG_VIDEO,
    VIDEO_CLOCK,
    ExtendedFlvRewriter,
    build_tag,
)

FLV_HEADER = b"FLV\x01\x05\x00\x00\x00\x09" + bytes(4)
BASE_TICKS = 3250819
MPMA = build_tag(TAG_SCRIPT, 0, b"\x02\x00\x06onMpma\x03\x00\x00\x09")


def _split(out):
    """[(block clock, block ticks, tag type, tag ts, body)]; each tag is followed by its block."""
    res, pos = [], 0
    while pos < len(out):
        tag = out[pos:]
        size = int.from_bytes(tag[1:4], "big")
        ts = int.from_bytes(tag[4:7], "big") | (tag[7] << 24)
        block = out[pos + 11 + size + 4:pos + 11 + size + 4 + 16]
        clock = int.from_bytes(block[:4], "big")
        ticks = int.from_bytes(block[12:16], "big")
        res.append((clock, ticks, tag[0], ts, tag[11:11 + size]))
        pos += 11 + size + 4 + 16
    return res


def _field(body, name):
    key = name.encode() + b"\x00"
    i = body.index(len(name).to_bytes(2, "big") + key) + 2 + len(key)
    return struct.unpack(">d", body[i:i + 8])[0]


def _stream(start_ts, seconds, gop_ms=1000):
    tags = []
    for ms in range(0, seconds * 1000, 100):
        key = ms % gop_ms == 0
        tags.append(build_tag(TAG_VIDEO, start_ts + ms, (b"\x17" if key else b"\x27") + b"\x01\x00\x00\x00xx"))
    return FLV_HEADER + b"".join(tags)


def _name(body):
    return body[3:3 + body[2]]


def _rewrite(stream, **kw):
    r = ExtendedFlvRewriter(base_ticks=BASE_TICKS, wall_clock_ms=lambda: 1795811786850, silent_opus=False, **kw)
    return _split(r.feed(stream))


def test_sync_tags_sit_right_before_every_keyframe_in_real_camera_order():
    parts = _rewrite(_stream(1200, 3, gop_ms=1000), onmpma_tag=MPMA)  # go2rtc streams start near 1.2 s
    for i, p in enumerate(parts):
        if p[2] == TAG_VIDEO and p[4][0] >> 4 == 1:
            mpma, sync = parts[i - 2], parts[i - 1]
            assert _name(mpma[4]) == b"onMpma" and mpma[3] == 0
            assert _name(sync[4]) == b"onClockSync" and sync[3] == p[3]
            assert sync[0] == VIDEO_CLOCK and sync[1] == p[1]  # same ticks as the keyframe
            assert _field(sync[4], "streamClock") == p[3]
            assert _field(sync[4], "streamClockBase") == BASE_TICKS // 90
            assert _field(sync[4], "wallClock") == 1795811786850
    keyframes = [p for p in parts if p[2] == TAG_VIDEO and p[4][0] >> 4 == 1]
    syncs = [p for p in parts if p[2] == TAG_SCRIPT and _name(p[4]) == b"onClockSync"]
    assert len(keyframes) == len(syncs) == 3


def test_no_sync_tags_between_keyframes():
    parts = _rewrite(_stream(0, 3, gop_ms=2700))  # Tapo sub-stream GOP
    syncs = [p[3] for p in parts if p[2] == TAG_SCRIPT]
    assert syncs == [0, 2700]


def test_tag_timestamps_start_at_zero():
    videos = [p for p in _rewrite(_stream(1200, 1)) if p[2] == TAG_VIDEO]
    assert videos[0][3] == 0 and videos[1][3] == 100
    assert videos[1][1] == BASE_TICKS + 100 * 90


def test_sync_can_be_disabled():
    assert not [p for p in _rewrite(_stream(0, 3), sync_on_keyframe=False) if p[2] == TAG_SCRIPT]
