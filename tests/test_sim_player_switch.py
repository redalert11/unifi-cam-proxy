"""Video player feed (Unifi/sim/player_feed.py): pieces switch on GOP boundaries only, so the output
keeps one IDR every second across idle -> clip -> idle, as a real G4 does (docs/simulation.md,
"Video player"). No ffmpeg needed: the cached encodes are written by the test."""
import argparse
import queue
import signal
import sys
import time

from Unifi.sim import player_feed as feed

FPS = 5  # one GOP = 5 frames
W, H, BR = 64, 36, 100000
MAC = "00005E0053FF"
SPS, PPS = b"\x67\x64\x00\x1f\xac\xb4", b"\x68\xef\x3c\xb0"


def _au(tag: str, idr: bool) -> bytes:
    nals = [b"\x09\xf0"] + ([SPS, PPS, b"\x65" + tag.encode()] if idr else [b"\x41" + tag.encode()])
    return b"".join(b"\x00\x00\x00\x01" + n for n in nals)


def _piece(name: str, frames: int, gop: int = FPS) -> bytes:
    """An encode as encode_args makes it: an IDR every `gop` frames."""
    return b"".join(_au(f"{name}{i:04d}", i % gop == 0) for i in range(frames))


def _tag(au: bytes) -> str:
    last = feed.nal_units(au)[-1]
    return last[1:].decode()


class _ListSource(feed.Source):
    """Access units from a list; `None` in the list = nothing ready yet (queue.Empty once)."""

    def __init__(self, items):
        self.items = list(items)
        self.name = "list"
        self.closed = False

    def ready(self):
        if self.items and self.items[0] is None:
            self.items.pop(0)
            return False
        return bool(self.items)

    def get(self, timeout):
        if not self.items:
            return None
        item = self.items.pop(0)
        if item is None:
            raise queue.Empty
        return item

    def close(self):
        self.closed = True


def _media(tmp_path, idle_frames=4 * FPS, clips=None):
    media = tmp_path / "media"
    (media / "clips").mkdir(parents=True)
    cache = media / "player" / "cache"
    cache.mkdir(parents=True)
    key = feed.cache_key("idle", "testsrc2", "testsrc2", W, H, FPS, BR)
    (cache / f"{key}.h264").write_bytes(_piece("idle", idle_frames))
    for name, frames in (clips or {}).items():
        path = media / "clips" / name
        path.write_bytes(b"not decoded: the feed plays the cached encode")
        key = feed.cache_key("clip", name, feed.clip_identity(path), W, H, FPS, BR)
        (cache / f"{key}.h264").write_bytes(_piece("clip", frames))
        key = feed.cache_key("hold", name, feed.clip_identity(path), W, H, FPS, BR)
        (cache / f"{key}.h264").write_bytes(_piece("hold", 2 * FPS - 1))  # one GOP + tpad copies
    return media


def _feed(media):
    args = argparse.Namespace(media=str(media), camera=MAC, channel=1, width=W, height=H, fps=FPS, bitrate=BR,
                              audio=False, idle_clip="", max_frames=0, ffmpeg="", output="unused")
    f = feed.Feed(args)
    f._set_idle()
    f.poll_control()
    return f


def _control(f, **doc):
    doc.setdefault("seq", (f.seq or 0) + 1)
    feed.write_json(f.control_path, doc)
    f.applied_mtime = None  # two writes within one mtime tick
    f.poll_control()


def _play(f, clip, frames=1, loop=False, hold=0, ago=0.0):
    _control(f, clip=clip, loop=loop, playAt=time.time() - ago, duration=frames / FPS, hold=hold)


def _run(f, frames, at=None):
    """Send `frames` frames; at = {frame index: callable} runs before that frame is taken."""
    out = []
    for i in range(frames):
        if at and i in at:
            at[i]()
        out.append(f._next_unit())
        f.frames += 1
    return out


def _idrs(aus):
    return [i for i, au in enumerate(aus) if feed.is_idr(au)]


# --------------------------------------------------------------------------- GopSource
def test_gop_source_drops_the_padding_tail():
    # 7 real frames + FPS - 1 copies (encode_args' tpad) = 11: two whole GOPs, one copy dropped
    src = feed.GopSource(_ListSource(feed.split_access_units(iter([_piece("c", 7 + FPS - 1)]))), FPS)
    got = []
    while (au := src.get(1.0)) is not None:
        got.append(_tag(au))
        assert src.at_boundary() == (len(got) % FPS == 0)
    assert got == [f"c{i:04d}" for i in range(10)]


