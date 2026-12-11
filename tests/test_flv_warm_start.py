"""A forwarder on a warm reader starts its timeline at the cached keyframe, not at the codec headers.

A warm SourceTap hands a new push session the codec headers (ffmpeg writes them at ts 0) and then
the cached GOP, whose keyframe carries the reader's current time (e.g. 29760 ms after the reader
started). Anchored at the headers, the rewriter sent the keyframe at stream time 29.76 s and first
filled the Opus track with 1488 silent packets in one go (Driveway, 2026-11-29; Protect: "Video frame
wc ... last audio frame wc ... diff > 1000 ms").
"""
import asyncio
import logging

from Unifi.drivers.flv_extended import (
    AUDIO_CLOCK,
    OPUS_HEADER_BODY,
    TAG_AUDIO,
    TAG_OPUS,
    TAG_SCRIPT,
    TAG_VIDEO,
    VIDEO_CLOCK,
    ExtendedFlvRewriter,
    build_tag,
)
from Unifi.drivers.source_tap import SourceTap

FLV_HEADER = b"FLV\x01\x05\x00\x00\x00\x09" + bytes(4)
BASE = 3250819
AVC_SEQ = build_tag(TAG_VIDEO, 0, b"\x17\x00\x00\x00\x00avcC")
AAC_SEQ = build_tag(TAG_AUDIO, 0, b"\xaf\x00\x11\x88")
SCRIPT = build_tag(TAG_SCRIPT, 0, b"\x02\x00\x0aonMetaData")


def key(ts):
    return build_tag(TAG_VIDEO, ts, b"\x17\x01\x00\x00\x00key")


def inter(ts):
    return build_tag(TAG_VIDEO, ts, b"\x27\x01\x00\x00\x00p")


def aac(ts):
    return build_tag(TAG_AUDIO, ts, b"\xaf\x01aac")


def _pairs(out):
    """(tag type, tag ts, body, block clock, block ticks) for each tag + following block."""
    res, pos = [], 0
    while pos < len(out):
        size = int.from_bytes(out[pos + 1:pos + 4], "big")
        ts = int.from_bytes(out[pos + 4:pos + 7], "big") | (out[pos + 7] << 24)
        tag_type, body = out[pos], out[pos + 11:pos + 11 + size]
        pos += 11 + size + 4
        block = out[pos:pos + 16]
        assert len(block) == 16 and block[4:12] == bytes(8)
        res.append((tag_type, ts, body, int.from_bytes(block[:4], "big"), int.from_bytes(block[12:16], "big")))
        pos += 16
    return res


def _warm_subscription(running_ms=29760):
    """What a push session gets from a reader that has been running `running_ms`: header, metadata,
    codec headers, then the cached GOP (keyframe at running_ms, 15 fps video and AAC after it)."""
    async def run():
        tap = SourceTap([], logging.getLogger("test"), "video1")
        tap._header = FLV_HEADER
        for t in (SCRIPT, AVC_SEQ, AAC_SEQ):
            tap._on_tag(t)
        ms = 0
        while ms < running_ms:  # the reader's history; only the last GOP stays cached
            tap._on_tag(key(ms) if ms % 2000 == 0 else inter(ms))
            ms += 80
        tap._on_tag(key(running_ms))
        for i in range(1, 12):
            tap._on_tag(aac(running_ms + i * 21))
            tap._on_tag(inter(running_ms + i * 66))
        assert tap.warm
        q = tap.subscribe()
        chunks = []
        while not q.empty():
            chunks.append(q.get_nowait())
        return b"".join(chunks)
    return asyncio.run(run())


def test_warm_reader_starts_at_the_keyframe_without_an_opus_burst():
    r = ExtendedFlvRewriter(base_ticks=BASE)
    parts = _pairs(r.feed(_warm_subscription()))
    opus = [p for p in parts if p[0] == TAG_OPUS]
    assert opus[0][2] == OPUS_HEADER_BODY and opus[0][1] == 0
    # Only the slots the cached GOP covers (11 x 66 ms = 726 ms): 37 packets, not 1488 + 37.
    assert r.opus_silent_out == 37 and [p[1] for p in opus[1:]] == list(range(0, 721, 20))
    video = [p for p in parts if p[0] == TAG_VIDEO]
    assert video[0][2][1] == 0 and video[0][1] == 0  # AVC sequence header at 0
    first_frame = video[1]
    assert first_frame[2][:2] == b"\x17\x01" and first_frame[1] == 0  # the cached keyframe at stream time 0
    assert first_frame[3:] == (VIDEO_CLOCK, BASE)
    aac_frames = [p for p in parts if p[0] == TAG_AUDIO and p[2][1] == 1]
    assert [p[1] for p in aac_frames] == [i * 21 for i in range(1, 12)]
    for tag_type, ts, _, clock, ticks in parts:
        if tag_type != TAG_SCRIPT:
            assert ticks == BASE * clock // VIDEO_CLOCK + ts * clock // 1000
    assert all(p[3] == AUDIO_CLOCK for p in opus)


def test_cold_reader_keeps_audio_that_runs_ahead_of_the_first_keyframe():
    """A cold reader sends audio before the first keyframe: the timeline starts at that audio."""
    r = ExtendedFlvRewriter(base_ticks=BASE)
    stream = FLV_HEADER + AVC_SEQ + AAC_SEQ + aac(5) + aac(26) + aac(47) + key(60) + inter(126)
    parts = _pairs(r.feed(stream))
    assert [(p[0], p[1]) for p in parts if p[0] in (TAG_AUDIO, TAG_VIDEO)] == [
        (TAG_VIDEO, 0), (TAG_AUDIO, 0), (TAG_AUDIO, 0), (TAG_AUDIO, 21), (TAG_AUDIO, 42),
        (TAG_VIDEO, 55), (TAG_VIDEO, 121)]
    assert r.opus_silent_out == len(range(0, 121, 20))
    # The Opus header still comes first, before the codec headers (as before).
    assert parts[0][0] == TAG_OPUS and parts[0][2] == OPUS_HEADER_BODY
