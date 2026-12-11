"""Video player for emulated cameras: clip store, player streams, control (docs/simulation.md,
"Video player").

A camera with the player on (settings `sim.player.enabled`) takes its video from one go2rtc stream
per channel, `SIM_Player_<MAC>_<channel>`, instead of its usual source. Each of those streams is a
feed process (Unifi/sim/player_feed.py) that runs as a go2rtc `exec:` source: idle it loops the test
pattern (or an idle clip), and on request it splices in a clip, encoded to that channel's own size,
frame rate and bitrate, without ever restarting its output. The streams go into an extra go2rtc
config (`<media>/player/go2rtc-player.yaml`) that Web/go2rtc_manager.py and Web/frigate_go2rtc.py
load next to the simulation config, so the user's go2rtc config is never edited.

Nothing here is tied to one camera: names, sizes and rates come from each camera's settings.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterable, List, Optional

import yaml

from Unifi.sim import player_feed as feed

REPO = Path(__file__).resolve().parent.parent.parent
FEED_SCRIPT = Path(feed.__file__).resolve()
STREAM_PREFIX = "SIM_Player_"
GO2RTC_FLV = "http://127.0.0.1:1984/api/stream.flv?src={name}"
CLIP_EXTENSIONS = (".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".ts", ".mpg", ".mpeg", ".flv")
MAX_CLIP_MB = int(os.environ.get("UCP_CLIP_MAX_MB", "500"))
MAX_NAME = 100
CHANNELS = (0, 1, 2)
DEFAULT_FPS = 15


def media_dir() -> Path:
    """Clips, player control/status/cache and the generated go2rtc config. /data/media in Docker
    (the data volume), else Web/data/media (gitignored runtime state)."""
    env = os.environ.get("UCP_MEDIA_DIR")
    if env:
        return Path(env)
    if Path("/data").is_dir() and os.access("/data", os.W_OK):
        return Path("/data/media")
    return REPO / "Web" / "data" / "media"


def go2rtc_config_path(root: Optional[Path] = None) -> Path:
    return (root or media_dir()) / "player" / "go2rtc-player.yaml"


class ClipError(ValueError):
    """Bad clip name, type or size (400)."""


class ClipNotFound(LookupError):
    """No such clip (404)."""


class ClipTooLarge(ClipError):
    """Upload over the size limit (413)."""


# --------------------------------------------------------------------------- names
def normalize_mac(mac: Any) -> str:
    return re.sub(r"[^0-9A-Fa-f]", "", str(mac or "")).upper()


def stream_name(mac: str, channel: int) -> str:
    return f"{STREAM_PREFIX}{normalize_mac(mac)}_{int(channel)}"


def is_player_stream(name: Any) -> bool:
    return isinstance(name, str) and name.startswith(STREAM_PREFIX)


def safe_clip_name(name: Any) -> str:
    """A plain file name for the clip store: letters, digits, '.', '-', '_' (others become '_'),
    no folders, no leading dot, one of CLIP_EXTENSIONS. Raises ClipError."""
    raw = str(name or "").strip()
    if not raw or "/" in raw or "\\" in raw or raw in (".", "..") or "\x00" in raw:
        raise ClipError("clip name must be a plain file name")
    base, dot, ext = raw.rpartition(".")
    if not dot or not base:
        raise ClipError(f"clip name needs an extension ({', '.join(CLIP_EXTENSIONS)})")
    ext = "." + ext.lower()
    if ext not in CLIP_EXTENSIONS:
        raise ClipError(f"clip type {ext} not allowed ({', '.join(CLIP_EXTENSIONS)})")
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._-")
    if not base:
        raise ClipError("clip name has no usable characters")
    clean = base[: MAX_NAME - len(ext)] + ext
    return clean


# --------------------------------------------------------------------------- clip store
def probe_clip(path: Path, timeout: float = 15.0) -> Dict[str, Any]:
    """Duration (s), size and audio of a clip from ffprobe; {} when ffprobe is missing or fails."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return {}
    try:
        res = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height",
             "-of", "json", str(path)], capture_output=True, timeout=timeout, check=False)
        data = json.loads(res.stdout or b"{}")
    except Exception:
        return {}
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    out: Dict[str, Any] = {"hasAudio": any(s.get("codec_type") == "audio" for s in streams),
                           "hasVideo": video is not None}
    try:
        out["duration"] = round(float((data.get("format") or {}).get("duration")), 3)
    except (TypeError, ValueError):
        out["duration"] = None
    if video:
        out["width"], out["height"] = video.get("width"), video.get("height")
    return out


