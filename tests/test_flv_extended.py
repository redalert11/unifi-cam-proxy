from Unifi.drivers.flv_extended import AUDIO_CLOCK, VIDEO_CLOCK, ExtendedFlvRewriter, ext_block


def _tag(tag_type: int, ts_ms: int, body: bytes) -> bytes:
    size = len(body)
    head = bytes([tag_type]) + size.to_bytes(3, "big") + (ts_ms & 0xFFFFFF).to_bytes(3, "big") + bytes([ts_ms >> 24]) + bytes(3)
    return head + body + (11 + size).to_bytes(4, "big")


FLV_HEADER = b"FLV\x01\x05\x00\x00\x00\x09" + bytes(4)


def test_ext_block_layout_matches_real_camera():
    # real G4 Dome: 00 01 5f 90 | 8 x 00 | 00 28 68 6e
    assert ext_block(VIDEO_CLOCK, 0x0028686E).hex() == "00015f90" + "00" * 8 + "0028686e"


def test_rewriter_adds_block_after_each_av_tag_and_drops_header_and_script():
    seq = _tag(0x09, 0, b"\x17\x00\x00\x00\x00" + b"avcC")
    frame = _tag(0x09, 42, b"\x27\x01\x00\x00\x00" + b"x" * 10)
    audio = _tag(0x08, 198, b"\xaf\x00\x11\x88")
    script = _tag(0x12, 0, b"\x02\x00\x0aonMetaData")
    stream = FLV_HEADER + script + seq + frame + audio
    rw = ExtendedFlvRewriter(base_ticks=0x0028686E, silent_opus=False)
    out = b"".join(rw.feed(stream[i:i + 7]) for i in range(0, len(stream), 7))  # odd chunking
    expected = (
        seq + ext_block(VIDEO_CLOCK, 0x0028686E)
        + frame[:4] + bytes(4) + frame[8:] + ext_block(VIDEO_CLOCK, 0x0028686E)  # first frame: stream time 0
        + audio[:4] + (156).to_bytes(3, "big") + audio[7:]
        + ext_block(AUDIO_CLOCK, 0x0028686E * 48000 // 90000 + 156 * 48)  # AAC seq header: 48 kHz (G4)
    )
    assert out == expected
    assert rw.tags_out == 3


def test_timestamps_are_relative_to_first_frame():
    """The codec header doesn't start the timeline (a warm reader sends it at ts 0, long before
    the cached keyframe); the first frame does."""
    rw = ExtendedFlvRewriter(base_ticks=1000, silent_opus=False)
    out = rw.feed(FLV_HEADER + _tag(0x09, 5000, b"\x17\x00") + _tag(0x09, 5040, b"\x27\x01") + _tag(0x09, 5080, b"\x27\x01"))
    step = 11 + 2 + 4 + 16
    blocks = [out[i + step - 16:i + step] for i in range(0, len(out), step)]
    assert [int.from_bytes(b[12:16], "big") for b in blocks] == [1000, 1000, 1000 + 40 * 90]
