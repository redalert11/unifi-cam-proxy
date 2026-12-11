"""
wss_manager.py

Structured UniFi Protect AVClient WebSocket manager with:
  1. Configuration helpers and small utilities.
  2. Message dataclasses + schema validation.
  3. Logging filters and optional message capture.
  4. Handler registry with dedicated handler groups.
  5. Protocol core responsible for parsing/dispatching.
  6. Thread wrapper that owns connection + reconnection logic.

"""

# Debug tip: on the UniFi Protect controller, run `tail -f /volume1/.srv/unifi-protect/logs/cameras.log` to watch camera logs live.

# TODO: remove temporary settings once handshake is stable: wss.minimalMode, wss.skipHello.

# TODO (Protect interoperability backlog):
# - ChangeSmartMotionSettings: accept/ack enhanced motion config (sample payload sanitized from debug log).
# - SmartMotionTest: respond to linger test probes (sample payload sanitized, only contains lingerTestStopSec).
# - ChangeAudioEventsSettings: persist audio alarm enable flags (payload enumerates enableAlrm* booleans).
# - ChangeSmartDetectSettings: store/respond to smart detect profile + region/zones (payload sanitized; includes region code and zone maps).

from __future__ import annotations

import asyncio
import copy
import io
import json
import logging
import os
import re
import ssl
import threading
import time
import subprocess
import uuid
from collections import deque
from urllib.parse import parse_qs, urlparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, Optional, Tuple

import hashlib
from PIL import Image
import websockets  # type: ignore
from websockets.client import WebSocketClientProtocol  # type: ignore
from websockets.exceptions import ConnectionClosed  # type: ignore

from Unifi import snapshot_crops
from Unifi.drivers.stream_driver import StreamDriver, push_target
from Unifi.sim.motion import (
    FUNCTION_NAME as MOTION_FUNCTION_NAME,
    UPDATE_INTERVAL_S as MOTION_UPDATE_INTERVAL_S,
    MotionSimulator,
)
from Unifi.sim.smart_detect import (
    FUNCTION_NAME as SMART_FUNCTION_NAME,
    UPDATE_INTERVAL_S as SMART_UPDATE_INTERVAL_S,
    SmartDetectSimulator,
)
from Unifi.sim.day_night import DayNightSimulator
from Unifi.sim.audio import (
    FUNCTION_NAME as AUDIO_FUNCTION_NAME,
    UPDATE_INTERVAL_S as AUDIO_UPDATE_INTERVAL_S,
    AudioSimulator,
)

RING_SNAPSHOT_LOG_S = 30  # after a doorbell ring, log every snapshot Protect asks for this long


# --------------------------------------------------------------------------- #
# 1. Config & small utilities                                                 #
# --------------------------------------------------------------------------- #


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_hostport(hostport: str, default_port: int = 7442) -> Tuple[str, int]:
    if ":" in hostport:
        host, port_s = hostport.rsplit(":", 1)
        try:
            return host, int(port_s)
        except ValueError:
            return host, default_port
    return hostport, default_port


def _get_setting(settings, keys: Iterable[str], allow_empty: bool = False) -> Any:
    for key in keys:
        val = settings.get(key)
        if val is None:
            continue
        if isinstance(val, str) and not val.strip() and not allow_empty:
            continue
        return val
    return None


def client_cert_paths(settings) -> Tuple[str, str]:
    """Client cert/key for this camera's connections to Protect.

    Protect remembers the certificate a camera was adopted with. Several cameras share one Bridge
    container, so a camera adopted elsewhere keeps its own pair in certs/<MAC>/ next to the shared
    cert.pem (e.g. /data/certs/00005E005302/cert.pem). Without one, the shared pair is used.
    """
    try:
        mac = str(settings.get("device.mac") or settings.get("mac") or "").upper().replace(":", "")
    except Exception:
        mac = ""
    if mac:
        base = Path("cert.pem").resolve().parent / mac
        cert, key = base / "cert.pem", base / "key.pem"
        if cert.is_file() and key.is_file():
            return str(cert), str(key)
    return "cert.pem", "key.pem"


def _require_setting(settings, keys: Iterable[str], name: str, allow_empty: bool = False) -> Any:
    val = _get_setting(settings, keys, allow_empty=allow_empty)
    if val is None:
        raise ValueError(f"Missing required setting: {name}")
    return val