class ClipStore:
    """Uploaded clips in <media>/clips. Names are checked by safe_clip_name; paths never leave the folder."""

    def __init__(self, root: Optional[Path] = None, max_bytes: Optional[int] = None,
                 prober=probe_clip) -> None:
        self.root = Path(root) if root else media_dir()
        self.dir = self.root / "clips"
        self.cache_dir = self.root / "player" / "cache"
        self.max_bytes = max_bytes if max_bytes is not None else MAX_CLIP_MB * 1024 * 1024
        self._prober = prober
        self._probe_cache: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()

    def path(self, name: Any) -> Path:
        """Path of an existing clip. ClipError for a bad name, ClipNotFound if it isn't there."""
        clean = safe_clip_name(name)
        if clean != str(name).strip():
            raise ClipNotFound(f"clip not found: {name}")
        path = (self.dir / clean).resolve()
        if path.parent != self.dir.resolve() or not path.is_file():
            raise ClipNotFound(f"clip not found: {name}")
        return path

    def info(self, name: str) -> Dict[str, Any]:
        path = self.path(name)
        st = path.stat()
        key = f"{path.name}|{st.st_size}|{int(st.st_mtime)}"
        with self._lock:
            probed = self._probe_cache.get(key)
        if probed is None:
            probed = self._prober(path) or {}
            with self._lock:
                self._probe_cache[key] = probed
        return {"name": path.name, "size": st.st_size, "modified": int(st.st_mtime), **probed}

    def list(self) -> List[Dict[str, Any]]:
        if not self.dir.is_dir():
            return []
        out = []
        for p in sorted(self.dir.iterdir(), key=lambda p: p.name.lower()):
            if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in CLIP_EXTENSIONS:
                try:
                    out.append(self.info(p.name))
                except (ClipError, ClipNotFound, OSError):
                    continue
        return out

    def upload(self, name: Any, overwrite: bool = False) -> "ClipUpload":
        """Start an upload: write() chunks, then commit() (or abort())."""
        return ClipUpload(self, safe_clip_name(name), overwrite)

    def save(self, name: Any, chunks: Iterable[bytes], overwrite: bool = False) -> Dict[str, Any]:
        """Store a clip from byte chunks (size-limited, written to a temp file, then renamed)."""
        up = self.upload(name, overwrite)
        try:
            for chunk in chunks:
                up.write(chunk)
            return up.commit()
        finally:
            up.abort()

    def delete(self, name: Any) -> Dict[str, Any]:
        path = self.path(name)
        path.unlink()
        removed = self._drop_cache(path.name)
        return {"deleted": path.name, "cacheFilesRemoved": removed}

    def _drop_cache(self, clip: str) -> int:
        """Cached encodes of a clip (any channel size): cache names start with the clip's tag."""
        if not self.cache_dir.is_dir():
            return 0
        n = 0
        for kind in ("clip", "idle", "hold"):
            prefix = feed.cache_prefix(kind, clip)
            for p in self.cache_dir.glob(prefix + "*"):
                try:
                    p.unlink()
                    n += 1
                except OSError:
                    pass
        return n


