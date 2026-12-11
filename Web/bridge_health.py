"""Health view for the Bridge GUI (the Status page, #/): GET /api/bridge/health.

One JSON with, per camera, the Protect connection, each stream channel (forwarder to Protect,
warm source reader, audio, the go2rtc source), what can be said about recording in Protect, and
Frigate; plus a container summary (Bridge, go2rtc, Frigate, iGPU).

Raw state comes from the camera runtimes (StreamDriver.health_snapshot(), the WSS manager),
go2rtc's /api/streams and Frigate's /api/stats. The evaluate_* functions below are pure: they
turn that raw state into a level (ok / warn / bad, or off / unknown) and reasons in words.

Recording in Protect (recordingEnd / recordingEndLQ) is not visible from the Bridge: Protect
never tells a camera whether it stores its video (no message on the camera websocket carries
recording or storage state). What the Bridge does see is Protect re-opening the recorded
channels (High, Low) outside a reconnect, which is how a failing recording shows up here.

Nothing here touches a camera's event loop: the snapshots copy plain values from other threads.
Nothing returned contains a URL, password or token.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import requests
from fastapi import APIRouter

GO2RTC_API = "http://127.0.0.1:1984"
FRIGATE_API = "http://127.0.0.1:5000"
CHANNELS = (("video1", "High", 0), ("video2", "Medium", 1), ("video3", "Low", 2))
RECORDED = ("video1", "video3")  # Protect records High (recordingEnd) and Low (recordingEndLQ)

WRITE_WARN, WRITE_BAD = 5.0, 15.0      # s since the forwarder last wrote to Protect
SOURCE_WARN, SOURCE_BAD = 5.0, 15.0    # s since the source reader last got a tag
GO2RTC_WARN, GO2RTC_BAD = 10.0, 20.0   # s go2rtc's producer bytes_recv has not moved
AUDIO_WARN = 10.0                      # s without real Opus while the source has audio
OPEN_WINDOW = 600.0                    # Protect re-opens counted over the last 10 min
CONNECT_GRACE = 60.0                   # opens this soon after (re)connecting are the normal setup
OPENS_WARN, OPENS_BAD = 2, 5           # Protect re-opens of High/Low in OPEN_WINDOW
NEW_CONNECTION = 600.0                 # a reconnect younger than this is reported

RANK = {"off": 0, "ok": 1, "unknown": 1, "warn": 2, "bad": 3}


def worst(levels: Iterable[str]) -> str:
    """The most serious level; "ok" when there is nothing to judge."""
    best = "ok"
    for level in levels:
        if RANK.get(level, 1) > RANK.get(best, 1):
            best = level
    return best


def fmt_age(seconds: Optional[float]) -> str:
    if seconds is None:
        return "never"
    s = int(round(seconds))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    if s < 86400:
        return f"{s // 3600} h {s % 3600 // 60} min"
    return f"{s // 86400} d {s % 86400 // 3600} h"


def _row(level: str, text: str, reasons: Optional[List[str]] = None, **details: Any) -> Dict[str, Any]:
    return {"level": level, "text": text, "reasons": reasons or [], **details}


# --------------------------------------------------------------------------- #
# Change tracking (go2rtc bytes_recv, real Opus packets): "has it moved lately?" #
# --------------------------------------------------------------------------- #
class ChangeTracker:
    """Remembers a counter per key between health requests (every 5 s while the page is open).

    observe() returns (seconds since the value last changed, rate per second since the previous
    sample). Both are None on the first sample: one value alone can't say whether it advances."""

    def __init__(self, forget_after: float = 600.0) -> None:
        self._seen: Dict[str, Tuple[float, float, float]] = {}  # key -> (value, sampled at, changed at)
        self._lock = threading.Lock()
        self.forget_after = forget_after

    def observe(self, key: str, value: Optional[float], now: float) -> Tuple[Optional[float], Optional[float]]:
        if value is None:
            return None, None
        with self._lock:
            prev = self._seen.get(key)
            if prev is None or now - prev[1] > self.forget_after:
                self._seen[key] = (value, now, now)
                return None, None
            old, sampled, changed = prev
            rate = (value - old) / (now - sampled) if now > sampled and value >= old else None
            if value != old:
                changed = now
            self._seen[key] = (value, now, changed)
            return now - changed, rate