def _extract_semver(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    match = re.search(r"(\d+\.\d+\.\d+)", value)
    if not match:
        return ""
    return match.group(1)


def _semver_safe_fw_version(fw_version: str, semver: str) -> str:
    if re.match(r"^\d+\.\d+\.\d+(?:\+[0-9A-Za-z.-]+)?$", fw_version or ""):
        return fw_version
    base = semver or _extract_semver(fw_version) or "0.0.0"
    if not fw_version:
        return base
    build = re.sub(r"[^0-9A-Za-z.-]", ".", fw_version).strip(".")
    if build:
        return f"{base}+{build}"
    return base



_VIDEO_CHANNEL_RE = re.compile(r"^video\d+$")
_VIDEO_MODE_KEYS = ("videoMode", "hdrMode", "downScaleMode")


def _requested_modes(payload: Any) -> Dict[str, str]:
    """videoMode/hdrMode/downScaleMode that Protect sets in this ChangeVideoSettings message
    (top level or inside "video"), before any merge with stored settings."""
    out: Dict[str, str] = {}
    if not isinstance(payload, dict):
        return out
    video = payload.get("video") if isinstance(payload.get("video"), dict) else {}
    for key in _VIDEO_MODE_KEYS:
        for value in (payload.get(key), video.get(key)):
            if isinstance(value, dict):  # older wrapped form {"videoMode": {"videoMode": "x"}}
                value = value.get(key)
            if isinstance(value, str) and value:
                out[key] = value
                break
    return out


def _normalize_video_mode_keys(video: Dict[str, Any]) -> None:
    """Unwrap videoMode/hdrMode/downScaleMode inside a ChangeVideoSettings "video" dict.

    These are plain values on a real camera. Earlier replies sent them as objects
    ({"videoMode": {"videoMode": "default", ...}}); Protect stored that and kept sending it
    back, so unwrap to the inner value (or drop it if there is none).
    """
    for key in _VIDEO_MODE_KEYS:
        value = video.get(key)
        if isinstance(value, dict):
            inner = value.get(key)
            if isinstance(inner, (str, int, float)) and not isinstance(inner, bool):
                video[key] = inner
            else:
                video.pop(key, None)


def _default_bitrate(height: int) -> int:
    """Per-channel max bitrate when the stream has none configured (real G4: 10M/2M/300k)."""
    if height >= 1080:
        return 4_000_000
    if height >= 720:
        return 2_000_000
    return 300_000


def _channel_rate_fields(width: int, height: int, stream: Dict[str, Any]) -> Dict[str, Any]:
    """Bitrate/fps fields a real G4 reports per channel in its ChangeVideoSettings reply.

    Protect sets channel.bitrate from bitRateVbrMax (clamped to validBitrateRange*) and its
    "Auto" live-view quality switches channels by bitrate. Without them every simulated camera's channel had
    bitrate None: fixed quality on the phone played, Auto did not.
    """
    from Unifi.drivers.channel_caps import GENERIC_BITRATE_MAX, GENERIC_BITRATE_MIN, measured_fps

    fps = measured_fps(stream) or 24
    try:
        bitrate = int(stream.get("bitrate") or 0) or _default_bitrate(int(height or 0))
    except (TypeError, ValueError):
        bitrate = _default_bitrate(int(height or 0))
    # The stream's measured frame rate is the only one it delivers; the real ranges are laid over
    # these defaults after the merge with Protect's entries (Unifi/drivers/channel_caps.py).
    return {
        "fps": fps,
        "maxFps": fps,
        "validFpsValues": [fps],
        "bitRateVbrMax": bitrate,
        "bitRateCbrAvg": bitrate // 2,
        "bitRateVbrMin": GENERIC_BITRATE_MIN,
        "validBitrateRangeMin": GENERIC_BITRATE_MIN,
        "validBitrateRangeMax": GENERIC_BITRATE_MAX,
        "isCbr": False,
    }

# Optional modules may add to a camera's features (docs/modules.md). The web app sets the hook; the core never
# imports a module and runs the same without one.
CameraFeaturesHook = Callable[[Any, Dict[str, Any]], Dict[str, Any]]
_camera_features_hook: Optional[CameraFeaturesHook] = None


def set_camera_features_hook(hook: Optional[CameraFeaturesHook]) -> None:
    """`hook(camera_settings, features) -> features`, or None to remove it."""
    global _camera_features_hook
    _camera_features_hook = hook


class NotConnectedError(RuntimeError):
    """No live camera websocket to send on."""


@dataclass
class WssConfig:
    use_secure_transfer: bool = True
    log_only: set[str] = field(default_factory=set)
    silence: set[str] = field(default_factory=set)
    default_noisy: set[str] = field(
        default_factory=lambda: {
            "NetworkStatus",
            "GetSystemStats",
            "ubnt_avclient_paramAgreement",
            "ChangeOsdSettings",
            "ChangeSoundLedSettings",
            "ChangeTalkbackSettings",
            "ChangeAnalyticsSettings",
            "ChangeDeviceSettings",
            "ChangeVideoSettings",
            "ChangeIspSettings",
            "UpdateUsernamePassword",
        }
    )
    throttle_secs: float = 0.0
    capture_enabled: bool = False
    capture_file: Optional[Path] = None
    capture_unique: bool = True
    capture_unique_limit: int = 1000
    snapshot_debug: bool = False
    snapshot_debug_dir: Path = Path(__file__).resolve().parents[1] / "debug_snaps"
    snapshot_debug_keep: int = 5

    @staticmethod
    def from_env() -> "WssConfig":
        return WssConfig(
            use_secure_transfer=True,
            log_only=set(),
            silence=set(),
            throttle_secs=0.0,
            capture_enabled=False,
            capture_file=None,
            capture_unique=True,
            capture_unique_limit=1000,
            snapshot_debug=True,
            snapshot_debug_dir=WssConfig.snapshot_debug_dir,
            snapshot_debug_keep=WssConfig.snapshot_debug_keep,
        )


# --------------------------------------------------------------------------- #
# 2. Direction & message types                                                #
# --------------------------------------------------------------------------- #


class Direction(Enum):
    RX = "<-"
    TX = "->"


@dataclass
class ControllerMessage:
    raw: str
    function_name: str
    message_id: int
    in_response_to: int
    response_expected: bool
    payload: Any

    @classmethod
    def from_json(cls, raw: str) -> "ControllerMessage":
        data = json.loads(raw)
        return cls(
            raw=raw,
            function_name=str(data.get("functionName") or ""),
            message_id=int(data.get("messageId") or 0),
            in_response_to=int(data.get("inResponseTo") or 0),
            response_expected=bool(data.get("responseExpected")),
            payload=data.get("payload"),
        )

    def expects_response(self) -> bool:
        return self.response_expected


def _envelope_timestamp() -> Any:
    """Envelope timeStamp. The Protect 7.x Device Server requires it ("missing field `timeStamp`");
    Protect parses it as a date (ISO text or milliseconds). WSS_TIMESTAMP_FORMAT: iso (default) | ms | none."""
    fmt = os.environ.get("WSS_TIMESTAMP_FORMAT", "iso").strip().lower()
    if fmt == "none":
        return None
    now = datetime.now(timezone.utc)
    if fmt == "ms":
        return int(now.timestamp() * 1000)
    return now.isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass
class CameraMessage:
    function_name: str
    message_id: int
    in_response_to: int
    payload: Dict[str, Any]
    status_code: Optional[int] = None
    status: Optional[str] = None
    # Required by the Protect 7.x Device Server's parser: without it DS logs
    # "Failed to parse camera message from JSON: missing field `responseExpected`" and drops the message.
    response_expected: bool = False

    def to_dict(self) -> Dict[str, Any]:
        out = {
            "from": "ubnt_avclient",
            "to": "UniFiVideo",
            "functionName": self.function_name,
            "messageId": self.message_id,
            "inResponseTo": self.in_response_to,
            "payload": self.payload,
            "responseExpected": self.response_expected,
        }
        ts = _envelope_timestamp()
        if ts is not None:
            out["timeStamp"] = ts
        if self.status_code is not None:
            out["statusCode"] = self.status_code
        if self.status is not None:
            out["status"] = self.status
        return out

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"))

    @classmethod
    def reply_to(cls, in_msg: ControllerMessage, message_id: int, payload: Dict[str, Any]) -> "CameraMessage":
        status_code = payload.get("statusCode")
        status = payload.get("status")
        return cls(
            function_name=in_msg.function_name,
            message_id=message_id,
            in_response_to=in_msg.message_id,
            payload=payload,
            status_code=status_code,
            status=status,
        )


# --------------------------------------------------------------------------- #
# 3. Schemas & validation                                                     #
# --------------------------------------------------------------------------- #


@dataclass
class MessageSchema:
    payload_required_keys: Iterable[str] = field(default_factory=list)
    payload_optional_keys: Iterable[str] = field(default_factory=list)
    volatile_payload_keys: Iterable[str] = field(default_factory=list)


SCHEMAS: Dict[str, MessageSchema] = {
    "ubnt_avclient_paramAgreement": MessageSchema(
        payload_optional_keys=["enableStatusCodes", "useHeartbeats", "heartbeatsTimeoutMs"],
    ),
    "EventPoorNetwork": MessageSchema(
        payload_optional_keys=["isPoor", "startOffsetMSec", "stopStreamLevel"],
    ),
    "GetSystemStats": MessageSchema(),
    "NetworkStatus": MessageSchema(),
    "ChangeVideoSettings": MessageSchema(
        payload_optional_keys=["video", "videoMode", "hdrMode", "downScaleMode"],
    ),
    "ChangeIspSettings": MessageSchema(),
    "ChangeAudioEventsSettings": MessageSchema(),
    "ChangeOsdSettings": MessageSchema(),
    "ChangeSoundLedSettings": MessageSchema(),
    "ChangeTalkbackSettings": MessageSchema(),
    "ChangeAnalyticsSettings": MessageSchema(),
    "ChangeDeviceSettings": MessageSchema(),
    "ChangeClarityZones": MessageSchema(
        payload_optional_keys=["autoMode", "zones"],
    ),
    "GetRequest": MessageSchema(
        payload_required_keys=["what", "uri"],
        payload_optional_keys=["timeoutMs", "quality", "filename"],
        volatile_payload_keys=["uri"],
    ),
    "UpdateFaceDBRequest": MessageSchema(
        payload_required_keys=["uri"],
        volatile_payload_keys=["uri"],
    ),
    "UpdateFirmwareRequest": MessageSchema(
        payload_required_keys=["uri", "timeoutMs", "md5"],
        payload_optional_keys=["fwPath"],
        volatile_payload_keys=["uri", "fwPath"],
    ),
}

DEFAULT_CHANGE_ISP_PAYLOAD: Dict[str, Any] = {
    "aeMode": "auto",
    "aeTargetPercent": 50,
    "afExtendRange": 0,
    "aggressiveAntiFlicker": 0,
    "autoFlipMirror": 1,
    "autoFreq": 60,
    "awbAlgoMethod": "advanced",
    "brightness": 50,
    "contrast": 50,
    "criticalTmpOfProtect": 40,
    "dZoomCenterX": 50,
    "dZoomCenterY": 50,
    "dZoomScale": 0,
    "dZoomStreamId": 4,
    "darkAreaCompensateLevel": 0,
    "denoise": 50,
    "enable3dnr": 1,
    "enableExternalIr": 0,
    "enableMicroTmpProtect": 1,
    "enablePauseMotion": 0,
    "flip": 0,
    "focusMode": "ztrig",
    "focusPosition": 0,
    "forceFilterIrSwitchEvents": 0,
    "hdrMode": "normal",
    "hue": 50,
    "icrCustomValue": 2,
    "icrLightSensorNightThd": 0,
    "icrSensitivity": 0,
    "icrSwitchMode": "lux",
    "irLedLevel": 0,
    "irLedMode": "manual",
    "irOnStsBrightness": 0,
    "irOnStsContrast": 0,
    "irOnStsDenoise": 0,
    "irOnStsHue": 0,
    "irOnStsSaturation": 0,
    "irOnStsSharpness": 0,
    "irOnStsWdr": 0,
    "irOnValBrightness": 50,
    "irOnValContrast": 50,
    "irOnValDenoise": 50,
    "irOnValHue": 50,
    "irOnValSaturation": 50,
    "irOnValSharpness": 50,
    "irOnValWdr": 1,
    "isDayMode": 1,
    "lensDistortionCorrection": 1,
    "masks": {"0": None},
    "mirror": 0,
    "queryIrLedStatus": 0,
    "saturation": 50,
    "sceneMode": "auto",
    "sharpness": 50,
    "touchFocusX": 671,
    "touchFocusY": 116,
    "wdr": 1,
    "zonesAutoFlipMirror": 0,
    "zoomPosition": 0,
}


def validate_message_schema(msg: ControllerMessage, logger: logging.Logger) -> None:
    schema = SCHEMAS.get(msg.function_name)
    if not schema:
        return
    payload = msg.payload
    if not isinstance(payload, dict):
        logger.warning("Schema: %s expected dict payload, got %r", msg.function_name, type(payload).__name__)
        return
    missing = [k for k in schema.payload_required_keys if k not in payload]
    if missing:
        logger.debug("Schema: %s missing required payload keys: %s", msg.function_name, missing)


# --------------------------------------------------------------------------- #
# 4. Logging, normalization & capture                                         #
# --------------------------------------------------------------------------- #


class LogFilter:
    def __init__(self, config: WssConfig):
        self._only = config.log_only
        self._silence = config.silence
        self._default_noisy = config.default_noisy
        self._throttle_secs = config.throttle_secs
        self._last_log_ts: Dict[str, float] = {}

    def should_log(self, fn: str) -> bool:
        if not fn:
            return True
        if self._only:
            return fn in self._only
        if fn in self._silence or fn in self._default_noisy:
            return False
        return True

    def throttle_ok(self, fn: str) -> bool:
        if self._throttle_secs <= 0 or fn not in {"NetworkStatus", "GetSystemStats"}:
            return True
        now = time.monotonic()
        last = self._last_log_ts.get(fn, 0.0)
        if now - last >= self._throttle_secs:
            self._last_log_ts[fn] = now
            return True
        return False

    def log(self, logger: logging.Logger, direction: Direction, fn: str, raw: str) -> None:
        if self.should_log(fn) and self.throttle_ok(fn):
            logger.debug("WSS %s %s: %s", direction.value, fn or "?", raw)


class MessageCapture:
    VOLATILE_TOP_LEVEL = {"messageId", "inResponseTo", "timeStamp"}

    def __init__(self, config: WssConfig, logger: logging.Logger):
        self.enabled = config.capture_enabled
        self.unique = config.capture_unique
        self.file = config.capture_file
        self.unique_limit = config.capture_unique_limit
        self.logger = logger
        self._seen_hashes: set[str] = set()
        self._seen_order: deque[str] = deque()

    def _canonical_json(self, obj: Dict[str, Any]) -> str:
        return json.dumps(obj, sort_keys=True, separators=(",", ":"))

    def _hash_obj(self, obj: Dict[str, Any]) -> str:
        s = self._canonical_json(obj)
        return hashlib.sha1(s.encode("utf-8")).hexdigest()

    def _normalize_for_hash(self, msg: ControllerMessage) -> Optional[Dict[str, Any]]:
        base: Dict[str, Any] = {
            "functionName": msg.function_name,
            "responseExpected": msg.response_expected,
        }
        payload = msg.payload if isinstance(msg.payload, dict) else None
        if payload is not None:
            schema = SCHEMAS.get(msg.function_name)
            vol_payload = set(schema.volatile_payload_keys) if schema else set()
            normalized_payload = {}
            for k, v in payload.items():
                if k in vol_payload:
                    continue
                normalized_payload[k] = v
            base["payload"] = normalized_payload
        return base

    def maybe_record(self, msg: ControllerMessage) -> None:
        if not self.enabled or not self.file:
            return
        normalized = self._normalize_for_hash(msg)
        if normalized is None:
            return
        if self.unique:
            h = self._hash_obj(normalized)
            if h in self._seen_hashes:
                return
            self._seen_hashes.add(h)
            self._seen_order.append(h)
            while len(self._seen_order) > self.unique_limit:
                old = self._seen_order.popleft()
                self._seen_hashes.discard(old)
        record = {
            "ts": _now_iso(),
            "functionName": msg.function_name,
            "messageId": msg.message_id,
            "responseExpected": msg.response_expected,
            "payload": msg.payload,
            "raw": msg.raw,
        }
        line = json.dumps(record, default=str)
        try:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            with self.file.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception as exc:
            self.logger.error("MessageCapture write failed: %s", exc)


# --------------------------------------------------------------------------- #
# 5. Handler registry & handler groups                                        #
# --------------------------------------------------------------------------- #


HandlerFn = Callable[[WebSocketClientProtocol, ControllerMessage], Awaitable[None]]


@dataclass
class HandlerRegistry:
    _handlers: Dict[str, HandlerFn] = field(default_factory=dict)
    # Handler objects with per-connection background work (stop_background at disconnect).
    background: list = field(default_factory=list)

    def register(self, name: str, fn: HandlerFn) -> None:
        self._handlers[name] = fn

    def get(self, name: str) -> Optional[HandlerFn]:
        return self._handlers.get(name)


class BaseHandlers:
    def __init__(self, settings, driver, logger: logging.Logger, protocol: "WssProtocol"):
        self.settings = settings
        self.driver = driver
        self.log = logger
        self.protocol = protocol

    def _device_id(self) -> str:
        mac = _require_setting(self.settings, ["device.mac", "mac"], "device.mac")
        return str(mac).upper()

    async def _reply_ok(self, ws: WebSocketClientProtocol, msg: ControllerMessage, extra: Optional[Dict[str, Any]] = None):
        payload: Dict[str, Any] = {"statusCode": 0, "status": "ok", "deviceID": self._device_id()}
        if extra:
            payload.update(extra)
        out = self.protocol.build_reply(msg, payload)
        await self.protocol.send(ws, out)

    def _persist_incoming_payload(self, fn: str, payload: Any) -> None:
        if not isinstance(payload, dict) or not payload:
            return
        try:
            self.settings.update(payload)
        except Exception:
            self.log.exception("Failed to apply payload for %s", fn)
        try:
            self.settings.update({f"lastReceived.{fn}": payload})
        except Exception:
            self.log.exception("Failed to persist payload snapshot for %s", fn)


class MaintenanceHandlers(BaseHandlers):
    async def on_param_agreement(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        if not msg.expects_response():
            return
        token = _get_setting(
            self.settings,
            ["management.token", "mgmt.token", "wss.authToken", "authToken"],
            allow_empty=True,
        ) or ""
        payload = {"authToken": token}
        out = self.protocol.build_reply(msg, payload)
        await self.protocol.send(ws, out)

    async def on_time_sync(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        payload = {"timeDelta": 0}
        out = self.protocol.build_reply(msg, payload)
        await self.protocol.send(ws, out)

    async def on_event_poor_network(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        incoming = msg.payload if isinstance(msg.payload, dict) else {}
        self._persist_incoming_payload(msg.function_name, incoming)
        if msg.expects_response():
            await self._reply_ok(ws, msg, incoming)

    async def on_get_system_stats(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        if not msg.expects_response():
            return
        payload = {
            "cpu": 5,
            "memory": 20,
            "temperature": 45,
            "uptime": int(_require_setting(self.settings, ["runtime.uptime", "uptime"], "runtime.uptime") or 0),
            "statusCode": 0,
            "status": "ok",
            "deviceID": self._device_id(),
        }
        out = self.protocol.build_reply(msg, payload)
        await self.protocol.send(ws, out)

    async def on_network_status(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        if not msg.expects_response():
            return
        ip = _require_setting(self.settings, ["device.host", "host"], "device.host")
        mac = _require_setting(self.settings, ["device.mac", "mac"], "device.mac")
        payload = {
            "status": "connected",
            "ip": ip,
            "mac": str(mac).lower(),
            "statusCode": 0,
            "deviceID": self._device_id(),
        }
        out = self.protocol.build_reply(msg, payload)
        await self.protocol.send(ws, out)

    async def on_stop_service(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        incoming = msg.payload if isinstance(msg.payload, dict) else {}
        self._persist_incoming_payload(msg.function_name, incoming)
        if msg.expects_response():
            await self._reply_ok(ws, msg, incoming)

    async def on_enable_logging(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        incoming = msg.payload if isinstance(msg.payload, dict) else {}
        self._persist_incoming_payload(msg.function_name, incoming)
        if msg.expects_response():
            await self._reply_ok(ws, msg, incoming)


class SettingsHandlers(BaseHandlers):
    async def _send_firmware_status(self, ws: WebSocketClientProtocol, status: str) -> None:
        payload = {"status": status}
        msg = CameraMessage(
            function_name="EventUpdateFirmwareStatus",
            message_id=self.protocol._next_msg_id(),
            in_response_to=0,
            payload=payload,
        )
        await self.protocol.send(ws, msg)

    async def on_change_audio_events_settings(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        if msg.expects_response():
            incoming = msg.payload if isinstance(msg.payload, dict) else {}
            self._persist_incoming_payload(msg.function_name, incoming)
            await self._reply_ok(ws, msg, incoming)

    async def on_change_osd_settings(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        if msg.expects_response():
            incoming = msg.payload if isinstance(msg.payload, dict) else {}
            self._persist_incoming_payload(msg.function_name, incoming)
            await self._reply_ok(ws, msg, incoming)

    async def on_change_sound_led_settings(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        if msg.expects_response():
            incoming = msg.payload if isinstance(msg.payload, dict) else {}
            self._persist_incoming_payload(msg.function_name, incoming)
            await self._reply_ok(ws, msg, incoming)

    async def on_change_talkback_settings(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        incoming = msg.payload if isinstance(msg.payload, dict) else {}
        # Protect stores the reply as the camera's talkbackSettings and sends the talk-back audio
        # to its bindPort: answer with the port this camera listens on (docs/talkback.md).
        talkback = getattr(self.protocol, "talkback", None)
        reply = talkback.configure(incoming) if talkback is not None else incoming
        if msg.expects_response():
            self._persist_incoming_payload(msg.function_name, incoming)
            await self._reply_ok(ws, msg, reply)

    async def on_change_analytics_settings(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        if msg.expects_response():
            incoming = msg.payload if isinstance(msg.payload, dict) else {}
            self._persist_incoming_payload(msg.function_name, incoming)
            await self._reply_ok(ws, msg, incoming)

    async def on_change_device_settings(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        incoming = msg.payload if isinstance(msg.payload, dict) else {}
        self._persist_incoming_payload(msg.function_name, incoming)
        if msg.expects_response():
            await self._reply_ok(ws, msg, incoming)

    async def on_change_clarity_zones(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        if msg.expects_response():
            incoming = msg.payload if isinstance(msg.payload, dict) else {}
            self._persist_incoming_payload(msg.function_name, incoming)
            await self._reply_ok(ws, msg, incoming)

    async def on_update_username_password(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        if msg.expects_response():
            await self._reply_ok(ws, msg)

    async def on_audio_agent_change_tuning(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        incoming = msg.payload if isinstance(msg.payload, dict) else {}
        self._persist_incoming_payload(msg.function_name, incoming)
        if msg.expects_response():
            await self._reply_ok(ws, msg, incoming)

    async def on_change_video_settings(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        payload = self._coerce_payload_to_dict(msg.payload)
        # Channels Protect is asking about in this message; the merged stored settings
        # below are for the reply only, so other channels' forwarders keep running.
        incoming_video = payload.get("video") if isinstance(payload, dict) else None
        requested = set(incoming_video) if isinstance(incoming_video, dict) else set()
        # Microphone on/off or volume without channels: no stream is opened or closed for it.
        audio_only = "audio" in payload and "video" not in payload
        requested_modes = _requested_modes(payload)
        # Protect's previous channel values: what changed is applied to the camera over ONVIF.
        previous_video = copy.deepcopy(_get_setting(self.settings, ["lastReceived.ChangeVideoSettings.video"], allow_empty=True))
        payload = self._merge_change_video_payload(payload)
        if isinstance(payload, dict) and isinstance(payload.get("video"), dict):
            _normalize_video_mode_keys(payload["video"])
        self._persist_incoming_payload(msg.function_name, payload)
        if isinstance(incoming_video, dict) and hasattr(self.driver, "apply_encoder_settings"):
            # Background only (onvif_settings.py): the reply below never waits on the camera.
            self.driver.apply_encoder_settings(incoming_video, previous_video)
        incoming_mode = (payload.get("video") or {}).get("videoMode") if isinstance(payload.get("video"), dict) else None
        # What Protect asks for in THIS message wins over stored values. Protect re-sends
        # ChangeVideoSettings until reply.video.videoMode equals the mode it wants; a stale stored
        # top-level mode in the reply made it re-send ~25 times a second (2026-11-28, Driveway).
        # Protect also sends an empty ChangeVideoSettings as a query; that reply must report the
        # mode last applied: the modes of our previous reply (videoSettings.*, written by
        # _persist_video_settings), not an older value inside lastReceived.
        stored_vs = _get_setting(self.settings, ["videoSettings"], allow_empty=True)
        current = {k: stored_vs.get(k) for k in _VIDEO_MODE_KEYS
                   if isinstance(stored_vs, dict) and isinstance(stored_vs.get(k), str)}
        mode_defaults = {
            "videoMode": requested_modes.get("videoMode") or current.get("videoMode") or payload.get("videoMode")
            or (incoming_mode if isinstance(incoming_mode, str) else None) or "default",
            "hdrMode": requested_modes.get("hdrMode") or current.get("hdrMode") or payload.get("hdrMode") or "off",
            "downScaleMode": requested_modes.get("downScaleMode") or current.get("downScaleMode")
            or payload.get("downScaleMode") or "original",
        }
        if requested_modes and isinstance(payload, dict):
            payload.update({k: v for k, v in mode_defaults.items() if k in requested_modes})

        video = payload.get("video")
        if not isinstance(video, dict):
            video = _get_setting(
                self.settings,
                [
                    "videoSettings.video",
                    "video",
                    "lastReceived.ChangeVideoSettings.video",
                ],
                allow_empty=True,
            )
        defaults: Optional[Dict[str, Any]] = None
        if not isinstance(video, dict):
            video = {}
        defaults = self._default_video_reply(mode_defaults)
        base_video = defaults["video"]
        for key, value in video.items():
            # Merge per channel: the stored/incoming entry (avSerializer etc.) over the defaults,
            # so width/height/fps/streamId are always reported. Replacing the entry wholesale
            # dropped them and Protect recorded the channel as width=1080, height=None, after
            # which its live view for the camera never started.
            if isinstance(value, dict) and isinstance(base_video.get(key), dict):
                # Protect's own entries carry nulls (e.g. "fps": null); they must not erase ours.
                base_video[key] = {**base_video[key], **{k: v for k, v in value.items() if v is not None}}
            else:
                base_video[key] = value
        video = base_video
        try:
            from Unifi.drivers.onvif_settings import overlay_video_reply

            overlay_video_reply(self.settings, video)  # the camera's real bitrate/fps, once applied
        except Exception as exc:
            self.log.warning("ONVIF applied values not added to the reply: %s", exc)
        try:
            from Unifi.drivers.channel_caps import report_channel_caps

            # Protect takes fpsValues/minBitrate/maxBitrate/fps from this reply: the camera's real ones.
            report_channel_caps(self.settings, video, incoming_video)
        except Exception as exc:
            self.log.warning("Channel ranges not added to the reply: %s", exc)
        has_pushable = False
        if isinstance(video, dict):
            for vcfg in video.values():
                if isinstance(vcfg, dict):
                    ser = (vcfg.get("avSerializer") or {})
                    if ser.get("type") == "extendedFlv" and (ser.get("destinations") or []):
                        has_pushable = True
                        break

        reply_payload: Dict[str, Any] = {
            "statusCode": 0,
            "status": "ok",
            "deviceID": self._device_id(),
            **mode_defaults,
        }

        mirrored: Dict[str, Any] = {}
        for vid, vcfg in video.items():
            if not _VIDEO_CHANNEL_RE.match(vid):
                # Device-level keys (videoMode, downScaleMode, mjpg, ...) are not channels.
                mirrored[vid] = vcfg
                continue
            vcfg = vcfg if isinstance(vcfg, dict) else {}
            with_defaults = {**vcfg, **mode_defaults}
            if "type" not in with_defaults:
                with_defaults["type"] = "h264"
            if not with_defaults.get("enabled"):
                try:
                    stream_url = self.driver.get_stream_url(vid)
                except Exception:
                    stream_url = None
                if stream_url:
                    with_defaults["enabled"] = True
            mirrored[vid] = with_defaults
        _normalize_video_mode_keys(mirrored)
        # Protect reads reply.video.videoMode and re-sends ChangeVideoSettings
        # until it equals the mode it wants, so it must always be the plain mode string.
        mirrored["videoMode"] = mode_defaults["videoMode"]
        reply_payload["video"] = mirrored
        if defaults and "chip" in defaults:
            reply_payload["chip"] = defaults["chip"]

        if audio_only:
            self._keep_push_state(reply_payload["video"], stored_vs)
        elif has_pushable:
            self._mark_pushes_queued(reply_payload["video"], requested)
        self._persist_video_settings(payload, reply_payload)

        # Reply first, stream work after (2026-11-29 08:22 reconnect): Protect gives each request
        # 5 s, sends several ChangeVideoSettings back to back, and this connection handles one
        # message at a time. Awaiting ensure_ingest and the forwarder (re)start here (the apply
        # lock is held while the connect-time apply opens a slow camera's streams) took 4-14 s:
        # Protect rejected the replies ("Request timed out") and never stored the channel ranges.
        # Everything Protect reads from this reply (modes, width/height, fps, validFpsValues,
        # bitrates and ranges, avSerializer) comes from the request and the stored/learned values
        # above, never from the stream start. The per-channel status/destination/pushMode only the
        # Bridge writes (Protect does not read them): "queued"
        # here, the outcome ("started"/"stopped" + reason) goes into videoSettings afterwards.
        # A forwarder that fails is logged; Protect sees no push and re-sends the request.
        out = self.protocol.build_reply(msg, reply_payload)
        await self.protocol.send(ws, out)
        job_payload, job_requested = copy.deepcopy(payload), set(requested)
        start_channels = has_pushable and not audio_only
        self._queue_video_work(lambda: self._video_work(job_payload, job_requested, start_channels))

    # Background stream work of ChangeVideoSettings: one worker per connection runs the jobs in
    # the order the requests came; stop_background() (end of the connection, before the driver
    # shutdown) cancels it, like the connect-time apply in WssManager._serve_loop.
    _video_queue: Optional["asyncio.Queue"] = None
    _video_worker: Optional["asyncio.Task"] = None

    def _queue_video_work(self, job: Callable[[], Awaitable[None]]) -> None:
        loop = asyncio.get_running_loop()
        worker = self._video_worker
        if worker is None or worker.done() or worker.get_loop() is not loop:
            self._video_queue = asyncio.Queue()
            self._video_worker = loop.create_task(self._run_video_work(self._video_queue))
        self._video_queue.put_nowait(job)

    async def _run_video_work(self, queue: "asyncio.Queue") -> None:
        while True:
            job = await queue.get()
            try:
                await job()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.log.exception("ChangeVideoSettings background stream work failed")
            finally:
                queue.task_done()

    async def wait_video_work(self) -> None:
        """Until the queued stream work is done (tests, diagnostics)."""
        queue, worker = self._video_queue, self._video_worker
        if queue is not None and worker is not None and not worker.done():
            await queue.join()

    async def stop_background(self) -> None:
        worker = self._video_worker
        self._video_worker = self._video_queue = None  # jobs not started yet are dropped
        if worker is None or worker.done():
            return
        worker.cancel()
        await asyncio.wait({worker}, timeout=5)

    async def _video_work(self, payload: Dict[str, Any], requested: set, start_channels: bool) -> None:
        try:
            await self.driver.ensure_ingest()
        except Exception as exc:
            self.log.error("ensure_ingest failed: %s", exc)
        if start_channels:
            await self._start_channels(payload, requested)
        # Last, so the channels just (re)opened already have the stored volume and stay as they are.
        apply_volume = getattr(self.driver, "apply_audio_volume", None)
        if apply_volume is not None:
            try:
                await apply_volume()
            except Exception as exc:
                self.log.error("apply_audio_volume failed: %s", exc)

    async def _start_channels(self, payload: Dict[str, Any], requested: set) -> None:
        try:
            if requested:
                # Protect asks for these channels: reconnect them fresh (see apply_video_settings).
                applied = await self.driver.apply_video_settings(payload, only=requested, restart=True)
            else:
                applied = await self.driver.apply_video_settings(payload)
        except Exception as exc:
            self.log.error("apply_video_settings failed: %s", exc)
            return
        self._record_push_outcome(applied)

    _PUSH_STATE_KEYS = ("status", "reason", "destination", "pushMode")

    def _mark_pushes_queued(self, video: Dict[str, Any], requested: set) -> None:
        """Reply/stored state of the channels whose forwarder the background work will handle."""
        mode_fn = getattr(self.driver, "_get_push_mode", None)
        push_mode = mode_fn() if callable(mode_fn) else None
        for vid, vcfg in video.items():
            if not _VIDEO_CHANNEL_RE.match(vid) or not isinstance(vcfg, dict):
                continue
            if requested and vid not in requested:
                continue
            ser = vcfg.get("avSerializer") or {}
            dests = ser.get("destinations") or []
            if ser.get("type") != "extendedFlv" or not dests:
                continue
            target = push_target(dests[0])
            vcfg["status"] = "queued"
            if target is not None:
                vcfg["destination"] = target[3]
            if push_mode:
                vcfg["pushMode"] = push_mode

    def _keep_push_state(self, video: Dict[str, Any], stored: Any) -> None:
        """Carry each channel's stored forwarder outcome over a message that starts no forwarder."""
        previous = stored.get("video") if isinstance(stored, dict) else None
        for vid, vcfg in video.items():
            old = previous.get(vid) if isinstance(previous, dict) else None
            if _VIDEO_CHANNEL_RE.match(vid) and isinstance(vcfg, dict) and isinstance(old, dict):
                vcfg.update({k: old[k] for k in self._PUSH_STATE_KEYS if k in old})

    def _record_push_outcome(self, applied: Any) -> None:
        """Write each channel's forwarder outcome into the stored videoSettings (the reply is gone)."""
        applied_video = applied.get("video") if isinstance(applied, dict) else None
        stored = _get_setting(self.settings, ["videoSettings"], allow_empty=True)
        if not isinstance(applied_video, dict) or not applied_video or not isinstance(stored, dict):
            return
        stored = copy.deepcopy(stored)
        video = stored.get("video") if isinstance(stored.get("video"), dict) else {}
        for vid, result in applied_video.items():
            if not isinstance(result, dict) or not isinstance(video.get(vid), dict):
                continue
            entry = video[vid]
            for key in self._PUSH_STATE_KEYS:
                entry.pop(key, None)
            entry.update({k: result[k] for k in self._PUSH_STATE_KEYS if k in result})
        stored["video"] = video
        try:
            self.settings["videoSettings"] = stored
        except Exception:
            self.log.exception("Failed to store the forwarder outcome")

    def _merge_change_video_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict) or not payload:
            return payload
        existing = _get_setting(self.settings, ["lastReceived.ChangeVideoSettings"], allow_empty=True)
        if not isinstance(existing, dict) or not existing:
            return payload

        def _deep_merge(base: Dict[str, Any], incoming: Dict[str, Any]) -> Dict[str, Any]:
            merged = dict(base)
            for key, value in incoming.items():
                if isinstance(value, dict) and isinstance(merged.get(key), dict):
                    merged[key] = _deep_merge(merged[key], value)
                else:
                    merged[key] = value
            return merged

        return _deep_merge(existing, payload)

    async def on_change_isp_settings(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        payload = msg.payload if isinstance(msg.payload, dict) else {}
        if not payload:
            cached = _get_setting(
                self.settings,
                ["lastReceived.ChangeIspSettings", "ispSettings", "device.ispSettings"],
                allow_empty=True,
            )
            if not isinstance(cached, dict) or not cached:
                cached = copy.deepcopy(DEFAULT_CHANGE_ISP_PAYLOAD)
            self._persist_incoming_payload(msg.function_name, cached)
            if msg.expects_response():
                out_payload: Dict[str, Any] = {
                    "statusCode": 0,
                    "status": "ok",
                    "deviceID": self._device_id(),
                }
                out_payload.update(cached)
                out = self.protocol.build_reply(msg, out_payload)
                await self.protocol.send(ws, out)
            return
        # Like a real camera: apply the change on top of the current settings and echo them all back.
        current = _get_setting(
            self.settings,
            ["lastReceived.ChangeIspSettings", "ispSettings", "device.ispSettings"],
            allow_empty=True,
        )
        merged = copy.deepcopy(current) if isinstance(current, dict) and current else copy.deepcopy(DEFAULT_CHANGE_ISP_PAYLOAD)
        merged.update(payload)
        self._persist_incoming_payload(msg.function_name, merged)
        try:
            applied = await self.driver.apply_isp_settings(payload, previous=current)
            applied = {**merged, **(applied or {})}
        except Exception as exc:
            self.log.error("apply_isp_settings failed: %s", exc)
            if msg.expects_response():
                error_payload = {
                    "statusCode": 1,
                    "status": "error",
                    "deviceID": self._device_id(),
                }
                out = self.protocol.build_reply(msg, error_payload)
                await self.protocol.send(ws, out)
            return

        if msg.expects_response():
            out_payload: Dict[str, Any] = {
                "statusCode": 0,
                "status": "ok",
                "deviceID": self._device_id(),
            }
            if applied:
                out_payload.update(applied)
            out = self.protocol.build_reply(msg, out_payload)
            await self.protocol.send(ws, out)

    async def on_update_firmware_request(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        incoming = msg.payload if isinstance(msg.payload, dict) else {}
        self._persist_incoming_payload(msg.function_name, incoming)
        self._persist_firmware_version(incoming)
        if msg.expects_response():
            await self._reply_ok(ws, msg, incoming)

        await self._send_firmware_status(ws, "FW_DOWNLOADING")
        await asyncio.sleep(5)
        await self._send_firmware_status(ws, "FW_UPDATING")
        await asyncio.sleep(5)
        try:
            await ws.close(code=1012, reason="rebooting")
        except Exception as exc:
            self.log.debug("Firmware reboot close failed: %s", exc)

    def _persist_firmware_version(self, payload: Dict[str, Any]) -> None:
        version = ""
        if isinstance(payload.get("version"), str) and payload["version"].strip():
            version = payload["version"].strip()
        if not version:
            uri = payload.get("uri")
            if isinstance(uri, str) and uri.strip():
                try:
                    qs = parse_qs(urlparse(uri).query)
                    if qs.get("version"):
                        version = str(qs["version"][0]).strip()
                except Exception:
                    self.log.debug("UpdateFirmwareRequest uri parse failed")
        if not version:
            fw_path = payload.get("fwPath")
            if isinstance(fw_path, str) and fw_path.strip():
                version = _extract_semver(fw_path) or ""
        if not version:
            self.log.warning("UpdateFirmwareRequest missing version; skipping settings update")
            return

        existing = _get_setting(self.settings, ["device.firmwareVersion", "firmwareVersion"], allow_empty=True) or ""
        if existing:
            updated = re.sub(r"\d+\.\d+\.\d+", version, existing, count=1)
            fw_version = updated if updated != existing else version
        else:
            fw_version = version

        semver = _extract_semver(version) or version
        self.settings.update(
            {
                "device.firmwareVersion": fw_version,
                "device.semver": semver,
                "semver": semver,
            }
        )
        self.log.info("Firmware update requested: fwVersion=%s semver=%s", fw_version, semver)

    def _persist_video_settings(self, payload: Dict[str, Any], reply_payload: Dict[str, Any]) -> None:
        stored: Dict[str, Any] = {
            "videoMode": reply_payload.get("videoMode"),
            "hdrMode": reply_payload.get("hdrMode"),
            "downScaleMode": reply_payload.get("downScaleMode"),
        }
        if "video" in reply_payload:
            stored["video"] = reply_payload["video"]
        stored["raw"] = payload
        try:
            self.settings["videoSettings"] = stored
        except Exception:
            self.log.exception("Failed to persist ChangeVideoSettings payload")

    def _coerce_payload_to_dict(self, payload: Any) -> Dict[str, Any]:
        if isinstance(payload, (bytes, bytearray)):
            try:
                payload = payload.decode("utf-8", "ignore")
            except Exception:
                payload = "{}"
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                self.log.warning("ChangeVideoSettings payload non-JSON string (len=%s)", len(payload))
                payload = {}
        if not isinstance(payload, dict):
            self.log.warning("ChangeVideoSettings payload type=%s; using {}", type(payload).__name__)
            payload = {}
        return payload

    def _default_video_reply(self, mode_defaults: Dict[str, Any]) -> Dict[str, Any]:
        hi, mid, lo = self._default_video_dims()
        streams = _get_setting(self.settings, ["streams"], allow_empty=True)
        streams = streams if isinstance(streams, dict) else {}

        def _entry(width: int, height: int, stream_id: int) -> Dict[str, Any]:
            stream = streams.get(f"stream{stream_id}") or {}
            return {
                "type": "h264",
                "width": width,
                "height": height,
                **_channel_rate_fields(width, height, stream),
                "streamId": stream_id,
                "streamOrdinal": stream_id,
                **mode_defaults,
            }
        # Protect names channels at adoption by sorting video1..3 by width (High, Medium, Low).
        # The forwarder sends settings stream1 (Medium) on video2 and stream2 (Low) on video3, so
        # video2 must report the middle size and video3 the smallest. (A real G4 uses the
        # opposite numbering, video3 = Medium; Protect only cares about the sizes.) Reporting
        # video2 as the smallest made Protect list Test Camera Medium as 640x360 while 720p arrived.
        video = {
            "video1": _entry(hi[0], hi[1], 0),
            "video2": _entry(mid[0], mid[1], 1),
            "video3": _entry(lo[0], lo[1], 2),
        }
        return {"video": video, "chip": self._default_chip(mode_defaults)}

    def _default_video_dims(self) -> Tuple[Tuple[int, int], Tuple[int, int], Tuple[int, int]]:
        dims = []
        streams = _get_setting(self.settings, ["streams"], allow_empty=True)
        if isinstance(streams, dict):
            for stream in streams.values():
                if not isinstance(stream, dict):
                    continue
                width = stream.get("width")
                height = stream.get("height")
                if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
                    dims.append((width, height))
        if dims:
            dims = sorted(dims, key=lambda wh: wh[0] * wh[1])
            lo = dims[0]
            hi = dims[-1]
            mid = dims[len(dims) // 2]
            return hi, mid, lo
        return (1920, 1080), (1280, 720), (640, 360)

    def _default_chip(self, mode_defaults: Dict[str, Any]) -> Dict[str, Any]:
        hi, _, _ = self._default_video_dims()
        return {
            "common": {"vsync_detection_disable": 0},
            "debug": {"check_disable": 0},
            "vin0": {
                "description": "Input src 0",
                "enabled": True,
                "hdrMode": 1,
                "height": hi[1],
                "width": hi[0],
                "videoMode": mode_defaults.get("videoMode", "default"),
                "vinFps": 24,
                "vsrcCtxSwitch": 0,
                "vsrcId": 0,
            },
        }


class SnapshotHandlers(BaseHandlers):
    SNAPSHOT_TARGETS = {
        "low": (480, 270),
        "medium": (640, 360),
        "high": (1280, 720),
    }
    # GetRequest "what" values answered with a JPEG upload to payload["uri"]. The motion ones come
    # from the Protect 7.x Device Server after a motion event (upload to :6666); sizes are what real
    # G4 Domes report in EventSmartMotion (motionSnapshot 360x360, motionSnapshotFullFoV 640x360).
    IMAGE_REQUEST_DIMS: Dict[str, Optional[Tuple[int, int]]] = {
        "snapshot": None,  # size from "quality"
        "motionSnapshotFullFoV": (640, 360),
        "motionSnapshot": (360, 360),
        # After EventSmartDetect "leave" (zone detections; line/loiter/tamper use the same
        # name pattern). For Frigate detections the file Protect names is cut around the
        # object from the frame of its best moment (Unifi/snapshot_crops.py); otherwise (simulated
        # events, nothing filed) a centre crop of the current frame.
        "smartDetectZoneSnapshot": (360, 360),
        "smartDetectZoneSnapshotFullFoV": (640, 360),
        "smartDetectLineSnapshot": (360, 360),
        "smartDetectLineSnapshotFullFoV": (640, 360),
        "smartDetectLoiterSnapshot": (360, 360),
        "smartDetectLoiterSnapshotFullFoV": (640, 360),
        "smartDetectTamperSnapshot": (360, 360),
        "smartDetectTamperSnapshotFullFoV": (640, 360),
        # Package snapshot names in the 7.x Device Server binary (after "packageDetected",
        # Unifi/package_detect.py); which ones it asks a main-lens camera for is checked live.
        "motionSnapshotPackage": (360, 360),
        "motionSnapshotPackageFullFoV": (640, 360),
    }

    @staticmethod
    def _jpeg_dimensions(data: bytes) -> Tuple[Optional[int], Optional[int]]:
        if len(data) < 4 or data[0] != 0xFF or data[1] != 0xD8:
            return (None, None)
        i = 2
        while i + 3 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            i += 2
            if marker in (0xD8, 0xD9):
                continue
            if i + 1 >= len(data):
                break
            seglen = (data[i] << 8) | data[i + 1]
            if seglen < 2 or i + seglen > len(data):
                break
            if 0xC0 <= marker <= 0xC3 and seglen >= 7:
                height = (data[i + 3] << 8) | data[i + 4]
                width = (data[i + 5] << 8) | data[i + 6]
                return (width, height)
            i += seglen
        return (None, None)

    def _log_after_ring(self, what: Any, payload: Any) -> None:
        """The live check of the ring needs every picture Protect asks for right after it."""
        rang_at = getattr(self.protocol, "rang_at", None)
        if rang_at is None:
            return
        since = time.monotonic() - rang_at
        if since > RING_SNAPSHOT_LOG_S:
            return
        request = payload if isinstance(payload, dict) else {}
        self.log.info("RING: %.1f s after the ring Protect asked for snapshot what=%r filename=%r quality=%r",
                      since, what, request.get("filename"), request.get("quality"))

    def _snapshot_target_dimensions(self, quality: Optional[str]) -> Optional[Tuple[int, int]]:
        if not quality:
            return None
        target = self.SNAPSHOT_TARGETS.get(str(quality).lower())
        if not target:
            return None
        return target

    def _resize_snapshot(self, jpeg: bytes, target: Tuple[int, int]) -> bytes:
        """Center-crop to the target aspect ratio, then resize (no stretching)."""
        width, height = target
        buf = io.BytesIO(jpeg)
        with Image.open(buf) as img:
            img = img.convert("RGB")
            src_w, src_h = img.size
            if src_w and src_h and abs(src_w / src_h - width / height) > 0.01:
                if src_w / src_h > width / height:
                    crop_w = int(src_h * width / height)
                    left = (src_w - crop_w) // 2
                    img = img.crop((left, 0, left + crop_w, src_h))
                else:
                    crop_h = int(src_w * height / width)
                    top = (src_h - crop_h) // 2
                    img = img.crop((0, top, src_w, top + crop_h))
            resized = img.resize((width, height), Image.LANCZOS)
            out = io.BytesIO()
            resized.save(out, format="JPEG", quality=90)
            return out.getvalue()

    async def on_get_request(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        payload = msg.payload or {}
        what = payload.get("what") if isinstance(payload, dict) else None
        self._log_after_ring(what, payload)
        if what not in self.IMAGE_REQUEST_DIMS:
            # Log what Protect asked for, so new snapshot names (e.g. after "packageDetected") show up.
            self.log.info("GetRequest what=%r not answered with an image", what)
            if msg.expects_response():
                await self._reply_ok(ws, msg)
            return

        uri = payload.get("uri")
        timeout_ms = int(payload.get("timeoutMs", 60000))
        timeout_s = max(1, timeout_ms // 1000)

        try:
            jpeg = None
            filed_dims = self.IMAGE_REQUEST_DIMS.get(what)
            filename = payload.get("filename")
            if filed_dims and filename:
                jpeg = await self._filed_crop(str(filename), filed_dims)
            if jpeg is not None:
                self.log.info("Snapshot %s %s: crop around the object (Frigate best frame)", what, filename)
                if self.protocol.config.snapshot_debug:
                    self._snapshot_debug_write(jpeg)
                if not uri:
                    raise ValueError("snapshot URI missing")
                await self._upload_snapshot_and_ack(ws, msg, jpeg, uri, timeout_s, quality=payload.get("quality"),
                                                    dims=filed_dims)
                return
            driver_timeout = max(1, timeout_s // 2)
            jpeg = await self.driver.get_snapshot_jpeg(timeout_s=driver_timeout)
            width = height = None
            try:
                width, height = self._jpeg_dimensions(jpeg)
            except Exception:
                pass
            quality = payload.get("quality")
            target_dims = self.IMAGE_REQUEST_DIMS.get(what) or self._snapshot_target_dimensions(quality)
            if target_dims and (width, height) != target_dims:
                try:
                    jpeg = self._resize_snapshot(jpeg, target_dims)
                    width, height = target_dims
                except Exception as exc:
                    self.log.warning("Snapshot resize to %sx%s failed: %s", target_dims[0], target_dims[1], exc)
                    try:
                        width, height = self._jpeg_dimensions(jpeg)
                    except Exception:
                        pass
            if self.protocol.config.snapshot_debug:
                self._snapshot_debug_write(jpeg)
            if not uri:
                raise ValueError("snapshot URI missing")
            self.log.debug(
                "Snapshot preparing upload: what=%s uri=%s quality=%s bytes=%d dims=%sx%s",
                what,
                uri,
                quality,
                len(jpeg),
                width or "?",
                height or "?",
            )
            await self._upload_snapshot_and_ack(ws, msg, jpeg, uri, timeout_s, quality=quality, dims=(width, height))
        except Exception as exc:
            self.log.error("get_snapshot_jpeg failed: %s", exc)
            if msg.expects_response():
                error_payload = {"statusCode": 1, "status": "error", "deviceID": self._device_id()}
                out = self.protocol.build_reply(msg, error_payload)
                await self.protocol.send(ws, out)

    async def _filed_crop(self, filename: str, dims: Tuple[int, int]) -> Optional[bytes]:
        """The thumbnail filed under this name for a Frigate detection, cut in a worker thread
        (never on this event loop). None when nothing is filed (caller falls back)."""
        try:
            store = snapshot_crops.find(self._device_id())
            if store is None or store.lookup(filename) is None:
                return None
            return await asyncio.to_thread(store.render, filename, dims[0], dims[1])
        except Exception as exc:
            self.log.warning("Snapshot crop for %s failed (centre crop instead): %s", filename, exc)
            return None

    async def _upload_snapshot_and_ack(
        self,
        ws: WebSocketClientProtocol,
        in_msg: ControllerMessage,
        jpeg: bytes,
        uri: str,
        timeout_s: int,
        quality: Optional[str] = None,
        dims: Tuple[Optional[int], Optional[int]] = (None, None),
    ):
        start = time.monotonic()
        cert_name, key_name = client_cert_paths(self.settings)
        cert_path = Path(cert_name)
        key_path = Path(key_name)
        has_cert = cert_path.exists() and key_path.exists()
        if has_cert:
            self.log.debug("Snapshot upload using client cert=%s key=%s", cert_path, key_path)
        else:
            self.log.warning("Snapshot upload missing client cert/key (cert=%s key=%s)", cert_path, key_path)
        snapshot_dir = self.protocol.config.snapshot_debug_dir
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        snapshot_path = snapshot_dir / f"snapshot_upload_{uuid.uuid4().hex}.jpg"
        snapshot_path.write_bytes(jpeg)
        curl_cmd = [
            "curl",
            "-sS",
            "-k",
            "-X",
            "POST",
            "--fail",
            "--show-error",
            "--form",
            f"payload=@{snapshot_path}",
            uri,
        ]
        if has_cert:
            curl_cmd.extend(["--cert", str(cert_path), "--key", str(key_path)])
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                curl_cmd,
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
            elapsed = max(time.monotonic() - start, 1e-3)
            success = proc.returncode == 0
            stdout = (proc.stdout or "").strip()
            stderr = (proc.stderr or "").strip()
            self.log.debug(
                "Snapshot upload curl rc=%s uri=%s stdout=%s stderr=%s",
                proc.returncode,
                uri,
                stdout,
                stderr,
            )
            if not success:
                self.log.error(
                    "Snapshot upload curl failed (rc=%s) stdout=%s stderr=%s",
                    proc.returncode,
                    stdout,
                    stderr,
                )
            mbps = (len(jpeg) * 8) / elapsed / 1_000_000
            self.log.debug(
                "Snapshot upload curl rc=%s (len=%d) quality=%s dims=%sx%s uri=%s elapsed=%.3fs rate=%.2f Mbps",
                proc.returncode,
                len(jpeg),
                quality or "?",
                dims[0] or "?",
                dims[1] or "?",
                uri,
                elapsed,
                mbps,
            )
            payload: Dict[str, Any] = {}
            dims_payload: Dict[str, Any] = {}
            if dims[0] is not None:
                dims_payload["width"] = dims[0]
            if dims[1] is not None:
                dims_payload["height"] = dims[1]
            if dims_payload:
                payload["payload"] = dims_payload
            if success:
                payload.update({"statusCode": 0})
            else:
                payload.update({"statusCode": 1, "status": "error"})
            out = self.protocol.build_reply(in_msg, payload)
            await self.protocol.send(ws, out)
        except Exception as exc:
            elapsed = max(time.monotonic() - start, 1e-3)
            self.log.error("Snapshot upload exception in %.3fs (%s bytes): %s", elapsed, len(jpeg), exc)
            payload = {"statusCode": 1, "status": "error"}
            out = self.protocol.build_reply(in_msg, payload)
            await self.protocol.send(ws, out)
        finally:
            try:
                snapshot_path.unlink(missing_ok=True)
            except Exception:
                pass

    def _snapshot_debug_write(self, jpeg: bytes):
        try:
            self.protocol.config.snapshot_debug_dir.mkdir(parents=True, exist_ok=True)
            # keep only the most recent snapshot to simplify debugging
            fname = self.protocol.config.snapshot_debug_dir / "snapshot_latest.jpg"
            fname.write_bytes(jpeg)
        except Exception as exc:
            self.log.warning("Snapshot debug failed: %s", exc)


class HousekeepingHandlers(BaseHandlers):
    """Settings Protect pushes and simple commands: store what was sent and acknowledge.

    The proxy has no hardware to apply them to; what matters to Protect is a timely reply (requests
    without a reply wait for Protect's timeout) and, for Get* calls, getting back what it set.
    """

    async def _ack(self, ws: WebSocketClientProtocol, msg: ControllerMessage, data: Optional[Dict[str, Any]] = None) -> None:
        if msg.expects_response():
            payload = {"statusCode": 0, "status": "ok", "deviceID": self._device_id(), **(data or {})}
            await self.protocol.send(ws, self.protocol.build_reply(msg, payload))

    def _store_snapshot(self, fn: str, payload: Dict[str, Any]) -> None:
        # Only lastReceived.<fn>; unlike _persist_incoming_payload this does not merge the payload's
        # keys into the top-level camera settings (weather, overlay, ... keys don't belong there).
        if not payload:
            return
        try:
            self.settings.update({f"lastReceived.{fn}": payload})
        except Exception:
            self.log.exception("Failed to store %s", fn)

    async def on_store_and_ack(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        incoming = msg.payload if isinstance(msg.payload, dict) else {}
        self._store_snapshot(msg.function_name, incoming)
        await self._ack(ws, msg)

    async def on_ack(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        await self._ack(ws, msg)

    async def on_get_overlay_settings(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        stored = _get_setting(self.settings, ["lastReceived.ChangeOverlaySettings"], allow_empty=True)
        await self._ack(ws, msg, stored if isinstance(stored, dict) else {})

    async def on_reset_isp_settings(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        defaults = copy.deepcopy(DEFAULT_CHANGE_ISP_PAYLOAD)
        self._store_snapshot("ChangeIspSettings", defaults)
        self.log.info("%s: image settings reset to defaults", msg.function_name)
        await self._ack(ws, msg, defaults)

    async def on_reboot(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        # A simulated/proxied camera does not reboot; acknowledge so Protect does not wait.
        self.log.info("Reboot requested by Protect: acknowledged, not rebooting (proxy)")
        await self._ack(ws, msg)


class DayNightHandlers(BaseHandlers):
    """Light level and IR zones (state in protocol.day_night, see Unifi/sim/day_night.py)."""

    async def _reply_with(self, ws: WebSocketClientProtocol, msg: ControllerMessage, data: Dict[str, Any]) -> None:
        if msg.expects_response():
            payload = {"statusCode": 0, "status": "ok", "deviceID": self._device_id(), **data}
            await self.protocol.send(ws, self.protocol.build_reply(msg, payload))

    async def on_get_illuminance(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        await self._reply_with(ws, msg, self.protocol.day_night.illuminance())

    async def on_get_ir_zone_settings(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        await self._reply_with(ws, msg, self.protocol.day_night.ir_zone_settings())

    async def on_set_ir_zone_pct(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        payload = msg.payload if isinstance(msg.payload, dict) else {}
        self._persist_incoming_payload(msg.function_name, payload)
        await self._reply_with(ws, msg, self.protocol.day_night.set_ir_zones(payload))

    async def on_turn_on_optimize_ir(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        payload = msg.payload if isinstance(msg.payload, dict) else {}
        self._persist_incoming_payload(msg.function_name, payload)
        await self._reply_with(ws, msg, self.protocol.day_night.turn_on_optimize_ir(payload))


class PtzHandlers(BaseHandlers):
    """Pan/tilt for a simulated PTZ backed by a real camera (settings["ptz"], see ptz_controller.py).

    Protect 7.3.74 sends these over avclient when the camera has no ptz1 socket open (docs/ptz.md).
    Without a configured backend every command is acknowledged and ignored.
    """

    def _controller(self):
        ctrl = getattr(self.protocol, "ptz", None)
        if ctrl is not None:
            return ctrl
        cfg = _get_setting(self.settings, ["ptz"], allow_empty=True)
        if not isinstance(cfg, dict) or not cfg.get("backend"):
            return None
        from Unifi.drivers.ptz_controller import PtzController

        ctrl = PtzController(cfg, self.log)
        self.protocol.ptz = ctrl
        return ctrl

    @staticmethod
    def _payload(msg: ControllerMessage) -> Dict[str, Any]:
        return msg.payload if isinstance(msg.payload, dict) else {}

    async def _done(self, ws, msg: ControllerMessage, data: Optional[Dict[str, Any]] = None) -> None:
        if msg.expects_response():
            await self._reply_ok(ws, msg, data or {})

    async def _guard(self, ws, msg: ControllerMessage, coro) -> None:
        try:
            await coro
        except Exception as exc:
            self.log.warning("PTZ %s failed: %s", msg.function_name, exc)
        await self._done(ws, msg)

    async def on_continuous_move(self, ws, msg: ControllerMessage):
        p, ctrl = self._payload(msg), self._controller()
        self.log.info("PTZ ContinuousMove x=%s y=%s z=%s", p.get("x"), p.get("y"), p.get("z"))
        if ctrl is None:
            return await self._done(ws, msg)
        await self._guard(ws, msg, ctrl.continuous(p.get("x") or 0, p.get("y") or 0))

    async def on_relative_position(self, ws, msg: ControllerMessage):
        p, ctrl = self._payload(msg), self._controller()
        self.log.info("PTZ RelativePosition pan=%s tilt=%s", p.get("panPos"), p.get("tiltPos"))
        if ctrl is None:
            return await self._done(ws, msg)
        await self._guard(ws, msg, ctrl.relative(p.get("panPos") or 0, p.get("tiltPos") or 0))

    async def on_center(self, ws, msg: ControllerMessage):
        p, ctrl = self._payload(msg), self._controller()
        self.log.info("PTZ Center x=%s y=%s", p.get("x"), p.get("y"))
        if ctrl is None or p.get("x") is None or p.get("y") is None:
            return await self._done(ws, msg)
        await self._guard(ws, msg, ctrl.center(p["x"], p["y"]))

    async def on_get_current_position(self, ws, msg: ControllerMessage):
        ctrl = self._controller()
        data = {"steps": {"pan": 0, "tilt": 0, "zoom": 0, "focus": 0}, "degree": {"pan": 0, "tilt": 0, "zoom": 0}}
        if ctrl is not None:
            try:
                data = await ctrl.current_position()
            except Exception as exc:
                self.log.warning("PTZ GetCurrentPosition failed: %s", exc)
        self.log.info("PTZ GetCurrentPosition -> %s", data.get("steps"))
        await self._done(ws, msg, data)

    async def on_preset(self, ws, msg: ControllerMessage):
        p, ctrl = self._payload(msg), self._controller()
        action = p.get("action")
        self.log.info("PTZ Preset %s index=%s", action, p.get("index", (p.get("item") or {}).get("index")))
        if ctrl is not None:
            if action == "config":
                ctrl.config_presets(p.get("items"))
            elif action == "set" and isinstance(p.get("item"), dict):
                ctrl.config_presets([p["item"]])  # Home (index -1) and saved presets
            elif action == "go" and p.get("index") is not None:
                try:
                    await ctrl.goto_preset(p["index"])
                except Exception as exc:
                    self.log.warning("PTZ Preset go %s failed: %s", p.get("index"), exc)
            elif action == "stop":
                try:
                    await ctrl.stop()
                except Exception as exc:
                    self.log.warning("PTZ Preset stop failed: %s", exc)
        await self._done(ws, msg)

    async def on_ack_only(self, ws, msg: ControllerMessage):
        """Zoom (no zoom on the backend), Patrol, Enable/DisablePtzControl: accepted."""
        self.log.info("PTZ %s (acknowledged) %s", msg.function_name, json.dumps(self._payload(msg))[:200])
        await self._done(ws, msg)


class AnalyticsHandlers(BaseHandlers):
    async def on_analytics_test(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        if msg.expects_response():
            incoming = msg.payload if isinstance(msg.payload, dict) else {}
            self._persist_incoming_payload(msg.function_name, incoming)
            await self._reply_ok(ws, msg, incoming)

    async def on_update_face_db_request(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        if msg.expects_response():
            incoming = msg.payload if isinstance(msg.payload, dict) else {}
            self._persist_incoming_payload(msg.function_name, incoming)
            await self._reply_ok(ws, msg, incoming)


def build_handler_registry(settings, driver, logger: logging.Logger, protocol: "WssProtocol") -> HandlerRegistry:
    reg = HandlerRegistry()
    maint = MaintenanceHandlers(settings, driver, logger, protocol)
    sets = SettingsHandlers(settings, driver, logger, protocol)
    reg.background.append(sets)
    snap = SnapshotHandlers(settings, driver, logger, protocol)
    anal = AnalyticsHandlers(settings, driver, logger, protocol)
    dn = DayNightHandlers(settings, driver, logger, protocol)
    ptz = PtzHandlers(settings, driver, logger, protocol)
    reg.register("ContinuousMove", ptz.on_continuous_move)
    reg.register("RelativePosition", ptz.on_relative_position)
    reg.register("Center", ptz.on_center)
    reg.register("GetCurrentPosition", ptz.on_get_current_position)
    reg.register("Preset", ptz.on_preset)
    for name in ("Zoom", "Patrol", "EnablePtzControl", "DisablePtzControl"):
        reg.register(name, ptz.on_ack_only)
    hk = HousekeepingHandlers(settings, driver, logger, protocol)
    for name in (
        "ChangeSmartDetectSettings",
        "ChangeSmartMotionSettings",
        "ChangeBrightnessSettings",
        "ChangeInterfaceSettings",
        "ChangeOverlaySettings",
        "ChangePTZAutoTrackSettings",
        "SendWeatherUpdate",
    ):
        reg.register(name, hk.on_store_and_ack)
    for name in ("SmartMotionTest", "TestAndApplyNetworkSettings", "DisableLogging", "StartService"):
        reg.register(name, hk.on_ack)
    reg.register("GetOverlaySettings", hk.on_get_overlay_settings)
    reg.register("ResetIspSettings", hk.on_reset_isp_settings)
    reg.register("ResetToDefaults", hk.on_reset_isp_settings)
    reg.register("Reboot", hk.on_reboot)
    reg.register("GetIlluminance", dn.on_get_illuminance)
    reg.register("GetIRZoneSettings", dn.on_get_ir_zone_settings)
    reg.register("SetIRZonePct", dn.on_set_ir_zone_pct)
    reg.register("TurnOnOptimizeIR", dn.on_turn_on_optimize_ir)

    reg.register("ubnt_avclient_paramAgreement", maint.on_param_agreement)
    reg.register("ubnt_avclient_timeSync", maint.on_time_sync)
    reg.register("EventPoorNetwork", maint.on_event_poor_network)
    reg.register("GetSystemStats", maint.on_get_system_stats)
    reg.register("NetworkStatus", maint.on_network_status)
    reg.register("StopService", maint.on_stop_service)
    reg.register("EnableLogging", maint.on_enable_logging)

    reg.register("ChangeVideoSettings", sets.on_change_video_settings)
    reg.register("ChangeIspSettings", sets.on_change_isp_settings)
    reg.register("ChangeAudioEventsSettings", sets.on_change_audio_events_settings)
    reg.register("ChangeOsdSettings", sets.on_change_osd_settings)
    reg.register("ChangeSoundLedSettings", sets.on_change_sound_led_settings)
    reg.register("ChangeTalkbackSettings", sets.on_change_talkback_settings)
    reg.register("ChangeAnalyticsSettings", sets.on_change_analytics_settings)
    reg.register("ChangeDeviceSettings", sets.on_change_device_settings)
    reg.register("UpdateUsernamePassword", sets.on_update_username_password)
    reg.register("ChangeClarityZones", sets.on_change_clarity_zones)
    reg.register("AudioAgentChangeTuning", sets.on_audio_agent_change_tuning)
    reg.register("UpdateFirmwareRequest", sets.on_update_firmware_request)

    reg.register("GetRequest", snap.on_get_request)

    reg.register("AnalyticsTest", anal.on_analytics_test)
    reg.register("UpdateFaceDBRequest", anal.on_update_face_db_request)

    return reg


# --------------------------------------------------------------------------- #
# 6. Protocol core                                                            #
# --------------------------------------------------------------------------- #


class WssProtocol:
    def __init__(
        self,
        settings,
        driver,
        logger: logging.Logger,
        tcp_in_log: logging.Logger | None,
        tcp_out_log: logging.Logger | None,
        config: WssConfig,
        log_filter: LogFilter,
        capture: MessageCapture,
    ):
        self.settings = settings
        self.driver = driver
        self.log = logger
        self.tcp_in_log = tcp_in_log
        self.tcp_out_log = tcp_out_log
        self.config = config
        self.log_filter = log_filter
        self.capture = capture
        self._msg_id = 0
        self.minimal_mode = bool(_get_setting(settings, ["wss.minimalMode", "minimalMode"]))
        self._raw_dump_path: Path | None = None
        self._raw_dump_fp = None
        self.day_night = DayNightSimulator()  # before the handlers: DayNightHandlers use it
        self.ptz = None  # PtzController, created on the first PTZ command (PtzHandlers)
        self.talkback = None  # Talkback of the live connection (Unifi/drivers/talkback.py)
        self.rang_at: Optional[float] = None  # time.monotonic() of the last ring (WssManager.ring)
        self.handlers = build_handler_registry(settings, driver, logger, self)

    def _next_msg_id(self) -> int:
        self._msg_id += 1
        return self._msg_id

    def reset_msg_id(self, start_at: int = 0) -> None:
        self._msg_id = start_at

    def build_reply(self, in_msg: ControllerMessage, payload: Dict[str, Any]) -> CameraMessage:
        return CameraMessage.reply_to(in_msg, self._next_msg_id(), payload)

    def start_raw_dump(self, path: Path | None) -> None:
        if not path:
            return
        if self._raw_dump_fp:
            try:
                self._raw_dump_fp.close()
            except Exception:
                pass
        path.parent.mkdir(parents=True, exist_ok=True)
        self._raw_dump_path = path
        self._raw_dump_fp = path.open("w", encoding="utf-8")

    def stop_raw_dump(self) -> None:
        if not self._raw_dump_fp:
            return
        try:
            self._raw_dump_fp.close()
        except Exception:
            pass
        self._raw_dump_fp = None

    def _raw_dump(self, direction: Direction, raw: str) -> None:
        if not self._raw_dump_fp:
            return
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "dir": direction.value,
            "raw": raw,
        }
        try:
            self._raw_dump_fp.write(json.dumps(entry, ensure_ascii=True) + "\n")
            self._raw_dump_fp.flush()
        except Exception:
            pass

    async def send(self, ws: WebSocketClientProtocol, msg: CameraMessage) -> None:
        raw = msg.to_json()
        self.log_filter.log(self.log, Direction.TX, msg.function_name, raw)
        self._raw_dump(Direction.TX, raw)
        if self.tcp_out_log:
            self.tcp_out_log.debug(raw)
        await ws.send(raw)

    async def send_hello(self, ws: WebSocketClientProtocol) -> None:
        if self.minimal_mode:
            cam_ip = _get_setting(self.settings, ["device.host", "host"], allow_empty=True) or ""
            payload = {
                "fwVersion": _get_setting(self.settings, ["device.firmwareVersion", "firmwareVersion"], allow_empty=True)
                or "",
                "ip": cam_ip,
                "uptime": int(_get_setting(self.settings, ["runtime.uptime", "uptime"], allow_empty=True) or 0),
                "connectionHost": cam_ip,
                "connectionSecurePort": 7442,
                "protocolVersion": 1,
            }
            msg = CameraMessage(
                function_name="ubnt_avclient_hello",
                message_id=self._next_msg_id(),
                in_response_to=0,
                payload=payload,
            )
            await self.send(ws, msg)
            return
        cam_ip = _get_setting(self.settings, ["device.host", "host"], allow_empty=True) or ""
        mgmt_host = _get_setting(
            self.settings,
            ["management.connectionHost", "mgmt.connectionHost", "wss.connectionHost", "connectionHost"],
            allow_empty=True,
        ) or (f"{cam_ip}:7442" if cam_ip else "")
        host_only, port = _parse_hostport(str(mgmt_host))
        features = self._camera_features()
        protocol_version = _get_setting(self.settings, ["device.protocolVersion", "protocolVersion"], allow_empty=True) or 67
        reboot_timeout = _get_setting(self.settings, ["wss.rebootTimeoutSec", "rebootTimeoutSec"], allow_empty=True) or 30
        upgrade_timeout = _get_setting(self.settings, ["wss.upgradeTimeoutSec", "upgradeTimeoutSec"], allow_empty=True) or 150
        firmware_version = _get_setting(self.settings, ["device.firmwareVersion", "firmwareVersion"], allow_empty=True) or "v5.0.129"
        semver = (
            _get_setting(self.settings, ["device.semver", "semver"], allow_empty=True)
            or _extract_semver(firmware_version)
            or firmware_version
        )
        fw_version_payload = _semver_safe_fw_version(firmware_version, semver)
        model = _get_setting(self.settings, ["device.model", "device.marketName", "type", "marketName"], allow_empty=True) or "UVC Camera"
        name = _get_setting(self.settings, ["device.name", "name", "device.model", "type"], allow_empty=True) or (model or "Camera")
        mac_raw = str(_get_setting(self.settings, ["device.mac", "mac"], allow_empty=True) or "")
        mac_compact = re.sub(r"[^0-9A-Fa-f]", "", mac_raw).upper()
        payload = {
            "adoptionCode": _get_setting(self.settings, ["wss.adoptionCode", "adoptionCode"], allow_empty=True) or "",
            "connectionHost": host_only,
            "connectionSecurePort": port,
            "features": features,
            "fwVersion": fw_version_payload,
            "semver": semver,
            "hwrev": int(_get_setting(self.settings, ["device.hwrev", "hwrev"], allow_empty=True) or 10),
            "ip": cam_ip,
            "mac": mac_compact,
            "model": model,
            "name": name,
            "protocolVersion": int(protocol_version),
            "rebootTimeoutSec": int(reboot_timeout),
            "upgradeTimeoutSec": int(upgrade_timeout),
            "uptime": int(_get_setting(self.settings, ["runtime.uptime", "uptime"], allow_empty=True) or 0),
        }
        msg = CameraMessage(
            function_name="ubnt_avclient_hello",
            message_id=self._next_msg_id(),
            in_response_to=0,
            payload=payload,
        )
        await self.send(ws, msg)

    def _camera_features(self) -> Dict[str, Any]:
        """Camera features for the hello and EventFeatureFlagsUpdated: the settings file's, plus what the Bridge
        adds (smart detection, package, PTZ, speaker), minus what it can't do (Unifi/feature_limits.py)."""
        features = copy.deepcopy(
            _get_setting(self.settings, ["device.features", "features", "capabilities.features", "capabilities"], allow_empty=True)
            or {}
        )
        if not isinstance(features, dict):
            features = {}
        frigate_cfg = _get_setting(self.settings, ["frigate"], allow_empty=True)
        if isinstance(frigate_cfg, dict) and frigate_cfg.get("enabled"):
            # Frigate detects for this camera: declare smart detection so Protect sends its
            # smart-detect settings and zones (Unifi/frigate_config.py builds Frigate's config from them).
            from Unifi.frigate_config import smart_detect_features

            features = smart_detect_features(features)
        from Unifi.package_detect import package_enabled, package_features

        if package_enabled(self.settings):
            # Package support on the main lens (opt-in, Unifi/package_detect.py).
            features = package_features(features)
        ptz_cfg = _get_setting(self.settings, ["ptz"], allow_empty=True)
        if isinstance(ptz_cfg, dict) and ptz_cfg.get("backend"):
            from Unifi.drivers.ptz_controller import PtzMapping

            features.update(PtzMapping(ptz_cfg).features())
        # Speaker (talk button in Protect) only when the go2rtc source has a talk-back track.
        from Unifi.drivers.talkback import apply_speaker_feature

        features = apply_speaker_feature(features, self.settings)
        # An explicit "no" for the controls the Bridge can't honour; the modules come last, so their keys win.
        from Unifi.feature_limits import apply_feature_limits

        return self._module_features(apply_feature_limits(features, self.settings))

    def _module_features(self, features: Dict[str, Any]) -> Dict[str, Any]:
        """The features with the modules' additions; unchanged without a hook or when it fails."""
        hook = _camera_features_hook
        if hook is None:
            return features
        try:
            added = hook(self.settings, copy.deepcopy(features))
        except Exception:
            self.log.exception("WSS: the camera features hook failed")
            return features
        return added if isinstance(added, dict) else features

    async def send_feature_flags_updated(self, ws: WebSocketClientProtocol) -> None:
        if self.minimal_mode:
            return
        features = self._camera_features()
        if not isinstance(features, dict) or not features:
            return
        msg = CameraMessage(
            function_name="EventFeatureFlagsUpdated",
            message_id=self._next_msg_id(),
            in_response_to=0,
            # Protect 7.x reads the whole payload as the features object. Wrapping it in
            # {"features": ...} reset every flag to its default right after the hello set them.
            payload=features,
        )
        await self.send(ws, msg)

    async def handle_rx(self, ws: WebSocketClientProtocol, incoming: Any) -> None:
        self.last_rx = time.time()  # health view: last message from Protect
        raw = incoming
        if isinstance(incoming, (bytes, bytearray)):
            try:
                raw = incoming.decode("utf-8")
            except Exception:
                self.log_filter.log(self.log, Direction.RX, "", f"(binary {len(incoming)} bytes)")
                if self.tcp_in_log:
                    self.tcp_in_log.debug(f"(binary {len(incoming)} bytes)")
                return
        if not isinstance(raw, str):
            return
        try:
            msg = ControllerMessage.from_json(raw)
        except Exception:
            self.log_filter.log(self.log, Direction.RX, "", raw[:200])
            if self.tcp_in_log:
                self.tcp_in_log.debug(raw)
            self._raw_dump(Direction.RX, raw)
            return

        if self.tcp_in_log:
            self.tcp_in_log.debug(raw)
        self.log_filter.log(self.log, Direction.RX, msg.function_name, raw)
        self._raw_dump(Direction.RX, raw)
        validate_message_schema(msg, self.log)
        self.capture.maybe_record(msg)

        if msg.function_name == "ubnt_avclient_hello":
            self.log.debug("WSS: controller hello received (msgId=%s)", msg.message_id)
            return

        handler = self.handlers.get(msg.function_name)
        if handler:
            await handler(ws, msg)
            return

        if msg.function_name == "ubnt_avclient_paramAgreement" and msg.expects_response():
            await self._reply_ok(ws, msg)
            return

        if msg.expects_response():
            # Unknown request: reply ok so Protect doesn't wait for its timeout. Logged so the
            # message can get a proper handler (see the compatibility scoreboard).
            self.log.info("WSS: auto-acked unhandled request %s", msg.function_name)
            await self._reply_ok(ws, msg)
            return
        self.log.debug("WSS: unhandled %s (expect=%s): %s", msg.function_name, msg.response_expected, msg.raw)

    async def _reply_ok(self, ws: WebSocketClientProtocol, msg: ControllerMessage):
        payload = {"statusCode": 0, "status": "ok"}
        out = self.build_reply(msg, payload)
        await self.send(ws, out)

    async def stop_background(self) -> None:
        """Cancel the handlers' background work of the ending connection (stream starts queued
        by ChangeVideoSettings); runs before the driver shutdown closes the streams."""
        for owner in getattr(self.handlers, "background", ()):
            try:
                await owner.stop_background()
            except Exception:
                self.log.exception("WSS: stopping background work failed")


# --------------------------------------------------------------------------- #
# 7. Thread wrapper                                                            #
# --------------------------------------------------------------------------- #


class WssManager(threading.Thread):
    SOURCE_HOLD_POLL_S = 0.5  # how often a held-back connection asks whether the video is there

    def __init__(
        self,
        settings,
        token_event: threading.Event,
        stop_event: threading.Event,
        logger: logging.Logger,
        tcp_in_log: logging.Logger | None = None,
        tcp_out_log: logging.Logger | None = None,
        driver=None,
    ):
        super().__init__(daemon=True, name="WSSManager")
        self.settings = settings
        self.token_event = token_event
        self.stop_event = stop_event
        self.log = logger
        self.tcp_in_log = tcp_in_log
        self.tcp_out_log = tcp_out_log
        self.driver = driver or StreamDriver(settings, logger)
        # Set by WssService before start(): keeps a camera whose video source is gone away from
        # Protect (Unifi/drivers/source_watch.py). None: the connection never depends on the source.
        self.source = None
        self.config = WssConfig.from_env()
        self.log.info(
            "WSS config: secure_transfer=%s snapshot_debug=%s snapshot_dir=%s capture_enabled=%s capture_file=%s log_only=%s silence=%s throttle=%s",
            self.config.use_secure_transfer,
            self.config.snapshot_debug,
            self.config.snapshot_debug_dir,
            self.config.capture_enabled,
            self.config.capture_file or "",
            sorted(self.config.log_only) if self.config.log_only else [],
            sorted(self.config.silence) if self.config.silence else [],
            self.config.throttle_secs,
        )
        self.log_filter = LogFilter(self.config)
        capture = MessageCapture(self.config, logger)
        self.protocol = WssProtocol(
            settings,
            self.driver,
            logger,
            self.tcp_in_log,
            self.tcp_out_log,
            self.config,
            self.log_filter,
            capture,
        )
        # Live connection, set while _serve_loop runs; used by send_event() from other threads.
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ws: Optional[WebSocketClientProtocol] = None
        self.motion = MotionSimulator()
        self._motion_updates = None  # concurrent.futures.Future of the periodic update task
        self.smart = SmartDetectSimulator()
        self._smart_task = None  # concurrent.futures.Future of the running simulated detection
        self.audio = AudioSimulator()
        self._audio_task = None  # concurrent.futures.Future of the running simulated audio detection
        # Camera events (simulated or from Frigate) are stamped on the recording channel's stream
        # clock, like a real camera's: Protect matches event tracks to the recording by it (events
        # on an unrelated clock were never analysed further, 2026-11-29).
        for sim in (self.motion, self.smart, self.audio):
            sim.stream_clock_ms = self._event_stream_clock

    def _event_stream_clock(self) -> Optional[int]:
        clock = getattr(self.driver, "stream_clock_ms", None)
        return clock("video1") if clock is not None else None

    # ------------------------------------------------------------------ #
    # Camera-initiated events (simulation)                               #
    # ------------------------------------------------------------------ #
    def is_connected(self) -> bool:
        return self._loop is not None and self._ws is not None

    def send_event(self, function_name: str, payload: Dict[str, Any], timeout: float = 5.0) -> None:
        """Send a camera->NVR event on the live websocket. Safe to call from any thread."""
        loop, ws = self._loop, self._ws
        if loop is None or ws is None:
            raise NotConnectedError("camera websocket is not connected")

        async def _send() -> None:
            msg = CameraMessage(
                function_name=function_name,
                message_id=self.protocol._next_msg_id(),
                in_response_to=0,
                payload=payload,
            )
            await self.protocol.send(ws, msg)

        asyncio.run_coroutine_threadsafe(_send(), loop).result(timeout=timeout)

    def ring(self, function_name: str, payload: Dict[str, Any]) -> None:
        """Send a doorbell ring; the message itself comes from Modules/doorbell.py. Protect then asks
        for the picture, so its snapshot requests are logged for RING_SNAPSHOT_LOG_S seconds."""
        if not self.is_connected():
            raise NotConnectedError("camera websocket is not connected")
        self.protocol.rang_at = time.monotonic()  # before sending: the request can follow at once
        self.send_event(function_name, payload)
        self.log.info("RING: sent %s %s; logging Protect's snapshot requests for %d s",
                      function_name, payload, RING_SNAPSHOT_LOG_S)

    def simulate_motion(self, edge: str, level: Optional[int] = None) -> Dict[str, Any]:
        payload = self.motion.payload_for(edge, level)
        if edge == "stop":
            # Cancel the periodic level updates before sending stop, so none goes out after it.
            self._stop_motion_updates()
        self.send_event(MOTION_FUNCTION_NAME, payload)
        self.motion.commit(edge, payload)
        self.log.info("SIM: sent %s edge=%s eventId=%s", MOTION_FUNCTION_NAME, payload["edgeType"], payload["eventId"])
        if edge == "start":
            self._start_motion_updates()
        elif edge == "stop":
            self._stop_motion_updates()
        return payload

    def _start_motion_updates(self) -> None:
        """While motion is active, send the periodic level updates real cameras send (~2 s)."""
        self._stop_motion_updates()
        loop = self._loop
        if loop is None:
            return

        async def _updates() -> None:
            while True:
                await asyncio.sleep(MOTION_UPDATE_INTERVAL_S)
                ws = self._ws
                if ws is None or not self.motion.active:
                    return
                try:
                    payload = self.motion.payload_for("update")
                except Exception:
                    return
                await self.protocol.send(
                    ws,
                    CameraMessage(
                        function_name=MOTION_FUNCTION_NAME,
                        message_id=self.protocol._next_msg_id(),
                        in_response_to=0,
                        payload=payload,
                    ),
                )
                self.motion.commit("update", payload)

        self._motion_updates = asyncio.run_coroutine_threadsafe(_updates(), loop)

    def _stop_motion_updates(self) -> None:
        fut = getattr(self, "_motion_updates", None)
        if fut is not None:
            fut.cancel()
            self._motion_updates = None

    def simulate_smart_detect(self, object_type: str, seconds: float, confidence: int = 85, zone: int = 1,
                              re_verify_eligible: bool = False,
                              re_verification_snapshot_path: Optional[str] = None) -> Dict[str, Any]:
        """Run one simulated detection (enter, moving every 0.4 s, leave) in the background."""
        loop, ws = self._loop, self._ws
        if loop is None or ws is None:
            raise NotConnectedError("camera websocket is not connected")
        enter = self.smart.enter(object_type, confidence, zone, re_verify_eligible,
                                 re_verification_snapshot_path)  # raises if one is running
        steps = max(1, int(seconds / SMART_UPDATE_INTERVAL_S))

        async def _send(payload: Dict[str, Any]) -> None:
            await self.protocol.send(
                ws,
                CameraMessage(
                    function_name=SMART_FUNCTION_NAME,
                    message_id=self.protocol._next_msg_id(),
                    in_response_to=0,
                    payload=payload,
                ),
            )

        async def _run() -> None:
            try:
                await _send(enter)
                for i in range(1, steps + 1):
                    await asyncio.sleep(SMART_UPDATE_INTERVAL_S)
                    await _send(self.smart.moving(i / steps))
                await _send(self.smart.leave())
                self.log.info("SIM: smart detection done type=%s", object_type)
            except asyncio.CancelledError:
                self.smart.reset()
                raise
            except Exception as exc:
                self.smart.reset()
                self.log.warning("SIM: smart detection failed: %s", exc)

        self._smart_task = asyncio.run_coroutine_threadsafe(_run(), loop)
        self.log.info("SIM: smart detection started type=%s seconds=%s eventId=%s", object_type, seconds, enter["eventId"])
        return enter

    def simulate_package(self, confidence: int = 80, zone: Optional[int] = None) -> Dict[str, Any]:
        """Send one simulated "packageDetected" EventSmartDetect (Unifi/package_detect.py).
        Zone: the given one, else the first zone Protect set to package, else 1."""
        from Unifi.package_detect import package_enabled, package_zones

        if not package_enabled(self.settings):
            raise ValueError("package detection is off for this camera (POST /api/cameras/<file>/package)")
        if zone is None:
            zones = package_zones(self.settings)
            zone = zones[0] if zones else 1
        payload = self.smart.package_detected(confidence, int(zone))
        self.send_event(SMART_FUNCTION_NAME, payload)
        self.log.info("SIM: package detected zone=%s eventId=%s", zone, payload["eventId"])
        return payload

    def simulate_scene(self, scene: str, lux: Optional[int] = None) -> Dict[str, Any]:
        """Switch the simulated day/night scene: EventIspSceneStatus to Protect, light level for GetIlluminance."""
        payload = self.protocol.day_night.set_scene(scene, lux)  # validates first
        self.send_event("EventIspSceneStatus", payload)
        self.log.info("SIM: scene %s (lux %s)", payload["scene"], self.protocol.day_night.lux)
        return {**payload, "lux": self.protocol.day_night.lux}

    def simulate_audio(self, audio_type: str, seconds: float, level: int = 80) -> Dict[str, Any]:
        """Run one simulated audio detection (enter, moving every 1 s, leave) in the background."""
        loop, ws = self._loop, self._ws
        if loop is None or ws is None:
            raise NotConnectedError("camera websocket is not connected")
        enter = self.audio.enter(audio_type, level)  # raises if one is running
        steps = max(0, int(seconds / AUDIO_UPDATE_INTERVAL_S) - 1)

        async def _send(payload: Dict[str, Any]) -> None:
            await self.protocol.send(
                ws,
                CameraMessage(
                    function_name=AUDIO_FUNCTION_NAME,
                    message_id=self.protocol._next_msg_id(),
                    in_response_to=0,
                    payload=payload,
                ),
            )

        async def _run() -> None:
            try:
                await _send(enter)
                for _ in range(steps):
                    await asyncio.sleep(AUDIO_UPDATE_INTERVAL_S)
                    await _send(self.audio.moving())
                await asyncio.sleep(AUDIO_UPDATE_INTERVAL_S)
                await _send(self.audio.leave())
                self.log.info("SIM: audio detection done type=%s", audio_type)
            except asyncio.CancelledError:
                self.audio.reset()
                raise
            except Exception as exc:
                self.audio.reset()
                self.log.warning("SIM: audio detection failed: %s", exc)

        self._audio_task = asyncio.run_coroutine_threadsafe(_run(), loop)
        self.log.info("SIM: audio detection started type=%s seconds=%s eventId=%s", audio_type, seconds, enter["eventId"])
        return enter

    def _stop_audio(self) -> None:
        fut = getattr(self, "_audio_task", None)
        if fut is not None:
            fut.cancel()
            self._audio_task = None
        audio = getattr(self, "audio", None)
        if audio is not None:
            audio.reset()

    def _stop_smart_detect(self) -> None:
        fut = getattr(self, "_smart_task", None)
        if fut is not None:
            fut.cancel()
            self._smart_task = None
        smart = getattr(self, "smart", None)
        if smart is not None:
            smart.reset()

    def run(self):
        source = getattr(self, "source", None)
        if source is not None:
            try:
                source.start()
            except Exception as exc:
                self.log.warning("WSS: source check not started (connecting without it): %s", exc)
                self.source = source = None
        try:
            self._run_connections()
        finally:
            if source is not None:
                source.stop()

    def _source_allows_connect(self) -> bool:
        source = getattr(self, "source", None)
        try:
            return source is None or source.may_connect()
        except Exception as exc:
            self.log.warning("WSS: source check failed; connecting: %s", exc)
            return True

    def _source_gone(self) -> bool:
        source = getattr(self, "source", None)
        try:
            return source is not None and source.must_disconnect()
        except Exception as exc:
            self.log.warning("WSS: source check failed; staying connected: %s", exc)
            return False

    def _run_connections(self):
        current_key: Optional[Tuple[str, int, str]] = None
        while not self.stop_event.is_set():
            token = _get_setting(self.settings, ["management.token", "mgmt.token"])
            hostport = _get_setting(self.settings, ["management.connectionHost", "mgmt.connectionHost"])
            if not token or not hostport:
                self.log.debug("WSS: waiting for token/host...")
                self.token_event.wait(timeout=10)
                self.token_event.clear()
                continue

            if not self._source_allows_connect():
                self.stop_event.wait(timeout=self.SOURCE_HOLD_POLL_S)  # no video yet, or the camera is gone
                continue

            host, port = _parse_hostport(str(hostport))
            key = (host, port, token)
            if key != current_key:
                self.log.info("WSS: (re)connecting to %s:%s (token/host changed)", host, port)
                current_key = key

            try:
                asyncio.run(self._connect_and_serve(host, port, token))
            except Exception as exc:
                self.log.warning("WSS: connection failed: %s; retrying in 5s", exc)
                self.token_event.wait(timeout=5)
                self.token_event.clear()

    async def _connect_and_serve(self, host: str, port: int, token: str):
        url = f"wss://{host}:{port}/camera/1.0/ws?token={token}"
        try:
            await self.driver.ensure_ingest()
        except Exception as exc:
            self.log.error("WSS: failed to start snapshot ingest: %s", exc)

        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE

        cert_file, key_file = client_cert_paths(self.settings)
        if os.path.exists(cert_file) and os.path.exists(key_file):
            try:
                ssl_ctx.load_cert_chain(cert_file, key_file)
            except Exception as exc:
                self.log.warning("WSS: could not load client cert/key: %s", exc)

        headers = {
            # Uppercase, like real cameras: the Protect 7.x Device Server looks the camera up by this
            # exact MAC (stored uppercase); lowercase gives "ignored motion event ...: camera not found".
            "Camera-Mac": str(_require_setting(self.settings, ["device.mac", "mac"], "device.mac")).upper().replace(":", ""),
            "Camera-Model": _require_setting(self.settings, ["device.sysid", "sysid"], "device.sysid"),
        }

        kwargs = dict(ssl=ssl_ctx, additional_headers=headers)
        if self.config.use_secure_transfer:
            kwargs["subprotocols"] = ["secure_transfer"]

        self.log.info("WSS: connecting to controller")
        self.log.debug("WSS: URL=%s subprotocols=%s headers=%s", url, kwargs.get("subprotocols"), headers)

        raw_path = _get_setting(self.settings, ["wss.rawDumpFile", "rawDumpFile"], allow_empty=True)
        if raw_path:
            raw_path = Path(str(raw_path))
        else:
            mac = str(_require_setting(self.settings, ["device.mac", "mac"], "device.mac"))
            suffix = mac.replace(":", "").upper() or "UNKNOWN"
            raw_path = Path("logs") / f"wss_raw_{suffix}.ndjson"
        self.protocol.start_raw_dump(raw_path)
        try:
            async with websockets.connect(url, **kwargs) as ws:
                self.log.info("WSS: connected (agreed subprotocol=%s)", ws.subprotocol)
                try:
                    self.log.debug("WSS: response headers: %s", dict(ws.response_headers))
                except Exception:
                    pass
                await self._serve_loop(ws)
        finally:
            self.protocol.stop_raw_dump()
            await self._shutdown_driver()

    async def _shutdown_driver(self) -> None:
        """End the readers, forwarders and snapshot ingest this connection started (they would
        outlive the connection's event loop otherwise). Runs on every disconnect and on stop."""
        shutdown = getattr(self.driver, "shutdown", None)
        if shutdown is None:
            return
        try:
            await asyncio.wait_for(shutdown(), timeout=15)
        except Exception as exc:
            self.log.warning("WSS: stream shutdown incomplete: %s", exc)

    async def _serve_loop(self, ws: WebSocketClientProtocol):
        if not _get_setting(self.settings, ["wss.skipHello", "skipHello"]):
            self.protocol.reset_msg_id(-1)
            await self.protocol.send_hello(ws)
            await self.protocol.send_feature_flags_updated(ws)
        self._loop, self._ws = asyncio.get_running_loop(), ws
        self.connected_at, self.connects = time.time(), getattr(self, "connects", 0) + 1  # health view
        # Stopping the camera sets stop_event; the receive loop below never checked it, so a
        # connected camera stayed online in Protect after "stop" (only docker stop ended it).
        watcher = asyncio.ensure_future(self._close_on_stop(ws))
        # Re-open the streams in the background: Protect expects the paramAgreement answer within
        # 5 s, and opening a slow camera's streams took 26-60 s (the handshake then timed out and
        # Protect dropped the camera with AUTH_ERROR, 2026-11-29).
        persisted = asyncio.ensure_future(self._apply_persisted_video_settings(ws))
        talkback = await self._open_talkback(ws)
        talkback_probe = asyncio.ensure_future(self._probe_talkback(talkback)) if talkback else None
        try:
            async for incoming in ws:
                await self.protocol.handle_rx(ws, incoming)
        except ConnectionClosed as exc:
            self.log.warning("WSS: server closed: code=%s reason=%s", getattr(exc, "code", None), getattr(exc, "reason", None))
            raise
        except Exception:
            self.log.exception("WSS: serve_loop crashed")
            raise
        finally:
            watcher.cancel()
            persisted.cancel()
            stop_background = getattr(self.protocol, "stop_background", None)
            if stop_background is not None:
                await stop_background()
            if talkback_probe is not None:
                talkback_probe.cancel()
            if talkback is not None:
                self.protocol.talkback = None
                try:
                    await talkback.close()
                except Exception:
                    self.log.exception("TALKBACK: close failed")
            self._stop_motion_updates()
            self._stop_smart_detect()
            self._stop_audio()
            self._loop, self._ws = None, None
            self.motion.reset()  # an event left open on a dropped connection is gone

    async def _open_talkback(self, ws):
        """Listen for Protect's talk-back audio (a local UDP bind, no waiting on the handshake)."""
        try:
            from Unifi.drivers.talkback import Talkback

            talkback = Talkback(self.settings, self.log, on_speaker_change=lambda: self.protocol.send_feature_flags_updated(ws))
            if await talkback.open() is None:
                return None
            self.protocol.talkback = talkback
            return talkback
        except Exception:
            self.log.exception("TALKBACK: not available")
            return None

    async def _probe_talkback(self, talkback, attempts: int = 12, interval: float = 5.0) -> None:
        """Ask go2rtc (in the background) whether the source has a talk-back track; a change of the
        speaker feature is sent to Protect as EventFeatureFlagsUpdated."""
        for _ in range(attempts):
            if await talkback.probe() is not None:
                return
            await asyncio.sleep(interval)

    async def _close_on_stop(self, ws, poll: float = 0.5) -> None:
        """Close the controller connection once stop_event is set (camera stopped), or once the
        camera's video source is gone: Protect then sees what it sees for a stopped camera."""
        while not self.stop_event.is_set() and not self._source_gone():
            await asyncio.sleep(poll)
        why = "camera stopped" if self.stop_event.is_set() else "camera not answering"
        self.log.info("WSS: %s; closing the controller connection", why)
        try:
            await ws.close(code=1000, reason="camera stopped")
        except Exception:
            pass

    async def _apply_persisted_video_settings(self, ws: WebSocketClientProtocol) -> None:
        payload = _get_setting(
            self.settings,
            [
                "videoSettings.raw",
                "lastReceived.ChangeVideoSettings",
            ],
            allow_empty=True,
        )
        if not isinstance(payload, dict):
            return
        video = payload.get("video")
        if not isinstance(video, dict) or not video:
            return
        self.log.info("WSS: applying persisted ChangeVideoSettings on connect")
        try:
            await self.driver.apply_video_settings(payload)
        except Exception as exc:
            self.log.error("apply_video_settings (persisted) failed: %s", exc)