def test_gop_source_waits_for_a_whole_gop_and_keeps_what_it_read():
    aus = list(feed.split_access_units(iter([_piece("c", 2 * FPS)])))
    inner = _ListSource(aus[:3] + [None] + aus[3:])  # the encoder is slow after 3 frames
    src = feed.GopSource(inner, FPS)
    assert not src.ready()  # 3 of 5 frames: not a whole GOP yet
    assert src.ready()  # the rest arrived
    assert [_tag(src.get(1.0)) for _ in range(2 * FPS)] == [f"c{i:04d}" for i in range(2 * FPS)]
    assert src.get(1.0) is None


def test_gop_source_never_starts_without_an_idr_and_cuts_short_gops_at_the_next_idr():
    aus = [_au("p0", False), _au("i1", True), _au("p2", False), _au("i3", True)] + [
        _au(f"p{i}", False) for i in range(4, 4 + FPS - 1)]
    src = feed.GopSource(_ListSource(aus), FPS)
    got = []
    while (au := src.get(1.0)) is not None:
        got.append(_tag(au))
    assert got == ["i1", "p2", "i3"] + [f"p{i}" for i in range(4, 4 + FPS - 1)]


# --------------------------------------------------------------------------- switching
def test_clip_starts_on_the_idle_gop_boundary_and_ends_on_one(tmp_path):
    # Clip of 7 real frames, encoded with FPS - 1 copies: 11 frames, plays as 2 whole GOPs.
    f = _feed(_media(tmp_path, clips={"walk.mp4": 7 + FPS - 1}))
    out = _run(f, 6 * FPS, at={7: lambda: _play(f, "walk.mp4", frames=7)})  # asked mid-GOP
    tags = [_tag(au) for au in out]
    assert _idrs(out) == list(range(0, 6 * FPS, FPS))  # one IDR every second, no short GOP
    assert tags[:10] == [f"idle{i:04d}" for i in range(10)]  # the idle GOP is finished first
    assert tags[10:20] == [f"clip{i:04d}" for i in range(10)]  # whole GOPs; the extra copy is dropped
    assert tags[20:] == [f"idle{i:04d}" for i in range(10)]  # idle again at the boundary
    assert f.state == "idle"


def test_stop_waits_for_the_end_of_the_clip_gop(tmp_path):
    f = _feed(_media(tmp_path, clips={"long.mp4": 6 * FPS}))
    out = _run(f, 5 * FPS, at={2: lambda: _play(f, "long.mp4", frames=6 * FPS), 12: lambda: _control(f, clip=None)})
    tags = [_tag(au) for au in out]
    assert _idrs(out) == list(range(0, 5 * FPS, FPS))
    assert tags[5:15] == [f"clip{i:04d}" for i in range(10)]  # stop at clip frame 7 -> plays to 9
    assert tags[15:] == [f"idle{i:04d}" for i in range(10)]
    assert f.state == "idle" and f.pending is None


def test_new_clip_replaces_a_playing_one_on_a_boundary_and_loops_stay_aligned(tmp_path):
    f = _feed(_media(tmp_path, clips={"a.mp4": 2 * FPS, "b.mp4": 3 * FPS}))
    out = _run(f, 8 * FPS, at={0: lambda: _play(f, "a.mp4", 2 * FPS),
                               7: lambda: _play(f, "b.mp4", 3 * FPS, loop=True)})
    assert _idrs(out) == list(range(0, 8 * FPS, FPS))
    tags = [_tag(au) for au in out]
    assert tags[:10] == [f"clip{i:04d}" for i in range(10)]  # a: whole clip (asked at frame 0)
    assert tags[10:25] == [f"clip{i:04d}" for i in range(15)]  # b from the boundary after frame 7
    assert tags[25:40] == [f"clip{i:04d}" for i in range(15)]  # b again (loop)
    assert f.clip == "b.mp4" and f.loop


def test_joining_mid_clip_starts_at_an_idr(tmp_path):
    f = _feed(_media(tmp_path, clips={"walk.mp4": 4 * FPS}))
    src = f._clip_source("walk.mp4", 1.4)  # frame 7 -> first IDR at/after it: 10
    got = []
    while (au := src.get(1.0)) is not None:
        got.append(au)
    assert feed.is_idr(got[0]) and _tag(got[0]) == "clip0010" and len(got) == 2 * FPS


def test_every_piece_is_padded_to_a_whole_gop():
    args = feed.encode_args(1280, 720, 15, 1000000)
    assert args[args.index("-vf") + 1].endswith(",tpad=stop_mode=clone:stop=14")
    assert feed.ENCODER_VERSION != "1"  # old cache files (unpadded) are not spliced in


