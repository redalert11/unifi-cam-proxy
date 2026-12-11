"""go2rtc sources without SPS/PPS up front (tapo://) start FLV with a placeholder AVC header.

Protect's media server rejects it ("VideoCodecInfoH264::Init Invalid SPS/PPS lengths",
sps length=7) and drops the 7550 connection. The rewriter must replace it with one built from
the in-band SPS/PPS of the first keyframe, and leave real headers alone.
"""
from Unifi.drivers.flv_extended import (
    TAG_AUDIO,
    TAG_VIDEO,
    ExtendedFlvRewriter,
    build_avcc,
    build_tag,
    parse_avcc,
)

FLV_HEADER = b"FLV\x01\x05\x00\x00\x00\x09" + bytes(4)
PLACEHOLDER_SPS = bytes.fromhex("6742000af841a2")
PLACEHOLDER_PPS = bytes.fromhex("68ce3880")
REAL_SPS = bytes.fromhex("67640032ac3b50120051d080000003008000000f42")
REAL_PPS = bytes.fromhex("68ee3ce1")
IDR = bytes.fromhex("65888400")
P_SLICE = bytes.fromhex("419a0000")


def _nalus(*nals):
    return b"".join(len(n).to_bytes(4, "big") + n for n in nals)


def _seq(sps, pps, ts=0):
    return build_tag(TAG_VIDEO, ts, bytes([0x17, 0, 0, 0, 0]) + build_avcc(sps, pps))


def _frame(key, nals, ts):
    return build_tag(TAG_VIDEO, ts, bytes([0x17 if key else 0x27, 1, 0, 0, 0]) + _nalus(*nals))


def _tags(out):
    """Split extended output into (tag, block) pairs and return the tags."""
    tags, pos = [], 0
    while pos < len(out):
        size = int.from_bytes(out[pos + 1:pos + 4], "big")
        tags.append(out[pos:pos + 11 + size + 4])
        pos += 11 + size + 4 + 16
    return tags


def _rewrite(stream):
    r = ExtendedFlvRewriter(silent_opus=False, sync_on_keyframe=False)
    out = b"".join(r.feed(stream[i:i + 7]) for i in range(0, len(stream), 7))
    return r, _tags(out)


def test_placeholder_header_is_rebuilt_from_inband_sps_pps():
    stream = (
        FLV_HEADER
        + _seq(PLACEHOLDER_SPS, PLACEHOLDER_PPS)
        + _frame(False, [P_SLICE], 10)  # before any keyframe: held back
        + build_tag(TAG_AUDIO, 15, b"\xaf\x01abc")
        + _frame(True, [REAL_SPS, REAL_PPS, IDR], 40)
        + _frame(False, [P_SLICE], 80)
    )
    r, tags = _rewrite(stream)
    assert r.avcc_rebuilt
    videos = [t for t in tags if t[0] == TAG_VIDEO]
    seq_body = videos[0][11:-4]
    assert seq_body[:2] == b"\x17\x00"
    sps, pps, length_size = parse_avcc(seq_body[5:])
    assert (sps, pps, length_size) == (REAL_SPS, REAL_PPS, 4)
    assert len(videos) == 3  # rebuilt header, keyframe, P frame (early P frame dropped)
    assert videos[1][11:13] == b"\x17\x01"
    assert PLACEHOLDER_SPS not in b"".join(tags)
    assert any(t[0] == TAG_AUDIO for t in tags)


def test_real_header_passes_through_unchanged():
    seq = _seq(REAL_SPS, REAL_PPS)
    key = _frame(True, [IDR], 0)
    r, tags = _rewrite(FLV_HEADER + seq + key)
    assert not r.avcc_rebuilt
    assert tags == [seq, key]


def test_rebuilt_tag_has_valid_sizes():
    tag = build_tag(TAG_VIDEO, 0x01020304, b"xyz")
    assert tag[0] == TAG_VIDEO
    assert int.from_bytes(tag[1:4], "big") == 3
    assert int.from_bytes(tag[4:7], "big") | (tag[7] << 24) == 0x01020304
    assert int.from_bytes(tag[-4:], "big") == 11 + 3


def test_keyframes_carry_only_the_idr_slice_like_a_real_g4():
    """Real-camera capture: every keyframe is [IDR] only; SPS/PPS come in the sequence header."""
    seq = _seq(REAL_SPS, REAL_PPS)
    key = _frame(True, [REAL_SPS, REAL_PPS, IDR], 0)
    p = _frame(False, [P_SLICE], 40)
    r = ExtendedFlvRewriter(silent_opus=False, sync_on_keyframe=False)
    out = b"".join(r.feed((FLV_HEADER + seq + key + p)[i:i + 7]) for i in range(0, len(FLV_HEADER + seq + key + p), 7))
    tags = _tags(out)
    assert tags[0] == seq
    assert tags[1][11:-4] == bytes([0x17, 1, 0, 0, 0]) + _nalus(IDR)
    assert tags[2] == p
