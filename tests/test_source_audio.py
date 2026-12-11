"""Real source audio: go2rtc RTSP mapping, Ogg/Opus packet parsing, and how the rewriter sends it."""
from Unifi.drivers.flv_extended import (
    AUDIO_CLOCK,
    OPUS_QUEUE_KEEP,
    OPUS_QUEUE_MAX,
    OPUS_SILENCE,
    TAG_AUDIO,
    TAG_OPUS,
    TAG_VIDEO,
    VIDEO_CLOCK,
    ExtendedFlvRewriter,
    build_tag,
)
from Unifi.drivers.source_audio import OggPacketReader, av_cmd, go2rtc_rtsp_url, opus_cmd

FLV_HEADER = b"FLV\x01\x05\x00\x00\x00\x09" + bytes(4)


def test_go2rtc_flv_url_maps_to_rtsp():
    assert go2rtc_rtsp_url("http://127.0.0.1:1984/api/stream.flv?src=PTZ") == "rtsp://127.0.0.1:8554/PTZ?video&audio"
    assert go2rtc_rtsp_url("http://127.0.0.1:1984/api/stream.flv?src=PTZ_sub&channel=1") == "rtsp://127.0.0.1:8554/PTZ_sub?video&audio"
    assert go2rtc_rtsp_url("http://192.0.2.5:1984/api/stream.flv?src=PTZ") is None  # not local
    assert go2rtc_rtsp_url("rtsp://192.0.2.42:554/cam") is None


def test_commands_encode_aac_and_opus_like_a_g4():
    av = av_cmd("rtsp://127.0.0.1:8554/PTZ")
    assert av[av.index("-c:v") + 1] == "copy" and av[av.index("-c:a") + 1] == "aac"
    assert av[av.index("-ar") + 1] == "48000" and av[av.index("-ac") + 1] == "1"
    op = opus_cmd("rtsp://127.0.0.1:8554/PTZ")
    assert op[op.index("-c:a") + 1] == "libopus" and op[op.index("-frame_duration") + 1] == "20"
    assert op[op.index("-page_duration") + 1] == "20000"  # one Ogg page per packet, no 1 s bursts


