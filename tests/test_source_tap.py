"""Warm source readers (Unifi/drivers/source_tap.py): a new push session starts from the cached
keyframe instead of waiting for ffmpeg."""
import asyncio
import logging
import sys

from Unifi.drivers import source_tap as st
from Unifi.drivers.source_tap import FlvTagSplitter, SourceTap

HEADER = b"FLV\x01\x05\x00\x00\x00\x09" + b"\x00\x00\x00\x00"


def tag(kind, data, ts=0):
    body = bytes([kind]) + len(data).to_bytes(3, "big") + (ts & 0xFFFFFF).to_bytes(3, "big") + bytes([ts >> 24]) + b"\x00\x00\x00" + data
    return body + (len(body)).to_bytes(4, "big")


SCRIPT = tag(18, b"\x02\x00\x0aonMetaData")
AVC_SEQ = tag(9, b"\x17\x00\x00\x00\x00sps-pps")
AAC_SEQ = tag(8, b"\xaf\x00\x11\x88")
KEY = lambda ts: tag(9, b"\x17\x01\x00\x00\x00key", ts)  # noqa: E731
INTER = lambda ts: tag(9, b"\x27\x01\x00\x00\x00p", ts)  # noqa: E731
AUDIO = lambda ts: tag(8, b"\xaf\x01aac", ts)  # noqa: E731


def _tap():
    t = SourceTap([], logging.getLogger("test"), "video2")
    t._header = HEADER
    return t


def _drain(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


def test_splitter_handles_any_chunking():
    stream = HEADER + SCRIPT + AVC_SEQ + KEY(0) + INTER(66)
    sp, tags = FlvTagSplitter(), []
    for i in range(0, len(stream), 7):
        tags += sp.feed(stream[i:i + 7])
    assert sp.header == HEADER and tags == [SCRIPT, AVC_SEQ, KEY(0), INTER(66)]


def test_late_subscriber_gets_headers_and_the_cached_gop():
    async def run():
        t = _tap()
        for x in (SCRIPT, AVC_SEQ, AAC_SEQ, KEY(0), INTER(66), AUDIO(70), KEY(1000), INTER(1066), AUDIO(1070)):
            t._on_tag(x)
        assert t.warm
        q = t.subscribe()
        got = _drain(q)
        assert got[0] == HEADER and got[1] == SCRIPT
        assert set(got[2:4]) == {AVC_SEQ, AAC_SEQ}
        assert got[4:] == [KEY(1000), INTER(1066), AUDIO(1070)]  # the newest GOP only
        t._on_tag(INTER(1133))
        assert _drain(q) == [INTER(1133)]  # then live
    asyncio.run(run())


def test_subscriber_before_any_keyframe_waits_for_one():
    async def run():
        t = _tap()
        t._on_tag(AVC_SEQ)
        q = t.subscribe()
        assert _drain(q) == [HEADER, AVC_SEQ]
        t._on_tag(INTER(10))  # no keyframe yet: not sent
        t._on_tag(AUDIO(12))
        t._on_tag(KEY(20))
        t._on_tag(INTER(30))
        assert _drain(q) == [AUDIO(12), KEY(20), INTER(30)]
    asyncio.run(run())


def test_subscriber_that_falls_behind_is_dropped(monkeypatch):
    monkeypatch.setattr(st, "QUEUE_MAX_TAGS", 5)

    async def run():
        t = _tap()
        t._on_tag(KEY(0))
        q = t.subscribe()  # header + key = 2 queued
        for i in range(10):
            t._on_tag(INTER(i + 1))
        assert q not in t._subs
        items = _drain(q)
        assert items[-1] is None  # end marker: the push session closes, Protect reconnects
    asyncio.run(run())


def test_tap_runs_a_process_and_serves_a_new_subscriber():
    stream = HEADER + SCRIPT + AVC_SEQ + KEY(0) + INTER(66) + AUDIO(70)
    script = f"import sys,time; sys.stdout.buffer.write({stream!r}); sys.stdout.flush(); time.sleep(30)"

    async def run():
        t = SourceTap([sys.executable, "-c", script], logging.getLogger("test"), "video1")
        t.start()
        for _ in range(100):
            if t.warm and len(t._gop) == 3:
                break
            await asyncio.sleep(0.05)
        q = t.subscribe()
        got = _drain(q)
        await t.close()
        assert got[0] == HEADER and got[-3:] == [KEY(0), INTER(66), AUDIO(70)]
        assert not t.alive
    asyncio.run(run())


# --------------------------------------------------------------------------- video clock
# go2rtc keeps a long-lived reader attached when it restarts the producer (exec source silent for
# 15 s, Test Camera 2026-11-30), and the reader's timestamps jump by a random amount; a jump back is
# clamped by ffmpeg -c copy, so the clock stands still instead.


def test_clock_check_accepts_a_live_stream():
    t = _tap()
    now = 100.0
    for i in range(300):  # 20 s at 15 fps, a keyframe each second, audio and headers in between
        frame = KEY(i * 67) if i % 15 == 0 else INTER(i * 67)
        assert t.check_clock(frame, now + i / 15) is None
        assert t.check_clock(AUDIO(i * 67 + 5), now + i / 15) is None
        assert t.check_clock(AVC_SEQ, now + i / 15) is None
    assert t.check_clock(INTER(300 * 67 + 10_000), now + 30) is None  # a 10 s gap from the source is kept


def test_clock_check_catches_a_jump_forward_back_or_a_clock_that_stands_still():
    t = _tap()
    assert t.check_clock(KEY(39_933), 10.0) is None
    assert "jumped" in t.check_clock(KEY(29_884_914), 10.07)  # measured: go2rtc producer restart
    assert "back" in t.check_clock(INTER(1_000), 10.07)
    assert t.check_clock(INTER(39_933), 12.0) is None  # same time (ffmpeg clamped a jump back) ...
    assert t.check_clock(INTER(39_933), 14.9) is None
    assert "stuck" in t.check_clock(INTER(39_933), 15.1)  # ... for more than TS_STUCK_S


def test_reader_restarts_when_the_clock_jumps_and_sessions_end():
    # First run: a jump forward after two frames. The jumped frame is not passed on.
    first = HEADER + SCRIPT + AVC_SEQ + KEY(0) + INTER(66)
    jump = KEY(40_000_000) + INTER(40_000_066)
    script = (f"import sys,time; o = sys.stdout.buffer; o.write({first!r}); o.flush(); time.sleep(0.5); "
              f"o.write({jump!r}); o.flush(); time.sleep(30)")

    async def run():
        t = SourceTap([sys.executable, "-c", script], logging.getLogger("test"), "video1", restart_delay=0.05)
        t.start()
        for _ in range(100):
            if t.warm:
                break
            await asyncio.sleep(0.02)
        q = t.subscribe()
        for _ in range(100):
            if t.clock_restarts:
                break
            await asyncio.sleep(0.02)
        got = _drain(q)
        for _ in range(100):
            if t.reader_starts >= 2:
                break
            await asyncio.sleep(0.02)
        await t.close()
        return t, got

    t, got = asyncio.run(run())
    assert t.clock_restarts >= 1 and "jumped" in t.last_clock_reason
    assert t.reader_starts >= 2 and t.health()["clockRestarts"] >= 1
    assert got[-1] is None  # the push session ends; Protect reopens it on the new reader
    assert KEY(40_000_000) not in got and INTER(40_000_066) not in got