# --------------------------------------------------------------------------- #
# go2rtc                                                                        #
# --------------------------------------------------------------------------- #
def go2rtc_stream_info(streams: Optional[Dict[str, Any]], name: Optional[str]) -> Optional[Dict[str, Any]]:
    """Numbers for one go2rtc stream (producer URLs hold camera passwords: never copied out).
    None when go2rtc wasn't reachable or there is no name."""
    if streams is None or not name:
        return None
    entry = streams.get(name)
    if not isinstance(entry, dict):
        return {"name": name, "found": False}
    producers = [p for p in (entry.get("producers") or []) if isinstance(p, dict)]
    active = [p for p in producers if "bytes_recv" in p or p.get("receivers")]
    return {
        "name": name,
        "found": True,
        "producers": len(producers),
        "active": len(active),
        "bytesRecv": sum(int(p.get("bytes_recv") or 0) for p in active) if active else None,
        "consumers": len(entry.get("consumers") or []),
    }


def source_name(stream_cfg: Dict[str, Any]) -> Optional[str]:
    """The go2rtc stream a channel reads: go2rtcChannel, else src= of a go2rtc stream URL."""
    name = stream_cfg.get("go2rtcChannel")
    if name:
        return str(name)
    url = stream_cfg.get("streamUrl")
    if isinstance(url, str) and url.startswith(GO2RTC_API):
        src = parse_qs(urlparse(url).query).get("src")
        return src[0] if src else None
    return None


# --------------------------------------------------------------------------- #
# Pure evaluations                                                              #
# --------------------------------------------------------------------------- #
def evaluate_protect(p: Dict[str, Any]) -> Dict[str, Any]:
    """p: running, adopted, connected, connectedFor, lastMessageAgo, connects, and about the video
    source: sourceGoneSince (unix seconds), sourceGoneFor (s), waitingForVideo."""
    if not p.get("running"):
        return _row("off", "Camera stopped")
    since = p.get("sourceGoneSince")
    if since is not None:
        when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(since))
        reason = (f"Camera: the camera itself is not answering, no video for "
                  f"{fmt_age(p.get('sourceGoneFor'))} (since {when}). Check its power and network.")
        if not p.get("connected"):
            reason += " Protect shows it as disconnected; it reconnects by itself."
        return _row("bad", f"Camera not answering since {when}", [reason])
    if p.get("waitingForVideo") and not p.get("connected"):
        return _row("warn", "Waiting for the camera's video",
                    ["Camera: no video yet; it connects to Protect as soon as the video is there"])
    if not p.get("adopted"):
        return _row("warn", "Not adopted yet", ["Protect: not adopted yet (adopt it in Protect)"])
    if not p.get("connected"):
        return _row("bad", "Not connected", ["Protect: camera websocket not connected"])
    text = f"Connected {fmt_age(p.get('connectedFor'))}"
    if p.get("lastMessageAgo") is not None:
        text += f" · last message {fmt_age(p['lastMessageAgo'])} ago"
    connected_for, connects = p.get("connectedFor"), int(p.get("connects") or 0)
    if connects > 1 and connected_for is not None and connected_for < NEW_CONNECTION:
        return _row("warn", text, [f"Protect: reconnected {fmt_age(connected_for)} ago "
                                   f"({connects} connections since the camera started)"])
    return _row("ok", text)


def recent_protect_opens(opens: Iterable[Tuple[float, bool]], connected_for: Optional[float]) -> List[float]:
    """Ages of the Protect (re)opens in the last OPEN_WINDOW that were not part of a (re)connect:
    after a connect Protect opens each channel once or twice; later opens mean it dropped the
    stream and asked again."""
    out = []
    for ago, by_protect in opens:
        if not by_protect or ago > OPEN_WINDOW:
            continue
        if connected_for is not None and ago > connected_for - CONNECT_GRACE:
            continue  # before or right after this connection started
        out.append(ago)
    return out