# --------------------------------------------------------------------------- closing children
def test_closing_a_live_encode_does_not_block_the_feed():
    # A child that keeps writing frames and ignores SIGTERM, like an ffmpeg stuck writing to a full
    # pipe: closing it used to hold the feed loop for 2 s per process.
    child = ("import signal, sys; signal.signal(signal.SIGTERM, signal.SIG_IGN); au = %r\n"
             "while True: sys.stdout.buffer.write(au)" % _piece("x", FPS))
    src = feed.EncodeSource([sys.executable, "-c", child], FPS)
    assert src.get(5.0) is not None
    t0 = time.monotonic()
    src.close()
    assert time.monotonic() - t0 < 0.5
    for _ in range(100):
        if src._proc.poll() is not None:
            break
        time.sleep(0.1)
    assert src._proc.returncode == -signal.SIGKILL  # still ended, in the background


# --------------------------------------------------------------------------- first-frame hold
HOLD_GOP = [f"hold{i:04d}" for i in range(FPS)]


def test_hold_plays_whole_gops_of_the_first_frame_then_the_clip(tmp_path):
    f = _feed(_media(tmp_path, clips={"walk.mp4": 2 * FPS}))
    states = []
    out = _run(f, 7 * FPS, at={7: lambda: _play(f, "walk.mp4", 2 * FPS, hold=2),
                               **{i: (lambda: states.append((f.holding, f.clip_started))) for i in (12, 22)}})
    tags = [_tag(au) for au in out]
    assert _idrs(out) == list(range(0, 7 * FPS, FPS))  # still one IDR per second
    assert tags[10:20] == HOLD_GOP * 2  # 2 s = 2 whole GOPs of the first frame, from the boundary
    assert tags[20:30] == [f"clip{i:04d}" for i in range(10)]  # then the clip from its start
    assert tags[30:] == [f"idle{i:04d}" for i in range(5)]
    assert states[0] == (True, None)  # holding: the clip's timeline has not started
    assert states[1][0] is False and states[1][1] is not None


def test_hold_zero_plays_the_clip_at_once(tmp_path):
    f = _feed(_media(tmp_path, clips={"walk.mp4": 2 * FPS}))
    out = _run(f, 3 * FPS, at={2: lambda: _play(f, "walk.mp4", 2 * FPS, hold=0)})
    assert [_tag(au) for au in out][5:15] == [f"clip{i:04d}" for i in range(10)]
    assert "hold" not in "".join(_tag(au) for au in out)


def test_a_loop_restart_does_not_hold_again(tmp_path):
    f = _feed(_media(tmp_path, clips={"walk.mp4": FPS}))
    out = _run(f, 5 * FPS, at={0: lambda: _play(f, "walk.mp4", FPS, loop=True, hold=1)})
    tags = [_tag(au) for au in out]
    assert tags[:5] == HOLD_GOP
    assert tags[5:] == [f"clip{i:04d}" for i in range(FPS)] * 4
    assert _idrs(out) == list(range(0, 5 * FPS, FPS))


def test_a_new_clip_replacing_one_holds_too(tmp_path):
    f = _feed(_media(tmp_path, clips={"a.mp4": 4 * FPS}))
    out = _run(f, 5 * FPS, at={0: lambda: _play(f, "a.mp4", 4 * FPS), 7: lambda: _play(f, "a.mp4", 4 * FPS, hold=1)})
    tags = [_tag(au) for au in out]
    assert tags[10:15] == HOLD_GOP and tags[15:20] == [f"clip{i:04d}" for i in range(5)]


def test_joining_during_the_hold_plays_only_the_rest(tmp_path):
    # Another channel started 2.4 s ago with a 5 s hold: this feed holds the remaining ~3 s.
    f = _feed(_media(tmp_path, clips={"walk.mp4": 2 * FPS}))
    out = _run(f, 6 * FPS, at={0: lambda: _play(f, "walk.mp4", 2 * FPS, hold=5, ago=2.4)})
    tags = [_tag(au) for au in out]
    assert tags[:15] == HOLD_GOP * 3 and tags[15:25] == [f"clip{i:04d}" for i in range(10)]


def test_joining_after_the_hold_starts_in_the_clip(tmp_path):
    # Started 4.4 s ago with a 3 s hold: 1.4 s into the clip -> frame 7 -> first IDR at frame 10.
    f = _feed(_media(tmp_path, clips={"walk.mp4": 4 * FPS}))
    out = _run(f, 2 * FPS, at={0: lambda: _play(f, "walk.mp4", 4 * FPS, hold=3, ago=4.4)})
    assert [_tag(au) for au in out] == [f"clip{i:04d}" for i in range(10, 20)]
    assert f.holding is False and f.hold == 0
