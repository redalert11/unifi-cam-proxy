"""Each 16-byte block FOLLOWS the tag it describes (port 7550, Protect 7.3.74).

G4 capture (a real G4 Dome reconnecting): paired with the tag before it, every block has the right
clock for the tag type (90 kHz video and script, 48 kHz AAC and Opus) and ticks = (tag ms + one
constant) x rate; paired with the tag after it, the clocks are mixed. The proxy sent each block
before its tag, so the media server gave every tag the NEXT tag's block. Driveway (real Tapo audio)
then had its AAC frames stamped with Opus slot times or a 90 kHz video time, the AAC track in each
segment went backwards and the recorder dropped every segment ("content verification failed").
"""
import asyncio
import logging

from Unifi.drivers.flv_extended import (
    AUDIO_CLOCK,
    TAG_AUDIO,
    TAG_OPUS,
    TAG_SCRIPT,
    TAG_VIDEO,
    VIDEO_CLOCK,
    ExtendedFlvRewriter,
    build_tag,
)
from Unifi.drivers.stream_driver import StreamDriver, _TELEMETRY_SENTINEL

FLV_HEADER = b"FLV\x01\x05\x00\x00\x00\x09" + bytes(4)
BASE = 3250819
MPMA = build_tag(TAG_SCRIPT, 0, b"\x02\x00\x06onMpma\x03\x00\x00\x09")


def _pairs(out):
    """Read extended output the way the media server does: tag, then that tag's block."""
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


def _camera_stream(seconds=3):
    """Tapo-like source through ffmpeg: AVC + AAC headers, AAC every 21-22 ms (ms-rounded
    1024-sample frames), 15 fps video with a 2 s GOP, interleaved by time."""
    tags = [(0, build_tag(TAG_VIDEO, 0, b"\x17\x00\x00\x00\x00avcC")), (0, build_tag(TAG_AUDIO, 0, b"\xaf\x00\x11\x88"))]
    n = 0
    while n * 1024 * 1000 // 48000 < seconds * 1000:
        ms = n * 1024 * 1000 // 48000
        tags.append((ms, build_tag(TAG_AUDIO, ms, b"\xaf\x01" + bytes([n & 0xFF]) * 20)))
        n += 1
    for f in range(seconds * 15):
        ms = f * 1000 // 15
        key = f % 30 == 0
        tags.append((ms, build_tag(TAG_VIDEO, ms, (b"\x17" if key else b"\x27") + b"\x01\x00\x00\x00xx")))
    tags.sort(key=lambda t: t[0])
    return FLV_HEADER + b"".join(t for _, t in tags)


def _rewrite():
    r = ExtendedFlvRewriter(base_ticks=BASE, onmpma_tag=MPMA, wall_clock_ms=lambda: 1_795_000_000_000)
    for i in range(5):
        r.push_opus(bytes([0xFC, i]))  # some real Opus packets, then silence
    stream = _camera_stream()
    return _pairs(b"".join(r.feed(stream[i:i + 1000]) for i in range(0, len(stream), 1000)))


def test_every_tag_is_followed_by_its_own_block():
    parts = _rewrite()
    assert {p[0] for p in parts} == {TAG_VIDEO, TAG_AUDIO, TAG_OPUS, TAG_SCRIPT}
    for i, (tag_type, ts, body, clock, ticks) in enumerate(parts):
        rate = VIDEO_CLOCK if tag_type in (TAG_VIDEO, TAG_SCRIPT) else AUDIO_CLOCK
        assert clock == rate, (i, tag_type, ts, clock)
        if tag_type == TAG_SCRIPT and body[3:9] == b"onMpma":
            assert ts == 0 and ticks == parts[i + 1][4]  # same time as the onClockSync after it
            continue
        assert ticks == BASE * rate // VIDEO_CLOCK + ts * rate // 1000, (i, tag_type, ts, ticks)


def test_aac_track_runs_forward_at_its_own_frame_rate():
    """What the recorder stores for the AAC track: the block time of each AAC frame."""
    aac = [ticks for tag_type, _, body, clock, ticks in _rewrite() if tag_type == TAG_AUDIO and body[1] == 1]
    assert len(aac) > 100
    steps = {b - a for a, b in zip(aac, aac[1:])}
    assert steps <= {1008, 1056}  # 21 or 22 ms at 48 kHz: never the 20 ms Opus grid, never backwards


def test_bootstrap_keeps_its_last_block_and_tags_follow():
    """The bootstrap's last block belongs to onClockSync; the first rewritten tag comes right after it."""

    class _Writer:
        def __init__(self):
            self.data = bytearray()

        def write(self, b):
            self.data += b

        async def drain(self):
            pass

        def close(self):
            pass

        async def wait_closed(self):
            pass

    class _Tap:
        def unsubscribe(self, q):
            pass

    d = StreamDriver({}, logging.getLogger("t"))
    d._build_onmpma_tag = lambda: MPMA
    bootstrap = FLV_HEADER + build_tag(TAG_SCRIPT, 0, b"\x02\x00\x0bonClockSync") + _TELEMETRY_SENTINEL
    writer = _Writer()

    async def run():
        q = asyncio.Queue()
        q.put_nowait(FLV_HEADER + build_tag(TAG_VIDEO, 0, b"\x17\x00\x00\x00\x00avcC"))
        q.put_nowait(None)
        await d._pump_stream("video1", _Tap(), q, writer, "test", bootstrap)

    asyncio.run(run())
    out = bytes(writer.data)
    assert out.startswith(bootstrap)
    rest = _pairs(out[len(bootstrap):])
    assert rest[0][0] == TAG_OPUS  # silent Opus header first, then the AVC sequence header
    assert rest[-1][0] == TAG_VIDEO and rest[-1][3:] == (VIDEO_CLOCK, int.from_bytes(_TELEMETRY_SENTINEL[-4:], "big"))


def test_forwarder_names_a_source_clock_restart(caplog):
    class _Writer:
        def write(self, b):
            pass

        async def drain(self):
            pass

        def close(self):
            pass

        async def wait_closed(self):
            pass

    class _Tap:
        clock_restarts, last_clock_reason = 0, None

        def unsubscribe(self, q):
            pass

    d = StreamDriver({}, logging.getLogger("t"))
    d._build_onmpma_tag = lambda: MPMA
    tap = _Tap()

    async def run():
        q = asyncio.Queue()
        task = asyncio.ensure_future(d._pump_stream("video1", tap, q, _Writer(), "test", b""))
        await asyncio.sleep(0)
        tap.clock_restarts, tap.last_clock_reason = 1, "video time jumped from 39933 to 29884914 ms"
        q.put_nowait(None)
        await task

    asyncio.run(run())
    assert d._push_ends["video1"][1] == "source reader restarted: video time jumped from 39933 to 29884914 ms"
