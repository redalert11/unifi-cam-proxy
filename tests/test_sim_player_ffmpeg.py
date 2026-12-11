"""Video player feed with real ffmpeg (skipped when ffmpeg/ffprobe are missing, e.g. in CI):
the output keeps one clock and one keyframe per second across idle -> clip -> idle, and every
piece has the same SPS/PPS."""
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from Unifi.sim import player_feed as feed

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
                                reason="ffmpeg/ffprobe not installed")

FPS = 10
W, H = 160, 96


def _make_clip(path: Path, seconds: float = 2) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "smptebars=size=320x180:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-t", str(seconds),
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
                   check=True, timeout=60)


def _packets(path: Path, stream: str):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", stream, "-show_entries", "packet=pts_time,flags",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True, timeout=60).stdout
    rows = [line.split(",") for line in out.splitlines() if line.strip()]
    return [(float(r[0]), "K" in r[1] if len(r) > 1 else False) for r in rows if r[0] != "N/A"]


def test_same_parameter_sets_for_idle_and_clip(tmp_path):
    clip = tmp_path / "c.mp4"
    _make_clip(clip, 1)
    idle = subprocess.run(feed.encoder_cmd(feed.idle_input_args(W, H, FPS, None), W, H, FPS, 100000, seconds=1),
                          capture_output=True, timeout=60, check=True).stdout
    enc = subprocess.run(feed.encoder_cmd(["-i", str(clip)], W, H, FPS, 100000),
                         capture_output=True, timeout=60, check=True).stdout
    a = list(feed.split_access_units(iter([idle])))
    b = list(feed.split_access_units(iter([enc])))
    # 1 s each at the channel's frame rate (clip was 25 fps). The clip ends with FPS - 1 copies
    # of its last frame (tpad); the idle loop's -t cuts them off, so it is whole GOPs already.
    assert len(a) == FPS and len(b) == 2 * FPS - 1
    assert [i for i, au in enumerate(b) if feed.is_idr(au)] == [0, FPS]  # one IDR per second
    assert feed.is_idr(a[0]) and feed.is_idr(b[0])
    assert feed.parameter_sets(a[0]) == feed.parameter_sets(b[0]) != []


def test_output_clock_runs_on_across_a_clip(tmp_path):
    media = tmp_path / "media"
    (media / "clips").mkdir(parents=True)
    (media / "player" / "control").mkdir(parents=True)
    _make_clip(media / "clips" / "bars.mp4", 1.5)  # 15 frames: not a whole number of 1 s GOPs
    out = tmp_path / "out.ts"
    frames = 60
    proc = subprocess.Popen([sys.executable, feed.__file__, "--media", str(media), "--camera", "00005E0053FF",
                             "--channel", "1", "--width", str(W), "--height", str(H), "--fps", str(FPS),
                             "--bitrate", "100000", "--audio", "--max-frames", str(frames), "--output", str(out)])
    try:
        time.sleep(1.5)
        feed.write_json(media / "player" / "control" / "00005E0053FF.json",
                        {"seq": 1, "clip": "bars.mp4", "loop": False, "playAt": time.time(), "duration": 1.5})
        assert proc.wait(timeout=60) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
    video = _packets(out, "v")
    audio = _packets(out, "a")
    assert len(video) == frames
    steps = {round(b[0] - a[0], 3) for a, b in zip(video, video[1:])}
    assert steps == {round(1 / FPS, 3)}  # one frame step everywhere: no reset, no jump
    keys = [i for i, (_, k) in enumerate(video) if k]
    # One keyframe every second across idle -> clip -> idle: the clip starts where the idle loop
    # has its next keyframe, and its 15 frames are padded to two whole GOPs.
    assert keys == list(range(0, frames, FPS)), f"keyframes {keys}"
    assert audio and all(b[0] > a[0] for a, b in zip(audio, audio[1:]))
    assert audio[-1][0] > video[-1][0] - 0.5
    status = json.loads((media / "player" / "status" / "00005E0053FF_1.json").read_text())
    assert status["state"] == "stopped" and status["frames"] == frames
    cached = list((media / "player" / "cache").glob(feed.cache_prefix("clip", "bars.mp4") + "*.h264"))
    assert len(cached) == 1  # a replay of the clip on this channel costs no encode
    replay = feed.GopSource(feed.FileSource(cached[0]), FPS)
    played = []
    while (au := replay.get(1.0)) is not None:
        played.append(au)
    assert len(played) == 2 * FPS  # 15 frames + copies -> two whole GOPs, the rest of the copies dropped


def test_hold_piece_is_one_gop_of_the_first_frame(tmp_path):
    clip = tmp_path / "c.mp4"
    _make_clip(clip, 2)
    hold = subprocess.run(feed.encoder_cmd(["-i", str(clip)], W, H, FPS, 100000, first_frame=True),
                          capture_output=True, timeout=60, check=True).stdout
    enc = subprocess.run(feed.encoder_cmd(["-i", str(clip)], W, H, FPS, 100000),
                         capture_output=True, timeout=60, check=True).stdout
    h = list(feed.split_access_units(iter([hold])))
    c = list(feed.split_access_units(iter([enc])))
    assert len(h) == 2 * FPS - 1  # one GOP of the first frame + encode_args' padding copies
    assert [i for i, au in enumerate(h) if feed.is_idr(au)] == [0, FPS]
    assert feed.parameter_sets(h[0]) == feed.parameter_sets(c[0])  # splices like any piece
    assert max(len(au) for au in h[1:FPS]) < len(h[0]) / 2  # P copies of a still frame (x264 only refines it)
    src = feed.GopSource(_Units(h), FPS)
    got = []
    while (au := src.get(1.0)) is not None:
        got.append(au)
    assert len(got) == FPS


class _Units(feed.Source):
    def __init__(self, aus):
        self.aus = list(aus)

    def get(self, timeout):
        return self.aus.pop(0) if self.aus else None
