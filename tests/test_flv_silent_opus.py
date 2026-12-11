"""Silent Opus track: Protect's live relay plays with audiocodec=opus and drops viewers of a
stream without Opus after ~2 s. Layout copied from a real G4 Dome (G4 capture)."""
from Unifi.drivers.flv_extended import (
    AUDIO_CLOCK,
    OPUS_HEADER_BODY,
    OPUS_SILENCE,
    TAG_OPUS,
    TAG_VIDEO,
    VIDEO_CLOCK,
    ExtendedFlvRewriter,
    build_tag,
)

FLV_HEADER = b"FLV\x01\x05\x00\x00\x00\x09" + bytes(4)
BASE = 3250819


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


def _video(seconds, start=1200):
    return FLV_HEADER + b"".join(
        build_tag(TAG_VIDEO, start + ms, b"\x27\x01\x00\x00\x00xx") for ms in range(0, seconds * 1000, 100)
    )


def test_header_then_one_silent_packet_per_20ms():
    r = ExtendedFlvRewriter(base_ticks=BASE)
    parts = _split(r.feed(_video(1)))
    opus = [p for p in parts if p[2] == TAG_OPUS]
    assert opus[0][4] == OPUS_HEADER_BODY and opus[0][3] == 0
    packets = opus[1:]
    assert all(p[4] == OPUS_SILENCE for p in packets)
    assert [p[3] for p in packets] == list(range(0, 901, 20))  # up to the last video tag (900 ms)
    for clock, ticks, _, ts, _ in packets:
        assert clock == AUDIO_CLOCK
        assert ticks == BASE * AUDIO_CLOCK // VIDEO_CLOCK + ts * 48


def test_opus_comes_before_the_video_tag_it_covers():
    r = ExtendedFlvRewriter(base_ticks=BASE)
    parts = _split(r.feed(_video(1)))
    first_video = next(i for i, p in enumerate(parts) if p[2] == TAG_VIDEO)
    assert parts[0][2] == TAG_OPUS and parts[0][4] == OPUS_HEADER_BODY
    assert first_video == 2  # header, packet for 0 ms, then the first video tag


def test_can_be_disabled():
    r = ExtendedFlvRewriter(base_ticks=BASE, silent_opus=False)
    assert not [p for p in _split(r.feed(_video(1))) if p[2] == TAG_OPUS]