class ClipUpload:
    """One clip being uploaded: a hidden temp file in the clip folder, renamed on commit."""

    def __init__(self, store: ClipStore, name: str, overwrite: bool) -> None:
        self.store, self.name = store, name
        store.dir.mkdir(parents=True, exist_ok=True)
        self.dest = store.dir / name
        if self.dest.exists() and not overwrite:
            raise FileExistsError(f"clip {name} already exists")
        self.tmp = store.dir / f".{name}.{os.getpid()}.{threading.get_ident()}.part"
        self._f: Optional[BinaryIO] = open(self.tmp, "wb")
        self.size = 0

    def write(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if self.size > self.store.max_bytes:
            raise ClipTooLarge(f"clip is larger than {self.store.max_bytes // (1024 * 1024)} MB")
        assert self._f is not None
        self._f.write(chunk)

    def commit(self) -> Dict[str, Any]:
        assert self._f is not None
        self._f.close()
        self._f = None
        if self.size == 0:
            raise ClipError("empty upload")
        os.replace(self.tmp, self.dest)
        self.store._drop_cache(self.name)
        return self.store.info(self.name)

    def abort(self) -> None:
        if self._f is not None:
            self._f.close()
            self._f = None
        if self.tmp.exists():
            self.tmp.unlink()


# --------------------------------------------------------------------------- channels
def _num(v: Any) -> Optional[float]:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if n == n and n > 0 else None


def _even(v: float) -> int:
    return max(2, int(v) // 2 * 2)


def default_bitrate(height: int) -> int:
    """Same defaults as the camera's ChangeVideoSettings reply (Unifi/wss_manager.py) by height."""
    if height >= 1080:
        return 4_000_000
    if height >= 720:
        return 2_000_000
    return 300_000


def channel_params(settings: Dict[str, Any]) -> List[Dict[str, Any]]:
    """[{channel, width, height, fps, bitrate}] for each channel the camera has, from its own
    settings: the source description streams.streamN first, then videoSettings.video.videoN+1."""
    from Unifi.drivers.channel_caps import measured_fps

    streams = settings.get("streams") or {}
    videos = ((settings.get("videoSettings") or {}).get("video") or {})
    out = []
    for ch in CHANNELS:
        stream = streams.get(f"stream{ch}") if isinstance(streams, dict) else None
        video = videos.get(f"video{ch + 1}") if isinstance(videos, dict) else None
        stream = stream if isinstance(stream, dict) else {}
        video = video if isinstance(video, dict) else {}
        if not stream:
            continue
        width = _num(stream.get("width")) or _num(video.get("width"))
        height = _num(stream.get("height")) or _num(video.get("height"))
        if not width or not height:
            continue
        fps = measured_fps(stream) or (int(round(_num(video.get("fps")))) if _num(video.get("fps")) else None) or DEFAULT_FPS
        bitrate = _num(stream.get("bitrate")) or _num(video.get("bitRateVbrMax")) or _num(video.get("bitRate"))
        out.append({"channel": ch, "width": _even(width), "height": _even(height), "fps": int(fps),
                    "bitrate": int(bitrate) if bitrate else default_bitrate(int(height))})
    return out


def player_cfg(settings: Dict[str, Any]) -> Dict[str, Any]:
    cfg = ((settings.get("sim") or {}).get("player"))
    return cfg if isinstance(cfg, dict) else {}


def player_enabled(settings: Dict[str, Any]) -> bool:
    return bool(player_cfg(settings).get("enabled"))


def player_audio(settings: Dict[str, Any]) -> bool:
    """Clip audio as AAC when the camera has a microphone (device.features.mic), unless
    sim.player.audio says otherwise. Without it the stream has no audio and the Bridge keeps
    sending silent Opus, as for the test pattern."""
    cfg = player_cfg(settings)
    if isinstance(cfg.get("audio"), bool):
        return cfg["audio"]
    return bool(((settings.get("device") or {}).get("features") or {}).get("mic"))


def feed_source(mac: str, params: Dict[str, Any], audio: bool, idle_clip: Optional[str] = None,
                root: Optional[Path] = None, python: Optional[str] = None,
                ffmpeg: Optional[str] = None) -> str:
    """go2rtc `exec:` source of one player stream."""
    parts = [python or sys.executable, str(FEED_SCRIPT), "--media", str(root or media_dir()),
             "--camera", normalize_mac(mac), "--channel", str(params["channel"]),
             "--width", str(params["width"]), "--height", str(params["height"]),
             "--fps", str(params["fps"]), "--bitrate", str(params["bitrate"])]
    if audio:
        parts.append("--audio")
    if idle_clip:
        parts += ["--idle-clip", safe_clip_name(idle_clip)]
    ff = ffmpeg if ffmpeg is not None else (shutil.which("ffmpeg") or "")
    if ff:
        parts += ["--ffmpeg", ff]
    for p in parts:
        if any(c.isspace() for c in p) or '"' in p or "'" in p:
            raise ValueError(f"path with spaces or quotes can't go into a go2rtc exec source: {p}")
    return "exec:" + " ".join(parts) + " --output {output}"


def go2rtc_streams(cameras: Iterable[Dict[str, Any]], root: Optional[Path] = None,
                   python: Optional[str] = None, ffmpeg: Optional[str] = None) -> Dict[str, str]:
    """Player streams of every camera with the player on."""
    out: Dict[str, str] = {}
    for settings in cameras:
        if not player_enabled(settings):
            continue
        mac = normalize_mac((settings.get("device") or {}).get("mac") or settings.get("mac"))
        if not mac:
            continue
        cfg = player_cfg(settings)
        params_list = cfg.get("channels") if isinstance(cfg.get("channels"), list) else None
        for params in params_list or channel_params(settings):
            out[stream_name(mac, params["channel"])] = feed_source(
                mac, params, player_audio(settings), cfg.get("idleClip") or None, root, python, ffmpeg)
    return out


def write_go2rtc_config(streams: Dict[str, str], path: Optional[Path] = None) -> bool:
    """Write the player streams config; True if it changed. An empty set removes the file."""
    path = path or go2rtc_config_path()
    content = None
    if streams:
        content = ("# Generated by the Bridge (Unifi/sim/player.py): video player streams. Do not edit.\n"
                   + yaml.safe_dump({"streams": streams}, sort_keys=True, width=4096))
    old = path.read_text(encoding="utf-8") if path.is_file() else None
    if content == old:
        return False
    if content is None:
        path.unlink()
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)
    return True


def load_camera_settings(settings_dir: Path) -> List[Dict[str, Any]]:
    out = []
    for p in sorted(Path(settings_dir).glob("*_Settings.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def refresh_go2rtc_config(settings_dir: Path, root: Optional[Path] = None) -> bool:
    """Regenerate the player streams from the camera settings files. True if the file changed."""
    root = root or media_dir()
    return write_go2rtc_config(go2rtc_streams(load_camera_settings(settings_dir), root), go2rtc_config_path(root))


# --------------------------------------------------------------------------- settings switch
def enable_updates(settings: Dict[str, Any], audio: Optional[bool] = None,
                   idle_clip: Optional[str] = None) -> Dict[str, Any]:
    """Dotted settings updates that point every channel at its player stream. The previous
    go2rtcChannel/streamUrl (and frigate.detectStream) are kept in sim.player.revert, so turning
    the player off restores them exactly. Calling it again only refreshes the options."""
    mac = normalize_mac((settings.get("device") or {}).get("mac") or settings.get("mac"))
    if not mac:
        raise ValueError("camera has no MAC in its settings (device.mac)")
    params = channel_params(settings)
    if not params:
        raise ValueError("camera has no channel with a known size (streams.streamN width/height)")
    cfg = dict(player_cfg(settings))
    revert = dict(cfg.get("revert") or {})
    updates: Dict[str, Any] = {}
    names: Dict[str, str] = {}
    for p in params:
        key = f"stream{p['channel']}"
        stream = (settings.get("streams") or {}).get(key) or {}
        new = stream_name(mac, p["channel"])
        if not is_player_stream(stream.get("go2rtcChannel")):
            revert[key] = {"go2rtcChannel": stream.get("go2rtcChannel"), "streamUrl": stream.get("streamUrl")}
        names[str(revert.get(key, {}).get("go2rtcChannel"))] = new
        updates[f"streams.{key}.go2rtcChannel"] = new
        updates[f"streams.{key}.streamUrl"] = GO2RTC_FLV.format(name=new)
    frigate = settings.get("frigate") or {}
    detect = frigate.get("detectStream") if isinstance(frigate, dict) else None
    if detect and not is_player_stream(detect):
        revert["detectStream"] = detect
        if detect in names:
            updates["frigate.detectStream"] = names[detect]
    cfg.update({"enabled": True, "revert": revert,
                "channels": params})  # sizes the feeds encode to (the camera's own channel settings)
    if audio is not None:
        cfg["audio"] = bool(audio)
    if idle_clip is not None:
        cfg["idleClip"] = safe_clip_name(idle_clip) if idle_clip else ""
    updates["sim.player"] = cfg
    return updates


def disable_updates(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Dotted settings updates that put the camera back on its own sources."""
    cfg = dict(player_cfg(settings))
    revert = cfg.get("revert") or {}
    updates: Dict[str, Any] = {}
    for ch in CHANNELS:
        key = f"stream{ch}"
        old = revert.get(key)
        stream = (settings.get("streams") or {}).get(key) or {}
        if isinstance(old, dict) and is_player_stream(stream.get("go2rtcChannel")):
            updates[f"streams.{key}.go2rtcChannel"] = old.get("go2rtcChannel")
            updates[f"streams.{key}.streamUrl"] = old.get("streamUrl")
    detect = (settings.get("frigate") or {}).get("detectStream") if isinstance(settings.get("frigate"), dict) else None
    if is_player_stream(detect):
        updates["frigate.detectStream"] = revert.get("detectStream")
    keep = {k: v for k, v in cfg.items() if k in ("audio", "idleClip")}
    updates["sim.player"] = {"enabled": False, **keep}
    return updates


# --------------------------------------------------------------------------- control
class PlayerControl:
    """Writes the control file the feeds of one camera poll, and reads their status files."""

    def __init__(self, root: Optional[Path] = None) -> None:
        self.root = Path(root) if root else media_dir()
        self._lock = threading.Lock()

    def control_path(self, mac: str) -> Path:
        return self.root / "player" / "control" / f"{normalize_mac(mac)}.json"

    def status_path(self, mac: str, channel: int) -> Path:
        return self.root / "player" / "status" / f"{normalize_mac(mac)}_{int(channel)}.json"

    def control(self, mac: str) -> Dict[str, Any]:
        return feed.read_json(self.control_path(mac))

    def _write(self, mac: str, doc: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            seq = int(self.control(mac).get("seq") or 0) + 1
            doc = {"seq": seq, **doc, "requestedAt": time.time()}
            feed.write_json(self.control_path(mac), doc)
        return doc

    def play(self, mac: str, clip: str, loop: bool = False, channels: Optional[List[int]] = None,
             duration: Optional[float] = None, hold: Any = feed.DEFAULT_HOLD_S) -> Dict[str, Any]:
        """hold: first-frame hold in seconds, rounded up to whole seconds (GOPs); 0 = none. The
        clip's own timeline starts at playAt + hold on every channel."""
        return self._write(mac, {"clip": clip, "loop": bool(loop), "channels": channels,
                                 "duration": duration, "hold": feed.hold_seconds(hold), "playAt": time.time()})

    def stop(self, mac: str) -> Dict[str, Any]:
        return self._write(mac, {"clip": None})

    def status(self, mac: str, channels: Iterable[int] = CHANNELS, now: Optional[float] = None) -> Dict[str, Any]:
        """What the camera plays: the request, and per channel what its feed reports."""
        now = time.time() if now is None else now
        control = self.control(mac)
        clip = control.get("clip")
        duration = control.get("duration") if isinstance(control.get("duration"), (int, float)) else None
        loop = bool(control.get("loop"))
        play_at = control.get("playAt")
        chans: Dict[str, Any] = {}
        playing_any = False
        for ch in channels:
            st = feed.read_json(self.status_path(mac, ch))
            if not st:
                chans[str(ch)] = {"running": False}
                continue
            updated = st.get("updatedAt") or 0
            running = st.get("state") != "stopped" and now - updated < 5
            entry = {"running": running, "state": st.get("state") if running else "stopped",
                     "clip": st.get("clip"), "size": st.get("size"), "fps": st.get("fps"),
                     "bitrate": st.get("bitrate"), "audio": st.get("audio"), "frames": st.get("frames")}
            if st.get("lastError"):
                entry["lastError"] = st["lastError"]
            if running and st.get("state") == "clip":
                entry["holding"] = bool(st.get("holding"))
                if st.get("clipStartedAt"):
                    entry["position"] = round(max(0.0, now - float(st["clipStartedAt"])), 1)
                playing_any = True
            chans[str(ch)] = entry
        out: Dict[str, Any] = {"camera": normalize_mac(mac), "requested": clip, "loop": loop,
                               "channels": chans, "playing": playing_any}
        if clip and isinstance(play_at, (int, float)):
            hold = feed.hold_seconds(control.get("hold"))
            pos = now - play_at - hold  # the clip's own timeline starts after the first-frame hold
            out["hold"] = hold
            out["holding"] = pos < 0
            pos = max(0.0, pos)
            if duration:
                if loop:
                    pos %= duration
                elif pos >= duration:
                    out["requested"] = None
                    out["finished"] = clip
                    return out
                out["endsAt"] = None if loop else round(play_at + hold + duration, 3)
            out["position"] = round(pos, 1)
            out["duration"] = duration
            out["startedAt"] = play_at
        return out