def _ogg_page(packets, continued=False):
    segs, body = [], b""
    for pkt in packets:
        n = len(pkt)
        segs += [255] * (n // 255) + [n % 255]
        body += pkt
    header = b"OggS" + bytes([0, 1 if continued else 0]) + bytes(8) + bytes(4) + bytes(4) + bytes(4)
    return header + bytes([len(segs)]) + bytes(segs) + body


def test_ogg_reader_skips_headers_and_returns_packets_across_chunks():
    big = bytes(range(256)) * 2  # 512 bytes: spans two 255 segments
    stream = _ogg_page([b"OpusHead" + bytes(11)]) + _ogg_page([b"OpusTags" + bytes(8)]) + _ogg_page([b"\xf8abc", big, b"\xf8z"])
    r = OggPacketReader()
    out = []
    for i in range(0, len(stream), 7):
        out += r.feed(stream[i:i + 7])
    assert out == [b"\xf8abc", big, b"\xf8z"]


def _split(out):
    """[(block clock, tag type, tag ts, body)]; each tag is followed by its block."""
    res, pos = [], 0
    while pos < len(out):
        tag = out[pos:]
        size = int.from_bytes(tag[1:4], "big")
        ts = int.from_bytes(tag[4:7], "big") | (tag[7] << 24)
        clock = int.from_bytes(out[pos + 11 + size + 4:pos + 11 + size + 8], "big")
        res.append((clock, tag[0], ts, tag[11:11 + size]))
        pos += 11 + size + 4 + 16
    return res


def _video(ms_list):
    return FLV_HEADER + b"".join(build_tag(TAG_VIDEO, ms, b"\x27\x01\x00\x00\x00xx") for ms in ms_list)


def test_real_opus_packets_replace_silence_in_order():
    r = ExtendedFlvRewriter(base_ticks=1000)
    for n in range(3):
        r.push_opus(bytes([0xF8, n]))
    opus = [p for p in _split(r.feed(_video([0, 100]))) if p[1] == TAG_OPUS][1:]  # skip header tag
    bodies = [p[3] for p in opus]
    assert bodies[:3] == [b"\xf8\x00", b"\xf8\x01", b"\xf8\x02"]
    assert set(bodies[3:]) == {OPUS_SILENCE}
    assert r.opus_real_out == 3


def test_opus_queue_overflow_drops_oldest():
    r = ExtendedFlvRewriter()
    for n in range(OPUS_QUEUE_MAX + 1):
        r.push_opus(bytes([n]))
    assert len(r._opus_queue) == OPUS_QUEUE_KEEP
    assert r._opus_queue[-1] == bytes([OPUS_QUEUE_MAX])


def test_aac_sequence_header_and_frames_use_48k_blocks():
    """G4 capture, each block paired with the tag before it: every AAC tag, the sequence
    header too, carries a 48 kHz block."""
    stream = FLV_HEADER + build_tag(TAG_VIDEO, 0, b"\x27\x01\x00\x00\x00xx") + build_tag(TAG_AUDIO, 5, b"\xaf\x00\x11\x88") + build_tag(TAG_AUDIO, 26, b"\xaf\x01abc")
    parts = _split(ExtendedFlvRewriter(silent_opus=False).feed(stream))
    assert parts[0][0] == VIDEO_CLOCK
    audio = [p for p in parts if p[1] == TAG_AUDIO]
    assert audio[0][3] == b"\xaf\x00\x11\x88"
    assert [p[0] for p in audio] == [AUDIO_CLOCK, AUDIO_CLOCK]


def test_probe_retries_until_go2rtc_is_up(monkeypatch):
    import asyncio
    from Unifi.drivers import source_audio as sa

    results = iter([None, None, True])  # unreachable twice (go2rtc starting), then audio

    async def fake_probe(url, timeout):
        return next(results)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(sa, "_probe_once", fake_probe)
    monkeypatch.setattr(sa.asyncio, "sleep", no_sleep)
    sa._probe_cache.clear()
    assert asyncio.run(sa.has_audio("rtsp://127.0.0.1:8554/X")) is True


def test_no_audio_is_cached_only_briefly(monkeypatch):
    import asyncio
    from Unifi.drivers import source_audio as sa

    calls = []

    async def fake_probe(url, timeout):
        calls.append(url)
        return False

    monkeypatch.setattr(sa, "_probe_once", fake_probe)
    sa._probe_cache.clear()
    assert asyncio.run(sa.has_audio("rtsp://127.0.0.1:8554/Y")) is False
    assert asyncio.run(sa.has_audio("rtsp://127.0.0.1:8554/Y")) is False
    assert len(calls) == 1
    t, v = sa._probe_cache["rtsp://127.0.0.1:8554/Y"]
    sa._probe_cache["rtsp://127.0.0.1:8554/Y"] = (t - sa.NO_AUDIO_TTL_SECONDS - 1, v)
    asyncio.run(sa.has_audio("rtsp://127.0.0.1:8554/Y"))
    assert len(calls) == 2


def test_aac_and_opus_form_one_forward_audio_timeline():
    """Regression: Opus slots were only filled at video tags. AAC that ran ahead of the first
    keyframe (Tapo: 1.9 s) was followed by older Opus, and the media server hung up with
    "Backward timestamp 36205->36140 on audio track"."""
    tags = [build_tag(TAG_VIDEO, 0, b"\x17\x00\x00\x00\x00avcc")]
    tags += [build_tag(TAG_AUDIO, 0, b"\xaf\x00\x11\x88")]
    tags += [build_tag(TAG_AUDIO, ms, b"\xaf\x01abc") for ms in range(0, 1900, 21)]
    tags += [build_tag(TAG_VIDEO, 1897, b"\x17\x01\x00\x00\x00idr")]
    parts = _split(ExtendedFlvRewriter().feed(FLV_HEADER + b"".join(tags)))
    audio_ms = [p[2] for p in parts if p[1] in (TAG_AUDIO, TAG_OPUS)]
    assert audio_ms == sorted(audio_ms)