def evaluate_channel(label: str, vid: str, ch: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    """One channel. ch: forwarder, source (tap health), opens, lastEnd from health_snapshot();
    plus go2rtc (go2rtc_stream_info + stalledFor/rate), opusStalledFor. ctx: running, connected,
    connectedFor, pushMode."""
    if not ctx.get("running"):
        return _row("off", "Camera stopped", audio="none")
    reasons: List[str] = []
    levels: List[str] = []

    def problem(level: str, msg: str) -> None:
        levels.append(level)
        reasons.append(f"{label}: {msg}")

    parts: List[str] = []
    fwd = ch.get("forwarder") or None
    recorded = vid in RECORDED
    sending = bool(fwd and fwd.get("running"))
    if sending:
        last = fwd.get("lastWriteAgo")
        if last is None:
            started = fwd.get("startedAgo") or 0.0
            parts.append("opened, nothing sent yet")
            if started >= WRITE_BAD:
                problem("bad", f"nothing sent to Protect since it opened {fmt_age(started)} ago")
            elif started >= WRITE_WARN:
                problem("warn", f"nothing sent to Protect yet ({fmt_age(started)} after opening)")
        else:
            parts.append(f"sending · last write {fmt_age(last)} ago")
            if last >= WRITE_BAD:
                problem("bad", f"nothing sent to Protect for {fmt_age(last)}")
            elif last >= WRITE_WARN:
                problem("warn", f"nothing sent to Protect for {fmt_age(last)}")
    elif ctx.get("connected"):
        end = ch.get("lastEnd")
        ended = f" (stopped {fmt_age(end['ago'])} ago: {end['reason']})" if end else ""
        if recorded:
            if (ctx.get("connectedFor") or 0) < CONNECT_GRACE:
                parts.append("waiting for Protect to open it")
                problem("warn", "waiting for Protect to open it")
            else:
                parts.append("not sending")
                problem("bad", f"not sending to Protect{ended}")
        else:
            parts.append("idle (Protect opens it for live view)")
    else:
        parts.append("not sending (Protect not connected)")

    src = ch.get("source")
    if src is not None:
        if not src.get("running"):
            problem("bad", "source reader not running")
        else:
            age = src.get("lastDataAgo")
            if age is None:
                problem("warn", "source reader has no data yet")
            elif age >= SOURCE_BAD:
                problem("bad", f"no data from source for {fmt_age(age)}")
            elif age >= SOURCE_WARN:
                problem("warn", f"no data from source for {fmt_age(age)}")
    elif ctx.get("pushMode", "protect_native") == "protect_native" and ctx.get("connected"):
        if sending or recorded:
            problem("warn", "no source reader")

    audio = "unknown"
    if src is not None and not src.get("hasAudio"):
        audio = "silent"  # the source has no audio: silent Opus by design
    elif sending and fwd.get("opusReal") is not None:
        if src is not None and src.get("hasAudio") and not fwd.get("opusEncoder"):
            audio = "silent"
            problem("warn", "Opus encoder not running, sending silent audio")
        elif (ch.get("opusStalledFor") or 0) >= AUDIO_WARN:
            audio = "silent"
            problem("warn", f"no real audio for {fmt_age(ch['opusStalledFor'])}, sending silent Opus")
        elif fwd.get("opusReal"):
            audio = "real"
    elif not sending and src is not None and src.get("hasAudio"):
        audio = "real"  # ready; nothing is being sent

    g = ch.get("go2rtc")
    if g is not None:
        if not g.get("found"):
            problem("warn", f"source stream {g['name']} not in go2rtc")
        elif not g.get("active"):
            problem("bad", f"go2rtc: {g['name']} has no active producer (camera not delivering)")
        elif (g.get("stalledFor") or 0) >= GO2RTC_BAD:
            problem("bad", f"go2rtc: no data from the camera for {fmt_age(g['stalledFor'])}")
        elif (g.get("stalledFor") or 0) >= GO2RTC_WARN:
            problem("warn", f"go2rtc: no data from the camera for {fmt_age(g['stalledFor'])}")

    opens = recent_protect_opens(ch.get("opens") or [], ctx.get("connectedFor"))
    if recorded and len(opens) >= OPENS_BAD:
        problem("bad", f"Protect re-opened it {len(opens)}× in 10 min")
    elif recorded and len(opens) >= OPENS_WARN:
        problem("warn", f"Protect re-opened it {len(opens)}× in 10 min")

    level = worst(levels) if levels else "ok"
    return _row(level, " · ".join(parts), reasons, audio=audio, reopens10m=len(opens))


def evaluate_recording(channels: Dict[str, Dict[str, Any]], ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Recording in Protect is not visible from the Bridge; report what is (the recorded channels
    flowing, and Protect re-opening them)."""
    base = "Not visible from the Bridge (Protect doesn't tell the camera whether it records)"
    if not ctx.get("running"):
        return _row("off", "Camera stopped", visible=False)
    if not ctx.get("connected"):
        return _row("unknown", base, visible=False)
    labels = {vid: label for vid, label, _ in CHANNELS}
    reopened = [(labels[vid], channels[vid]["reopens10m"]) for vid in RECORDED
                if vid in channels and channels[vid].get("reopens10m", 0) >= OPENS_WARN]
    if reopened:
        what = ", ".join(f"{label} {n}×" for label, n in reopened)
        return _row("warn", f"{base}. Protect keeps re-opening the recorded streams ({what} in 10 min)",
                    [f"Recording: Protect re-opened {what} in 10 min; check the timeline in Protect for gaps"],
                    visible=False)
    broken = [labels[vid] for vid in RECORDED if channels.get(vid, {}).get("level") == "bad"]
    if broken:
        return _row("warn", f"{base}. {' and '.join(broken)} not reaching Protect, so it can't record them",
                    [f"Recording: {' and '.join(broken)} not reaching Protect"], visible=False)
    return _row("unknown", f"{base}. High and Low reach Protect", visible=False)


def evaluate_frigate(enabled: bool, cam: Optional[Dict[str, Any]], stats: Optional[Dict[str, Any]],
                     frigate_up: bool, websocket: Optional[bool]) -> Dict[str, Any]:
    """cam: this camera in /api/frigate/status; stats: its entry in Frigate's /api/stats."""
    if not enabled:
        return _row("off", "Not enabled for this camera")
    if not frigate_up:
        return _row("bad", "Frigate not reachable", ["Frigate: not reachable"])
    if cam is None:
        return _row("warn", "Not in Frigate's config yet", ["Frigate: camera not in Frigate's config yet"])
    reasons: List[str] = []
    levels: List[str] = []
    det, aud = cam.get("detection") or {}, cam.get("audio") or {}
    info = {"frigateCamera": cam.get("frigateCamera"), "detectStream": cam.get("detectStream"),
            "detectionsSent": det.get("sent", 0), "audioSent": aud.get("sent", 0)}
    if websocket is False:
        levels.append("warn")
        reasons.append("Frigate: websocket down, detections don't reach Protect")
    if not stats:
        levels.append("warn")
        reasons.append("Frigate: no stats for this camera")
        return _row(worst(levels), "No stats from Frigate", reasons, **info)
    fps, expected = stats.get("camera_fps"), stats.get("expected_fps")
    info.update({"cameraFps": fps, "detectionFps": stats.get("detection_fps"), "expectedFps": expected,
                 "skippedFps": stats.get("skipped_fps"), "audioRms": stats.get("audio_rms"),
                 "audioDbfs": stats.get("audio_dBFS"), "quality": stats.get("connection_quality"),
                 "stallsLastHour": stats.get("stalls_last_hour"), "reconnectsLastHour": stats.get("reconnects_last_hour")})
    if not fps:
        levels.append("bad")
        reasons.append("Frigate: gets no frames (0 fps)")
    elif expected and fps < 0.5 * expected:
        levels.append("warn")
        reasons.append(f"Frigate: {fps} fps of {expected} expected")
    if (stats.get("reconnects_last_hour") or 0) > 0:
        levels.append("warn")
        reasons.append(f"Frigate: stream reconnected {stats['reconnects_last_hour']}× in the last hour")
    if (stats.get("stalls_last_hour") or 0) >= 3:
        levels.append("warn")
        reasons.append(f"Frigate: stream stalled {stats['stalls_last_hour']}× in the last hour")
    text = f"detect {stats.get('detection_fps', 0)} fps · camera {fps or 0} fps"
    return _row(worst(levels) if levels else "ok", text, reasons, **info)


def evaluate_container(bridge_uptime: float, go2rtc: Optional[Dict[str, Any]], frigate: Optional[Dict[str, Any]],
                       frigate_version: Optional[str] = None) -> List[Dict[str, Any]]:
    """Rows for the container card. go2rtc: /api/streams or None; frigate: /api/stats or None."""
    rows = [_row("ok", f"Up {fmt_age(bridge_uptime)}", key="bridge", label="Bridge")]
    if go2rtc is None:
        rows.append(_row("bad", "Not reachable", ["go2rtc: not reachable"], key="go2rtc", label="go2rtc"))
    else:
        rows.append(_row("ok", f"Up · {len(go2rtc)} streams", key="go2rtc", label="go2rtc"))
    if frigate is None:
        rows.append(_row("bad", "Not reachable", ["Frigate: not reachable"], key="frigate", label="Frigate"))
        rows.append(_row("unknown", "Not reported (Frigate not reachable)", key="gpu", label="iGPU"))
        return rows
    service = frigate.get("service") or {}
    detectors = frigate.get("detectors") or {}
    parts = [f"Up {fmt_age(service.get('uptime'))}" if service.get("uptime") is not None else "Up"]
    version = service.get("version") or frigate_version
    if version:
        parts.append(str(version).split("-")[0])
    for name, d in sorted(detectors.items()):
        if isinstance(d, dict) and d.get("inference_speed") is not None:
            parts.append(f"detector {name} {d['inference_speed']} ms")
    if frigate.get("detection_fps") is not None:
        parts.append(f"detect {frigate['detection_fps']} fps")
    rows.append(_row("ok", " · ".join(parts), key="frigate", label="Frigate"))
    gpus = frigate.get("gpu_usages") or {}
    if not gpus:
        rows.append(_row("unknown", "Not reported by Frigate", key="gpu", label="iGPU"))
    for name, g in sorted(gpus.items()):
        if not isinstance(g, dict):
            continue
        bits = [f"{g['gpu']} busy" if g.get("gpu") else None,
                f"compute {g['compute']}" if g.get("compute") else None,
                f"decode {g['dec']}" if g.get("dec") else None]
        rows.append(_row("ok", " · ".join(b for b in bits if b) or "No numbers", key="gpu", label=name))
    return rows


def evaluate_frigate_link(status: Dict[str, Any]) -> Dict[str, Any]:
    """The Bridge's link to Frigate (Web/frigate_bridge.py): websocket for events, model."""
    model = status.get("model") or "–"
    sent = sum(int(((c.get("detection") or {}).get("sent") or 0)) for c in (status.get("cameras") or {}).values())
    text = f"model {model} · {status.get('eventsIn', 0)} events in · {sent} detections sent"
    if status.get("websocket"):
        return _row("ok", f"Websocket connected · {text}", key="frigate-ws", label="Frigate events")
    reason = "Frigate events: websocket down, detections don't reach Protect"
    if status.get("error"):
        reason += f" ({status['error']})"
    return _row("warn", f"Websocket down · {text}", [reason], key="frigate-ws", label="Frigate events")


# --------------------------------------------------------------------------- #
# Collection                                                                    #
# --------------------------------------------------------------------------- #
def _protect_state(item: Dict[str, Any], runtime: Any, now: float) -> Dict[str, Any]:
    manager = getattr(getattr(runtime, "wss_service", None), "_manager", None) if runtime is not None else None
    protocol = getattr(manager, "protocol", None)
    connected = bool(item.get("connected"))
    connected_at = getattr(manager, "connected_at", None) if connected else None
    last_rx = getattr(protocol, "last_rx", None)
    source = item.get("source") or {}
    gone_since = None if source.get("online", True) else source.get("since")
    waiting = getattr(getattr(runtime, "wss_service", None), "source_waiting", None)
    return {
        "sourceGoneSince": gone_since,
        "sourceGoneFor": None if gone_since is None else max(0.0, now - gone_since),
        "waitingForVideo": bool(waiting and waiting()),
        "running": bool(item.get("running")),
        "adopted": bool(item.get("adopted")),
        "connected": connected,
        "connectedFor": max(0.0, now - connected_at) if connected_at else None,
        "lastMessageAgo": max(0.0, now - last_rx) if last_rx else None,
        "connects": getattr(manager, "connects", 0) if manager is not None else 0,
    }


def _settings_dict(runtime: Any, key: str) -> Any:
    try:
        return runtime.settings.get(key)
    except Exception:
        return None


def camera_health(item: Dict[str, Any], runtime: Any, data: Dict[str, Any], streams: Optional[Dict[str, Any]],
                  frigate_status: Optional[Dict[str, Any]], frigate_stats: Optional[Dict[str, Any]],
                  tracker: ChangeTracker, now: float, mono: float,
                  sampled: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Health of one camera. data: its settings (file, or the running settings). sampled: go2rtc
    streams already measured in this request (channels and cameras can share a source stream;
    sampling it twice at the same moment would read as "not advancing")."""
    sampled = {} if sampled is None else sampled
    protect = _protect_state(item, runtime, now)
    snap: Dict[str, Any] = {}
    driver = getattr(runtime, "driver", None) if runtime is not None else None
    if driver is not None and hasattr(driver, "health_snapshot"):
        try:
            snap = driver.health_snapshot()
        except Exception:
            snap = {}
    push_mode = ((data.get("stream") or {}).get("pushMode")) or "protect_native"
    ctx = {"running": protect["running"], "connected": protect["connected"],
           "connectedFor": protect["connectedFor"], "pushMode": push_mode}
    key_base = item.get("settings") or ""
    channels: Dict[str, Dict[str, Any]] = {}
    out_channels = []
    for vid, label, idx in CHANNELS:
        cfg = (data.get("streams") or {}).get(f"stream{idx}")
        if not isinstance(cfg, dict):
            continue
        raw = dict(snap.get(vid) or {})
        name = source_name(cfg)
        if name in sampled:
            g = dict(sampled[name]) if sampled[name] is not None else None
        else:
            g = go2rtc_stream_info(streams, name)
            if g is not None and g.get("bytesRecv") is not None:
                stalled, rate = tracker.observe(f"go2rtc:{name}", g["bytesRecv"], mono)
                g["stalledFor"], g["kbps"] = stalled, None if rate is None else round(rate * 8 / 1000)
            if name:
                sampled[name] = g
        raw["go2rtc"] = g
        fwd = raw.get("forwarder") or {}
        if fwd.get("running") and fwd.get("opusReal") is not None:
            raw["opusStalledFor"], _ = tracker.observe(f"opus:{key_base}:{vid}", fwd["opusReal"], mono)
        row = evaluate_channel(label, vid, raw, ctx)
        src = raw.get("source") or {}
        row.update({
            "vid": vid, "label": label, "sourceName": name,
            "forwarder": {k: fwd.get(k) for k in ("running", "lastWriteAgo", "startedAgo")} if fwd else None,
            "reader": {k: src.get(k) for k in ("running", "lastDataAgo", "restarts", "warm")} if src else None,
            "go2rtc": {k: g.get(k) for k in ("found", "active", "consumers", "stalledFor", "kbps")} if g else None,
            "lastEnd": raw.get("lastEnd"),
        })
        channels[vid] = row
        out_channels.append(row)

    fcfg = data.get("frigate") or {}
    fstat_cams = (frigate_status or {}).get("cameras") or {}
    fcam = fstat_cams.get(item.get("settings"))
    fstats = None
    if fcam and frigate_stats:
        fstats = (frigate_stats.get("cameras") or {}).get(fcam.get("frigateCamera"))
    frigate_row = evaluate_frigate(bool(fcfg.get("enabled")), fcam, fstats, frigate_stats is not None,
                                   (frigate_status or {}).get("websocket") if frigate_status else None)
    protect_row = evaluate_protect(protect)
    protect_row.update({k: protect[k] for k in ("connected", "adopted", "connectedFor", "lastMessageAgo", "connects")})
    recording = evaluate_recording(channels, ctx)
    rows = [protect_row, *out_channels, recording, frigate_row]
    reasons = [r for row in rows for r in row.get("reasons", [])]
    level = "off" if not protect["running"] else worst(row["level"] for row in rows)
    return {
        "settings": item.get("settings"),
        "name": item.get("name") or (item.get("settings") or "").replace("_Settings.json", ""),
        "model": item.get("model"),
        "running": protect["running"],
        "level": level,
        "reasons": reasons,
        "protect": protect_row,
        "channels": out_channels,
        "recording": recording,
        "frigate": frigate_row,
    }


def build_health_router(camera_manager: Any, frigate: Any = None, http_get: Callable[..., Any] = requests.get,
                        started_at: Optional[float] = None, clock: Callable[[], float] = time.time,
                        monotonic: Callable[[], float] = time.monotonic) -> APIRouter:
    router = APIRouter()
    tracker = ChangeTracker()
    started = started_at if started_at is not None else clock()

    def _json(url: str) -> Optional[Dict[str, Any]]:
        try:
            r = http_get(url, timeout=3)
            r.raise_for_status()
            data = r.json()
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    @router.get("/api/bridge/health")
    def health():
        """Health of every camera and of the container (the Status page polls this every 5 s)."""
        now, mono = clock(), monotonic()
        streams = _json(f"{GO2RTC_API}/api/streams")
        stats = _json(f"{FRIGATE_API}/api/stats")
        fstatus = None
        if frigate is not None:
            try:
                fstatus = frigate.status()
            except Exception:
                fstatus = None
        runtimes = dict(getattr(camera_manager, "runtimes", {}) or {})
        cameras = []
        sampled: Dict[str, Any] = {}
        for item in camera_manager.list():
            runtime = runtimes.get(item.get("settings"))
            data: Dict[str, Any] = {}
            if runtime is not None:
                for key in ("streams", "stream", "frigate"):
                    value = _settings_dict(runtime, key)
                    if isinstance(value, dict):
                        data[key] = value
            else:
                try:
                    data = json.loads(camera_manager._path(item["settings"]).read_text(encoding="utf-8"))
                except Exception:
                    data = {}
            cameras.append(camera_health(item, runtime, data, streams, fstatus, stats, tracker, now, mono, sampled))
        container = evaluate_container(now - started, streams, stats)
        if fstatus is not None:
            container.append(evaluate_frigate_link(fstatus))
        running = [c for c in cameras if c["running"]]
        return {
            "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "level": worst([c["level"] for c in running] + [r["level"] for r in container]),
            "counts": {lvl: sum(1 for c in cameras if c["level"] == lvl) for lvl in ("ok", "warn", "bad", "off")},
            "container": container,
            "cameras": cameras,
            "thresholds": {"writeWarn": WRITE_WARN, "writeBad": WRITE_BAD, "sourceWarn": SOURCE_WARN,
                           "sourceBad": SOURCE_BAD, "go2rtcWarn": GO2RTC_WARN, "go2rtcBad": GO2RTC_BAD,
                           "reopenWindow": OPEN_WINDOW, "reopensWarn": OPENS_WARN, "reopensBad": OPENS_BAD},
        }

    return router
