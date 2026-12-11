"""Onboarding wizard (docs/roadmap.md Phase 3): a new camera goes from discovery to ready-to-adopt.

  discover()            ONVIF WS-Discovery on the LAN (the container is on the LAN via macvlan)
  OnvifProber.probe()   device info, media profiles, PTZ, imaging, audio in/out, events (read-only)
  ffprobe_summary()     RTSP-only cameras: ffprobe each stream
  make_plan()           profiles -> High/Medium/Low, emulated model, PTZ, Frigate, microphone
  go2rtc_streams()      the go2rtc sources for a plan (camera credentials are added here, server-side)
  order_channels()      after the streams run: High/Medium/Low by measured width (Protect names the
                        channels once, at adoption, by sorting widths)
  build_camera_settings() the camera settings file, written through the existing settings builder

Everything the probe and plan return is browser-safe: stream URIs carry no credentials.
The probe only reads (Get* requests); it never changes the camera.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import xml.etree.ElementTree as ET
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote, unquote, urlparse, urlunparse

CHANNEL_LABELS = ("High", "Medium", "Low")
STREAM_SUFFIXES = ("", "_sub", "_low")
VIDEO_CODECS = ("H264", "H265", "HEVC")
# Widths for channels the camera doesn't have, made by re-encoding its smallest stream.
DERIVED_WIDTHS = (1280, 640, 480, 320)
GO2RTC_RTSP = "rtsp://127.0.0.1:8554"

# Emulated models (Unifi/camera_data/camera_models.py codes). G4 Dome (Test Camera) and G4 PTZ (Driveway)
# are the models proven against Protect 7.3.74. AI-series models unlock Protect's AI features but
# defaulting to them is an open owner question (roadmap section 5), so they are offered, not chosen.
MODEL_PTZ = "UVC_G4_PTZ"
MODEL_FIXED = "UVC_G4_DOME"
MODEL_ALTERNATIVES = ("UVC_G4_BULLET", "UVC_G4_PTZ", "UVC_AI_DOME", "UVC_AI_BULLET", "UVC_AI_PRO", "UVC_AI_PTZ")

# Camera features for the hello: the same audio set as Driveway (Tapo C210). `speaker` starts False;
# at connect the Bridge declares it when the High stream's go2rtc source has a talk-back track
# (Unifi/drivers/talkback.py), e.g. a Tapo read through tapo://.
BASE_FEATURES = {
    "speaker": False,
    "audioCodecs": ["aac", "opus"],
    "opusSampleRates": [12000, 16000, 24000],
    "adjustableSpeakerVolume": False,
}

NS_DEVICE = "http://www.onvif.org/ver10/device/wsdl"
NS_MEDIA = "http://www.onvif.org/ver10/media/wsdl"
NS_PTZ = "http://www.onvif.org/ver20/ptz/wsdl"
NS_IMAGING = "http://www.onvif.org/ver20/imaging/wsdl"
NS_EVENTS = "http://www.onvif.org/ver10/events/wsdl"
NS_DEVICEIO = "http://www.onvif.org/ver10/deviceIO/wsdl"


# ---------------------------------------------------------------------------- small helpers
def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _int(value: Any) -> Optional[int]:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _num(value: Any) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return int(out) if out.is_integer() else out


def strip_credentials(url: str) -> str:
    """The URL without user:password (safe to show in the browser)."""
    try:
        u = urlparse(url)
    except ValueError:
        return url
    if not u.netloc or "@" not in u.netloc:
        return url
    return urlunparse(u._replace(netloc=u.netloc.rsplit("@", 1)[1]))


def with_credentials(url: str, username: str, password: str) -> str:
    """rtsp://host/path -> rtsp://user:pass@host/path (URL-quoted). Existing credentials are kept."""
    if not url or not username:
        return url
    u = urlparse(url)
    if "@" in u.netloc:
        return url
    creds = quote(username, safe="") + (":" + quote(password, safe="") if password else "")
    return urlunparse(u._replace(netloc=f"{creds}@{u.netloc}"))


def url_host(url: str) -> Optional[str]:
    """Host of a stream source (rtsp://, rtsps://, http(s)://, tapo://, onvif://...), lower-case."""
    if not isinstance(url, str) or "://" not in url:
        return None
    try:
        host = urlparse(url.split("#", 1)[0]).hostname
    except ValueError:
        return None
    return host.lower() if host else None


def split_host_port(value: str, default_port: int = 80) -> Tuple[str, int]:
    """'192.0.2.5', '192.0.2.5:2020' or 'http://192.0.2.5:2020/onvif/device_service' -> (host, port)."""
    value = (value or "").strip()
    if "://" in value:
        u = urlparse(value)
        return (u.hostname or "", u.port or default_port)
    if value.count(":") == 1:
        host, port = value.split(":", 1)
        return host, _int(port) or default_port
    return value, default_port


# ---------------------------------------------------------------------------- discovery
def parse_scopes(scopes: Iterable[str]) -> Dict[str, Any]:
    """ONVIF scopes -> {name, hardware, profiles}; e.g. .../name/C210, .../hardware/C210, .../Profile/T."""
    out: Dict[str, Any] = {"name": None, "hardware": None, "profiles": []}
    for scope in scopes or []:
        if not isinstance(scope, str):
            continue
        low = scope.lower()
        tail = unquote(scope.rstrip("/").rsplit("/", 1)[-1])
        if "/name/" in low and not out["name"]:
            out["name"] = tail
        elif "/hardware/" in low and not out["hardware"]:
            out["hardware"] = tail
        elif "/profile/" in low:
            head = scope.split("/Profile/", 1)[-1].split("/", 1)[0] if "/Profile/" in scope else tail
            if len(head) == 1 and head.upper() not in out["profiles"]:
                out["profiles"].append(head.upper())
    return out


def discovered_devices(raw: Iterable[Dict[str, Any]], in_use: Optional[Dict[str, List[str]]] = None) -> List[Dict[str, Any]]:
    """WS-Discovery answers -> one entry per camera, with what already uses it in the Bridge."""
    in_use = in_use or {}
    out: Dict[str, Dict[str, Any]] = {}
    for item in raw or []:
        xaddrs = [x for x in (item.get("xaddrs") or []) if isinstance(x, str) and x.startswith("http")]
        xaddr = next((x for x in xaddrs if url_host(x) == item.get("from")), xaddrs[0] if xaddrs else "")
        host, port = split_host_port(xaddr) if xaddr else (item.get("from") or "", 80)
        if not host:
            continue
        scopes = parse_scopes(item.get("scopes") or [])
        out[host] = {
            "host": host,
            "port": port,
            "address": host if port == 80 else f"{host}:{port}",
            "xaddr": xaddr,
            "name": scopes["name"],
            "hardware": scopes["hardware"],
            "profiles": scopes["profiles"],
            "inUse": sorted(in_use.get(host.lower(), [])),
        }
    return sorted(out.values(), key=lambda d: tuple(int(p) if p.isdigit() else 0 for p in d["host"].split(".")))


def discover(timeout: float = 4.0, in_use: Optional[Dict[str, List[str]]] = None,
             probe: Optional[Callable[[float], List[Dict[str, Any]]]] = None) -> List[Dict[str, Any]]:
    if probe is None:
        from Web.onvif_client import OnvifSoapClient

        probe = OnvifSoapClient.discover
    return discovered_devices(probe(timeout), in_use)


def stream_sources(go2rtc_config: Dict[str, Any]) -> Dict[str, List[str]]:
    """go2rtc config streams -> {name: [source urls]}."""
    out: Dict[str, List[str]] = {}
    for name, src in ((go2rtc_config or {}).get("streams") or {}).items():
        items = src if isinstance(src, list) else [src]
        out[str(name)] = [s for s in items if isinstance(s, str)]
    return out


def streams_by_host(go2rtc_config: Dict[str, Any]) -> Dict[str, List[str]]:
    """{camera host: [go2rtc stream names that read it]} (exec/ffmpeg sources have no host)."""
    out: Dict[str, List[str]] = {}
    for name, sources in stream_sources(go2rtc_config).items():
        for src in sources:
            host = url_host(src)
            if host and host not in ("127.0.0.1", "localhost"):
                out.setdefault(host, [])
                if name not in out[host]:
                    out[host].append(name)
    return out


def cameras_by_stream(settings_files: Iterable[Tuple[str, Dict[str, Any]]]) -> Dict[str, List[str]]:
    """{go2rtc stream name: [camera labels]} from camera settings files [(filename, data)]."""
    out: Dict[str, List[str]] = {}
    for filename, data in settings_files:
        label = data.get("name") or (data.get("device") or {}).get("name") or filename.replace("_Settings.json", "")
        for stream in (data.get("streams") or {}).values():
            name = (stream or {}).get("go2rtcChannel") if isinstance(stream, dict) else None
            if name:
                out.setdefault(name, [])
                if label not in out[name]:
                    out[name].append(label)
    return out


def hosts_in_use(go2rtc_config: Dict[str, Any], settings_files: List[Tuple[str, Dict[str, Any]]]) -> Dict[str, List[str]]:
    """{camera host: ["Driveway", "stream PTZ", ...]}: Bridge cameras and go2rtc streams using that host."""
    by_stream = cameras_by_stream(settings_files)
    out: Dict[str, List[str]] = {}
    for host, names in streams_by_host(go2rtc_config).items():
        for name in names:
            for label in by_stream.get(name, []) or [f"stream {name}"]:
                if label not in out.setdefault(host, []):
                    out[host].append(label)
    for filename, data in settings_files:
        ptz_host = str((data.get("ptz") or {}).get("host") or "").lower()
        if ptz_host:
            label = data.get("name") or filename.replace("_Settings.json", "")
            if label not in out.setdefault(ptz_host, []):
                out[ptz_host].append(label)
    return out


# ---------------------------------------------------------------------------- ONVIF probe (read-only)
def parse_media_profiles(xml: str) -> List[Dict[str, Any]]:
    """GetProfiles -> [{token, name, encoding, width, height, fps, bitrateKbps, govLength, h264Profile,
    videoSource, audio{encoding, sampleRate, bitrate}, ptz, audioOutput}]."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []
    out: List[Dict[str, Any]] = []
    for prof in root.iter():
        if _local(prof.tag) != "Profiles":
            continue
        children = {_local(c.tag): c for c in prof}
        entry: Dict[str, Any] = {
            "token": prof.attrib.get("token") or prof.attrib.get("Token") or "",
            "name": (children["Name"].text or "").strip() if "Name" in children else "",
            "encoding": None, "width": None, "height": None, "fps": None, "bitrateKbps": None,
            "govLength": None, "h264Profile": None, "videoSource": None, "audio": None,
            "ptz": "PTZConfiguration" in children,
            "audioOutput": "AudioOutputConfiguration" in children,
        }
        vsc = children.get("VideoSourceConfiguration")
        if vsc is not None:
            entry["videoSource"] = vsc.findtext("{*}SourceToken")
        ve = children.get("VideoEncoderConfiguration")
        if ve is not None:
            entry["encoding"] = (ve.findtext("{*}Encoding") or "").upper() or None
            entry["width"] = _int(ve.findtext("{*}Resolution/{*}Width"))
            entry["height"] = _int(ve.findtext("{*}Resolution/{*}Height"))
            entry["fps"] = _num(ve.findtext("{*}RateControl/{*}FrameRateLimit"))
            entry["bitrateKbps"] = _int(ve.findtext("{*}RateControl/{*}BitrateLimit"))
            entry["govLength"] = _int(ve.findtext("{*}H264/{*}GovLength") or ve.findtext("{*}H265/{*}GovLength"))
            entry["h264Profile"] = ve.findtext("{*}H264/{*}H264Profile")
        ae = children.get("AudioEncoderConfiguration")
        if ae is not None:
            entry["audio"] = {
                "encoding": ae.findtext("{*}Encoding"),
                "sampleRate": _int(ae.findtext("{*}SampleRate")),
                "bitrate": _int(ae.findtext("{*}Bitrate")),
            }
        out.append(entry)
    return out


def parse_services(xml: str) -> Dict[str, Dict[str, Any]]:
    """GetServices(IncludeCapability) -> {namespace: {xaddr, caps{attr: value}}}."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for svc in root.iter():
        if _local(svc.tag) != "Service":
            continue
        ns = svc.findtext("{*}Namespace") or ""
        caps: Dict[str, str] = {}
        cap = svc.find("{*}Capabilities")
        if cap is not None:
            for el in cap.iter():
                caps.update(el.attrib)
        out[ns] = {"xaddr": svc.findtext("{*}XAddr") or "", "caps": caps}
    return out


def parse_ptz_node(xml: str) -> Dict[str, Any]:
    """GetNodes -> the first node's abilities."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return {}
    node = next((e for e in root.iter() if _local(e.tag) == "PTZNode"), None)
    if node is None:
        return {}
    spaces = node.find("{*}SupportedPTZSpaces")
    names = [_local(s.tag) for s in spaces] if spaces is not None else []
    return {
        "token": node.attrib.get("token"),
        "absolute": any(n.startswith("AbsolutePanTilt") for n in names),
        "relative": any(n.startswith("RelativePanTilt") for n in names),
        "continuous": any(n.startswith("ContinuousPanTilt") for n in names),
        "zoom": any("Zoom" in n for n in names),
        "presets": _int(node.findtext("{*}MaximumNumberOfPresets")),
        "home": (node.findtext("{*}HomeSupported") or "").strip().lower() == "true",
    }


def parse_ptz_status(xml: str) -> Optional[Dict[str, float]]:
    """GetStatus -> {pan, tilt} or None."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return None
    pt = next((e for e in root.iter() if _local(e.tag) == "PanTilt"), None)
    if pt is None or "x" not in pt.attrib:
        return None
    return {"pan": float(pt.attrib["x"]), "tilt": float(pt.attrib.get("y", 0))}


def parse_imaging(xml: str) -> Dict[str, Any]:
    """GetImagingSettings -> {brightness, contrast, saturation, sharpness, irCut, wdr}."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return {}
    settings = next((e for e in root.iter() if _local(e.tag) == "ImagingSettings"), None)
    if settings is None:
        return {}
    out = {
        "brightness": _num(settings.findtext("{*}Brightness")),
        "contrast": _num(settings.findtext("{*}Contrast")),
        "saturation": _num(settings.findtext("{*}ColorSaturation")),
        "sharpness": _num(settings.findtext("{*}Sharpness")),
        "irCut": settings.findtext("{*}IrCutFilter"),
        "wdr": settings.findtext("{*}WideDynamicRange/{*}Mode"),
    }
    return {k: v for k, v in out.items() if v is not None}


def parse_event_topics(xml: str) -> List[str]:
    """GetEventProperties -> leaf topics, e.g. RuleEngine/CellMotionDetector/Motion."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []
    topic_set = next((e for e in root.iter() if _local(e.tag) == "TopicSet"), None)
    if topic_set is None:
        return []
    out: List[str] = []

    def walk(el: ET.Element, path: List[str]) -> None:
        for child in el:
            name = _local(child.tag)
            if name == "MessageDescription":
                continue
            here = path + [name]
            if any(_local(k) == "topic" and v == "true" for k, v in child.attrib.items()):
                out.append("/".join(here))
            walk(child, here)

    walk(topic_set, [])
    return out


def count_tokens(xml: str, element: str) -> int:
    """Elements named `element` that carry a token (an empty <AudioOutputs/> doesn't count)."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return 0
    return sum(1 for e in root.iter() if _local(e.tag) == element and (e.attrib.get("token") or len(e)))


def looks_like_tapo(info: Dict[str, Any], port: int) -> bool:
    text = " ".join(str(info.get(k) or "") for k in ("manufacturer", "model", "hardware", "name")).lower()
    return "tp-link" in text or "tapo" in text or (port == 2020 and bool(re.search(r"\bc\d{3}\b", text)))


class ProbeError(Exception):
    pass


class OnvifProber:
    """Read-only ONVIF probe. `client` is an OnvifSoapClient (or a fake with request(url, ns, op, inner))."""

    def __init__(self, client: Any, device_url: str):
        self.client = client
        self.device_url = device_url

    def _call(self, url: str, ns: str, op: str, inner: str = "") -> str:
        return self.client.request(url, ns, op, inner)

    def _try(self, url: str, ns: str, op: str, inner: str = "") -> Optional[str]:
        try:
            return self._call(url, ns, op, inner)
        except Exception:
            return None

    def probe(self) -> Dict[str, Any]:
        try:
            info_xml = self._call(self.device_url, NS_DEVICE, "GetDeviceInformation")
        except Exception as exc:
            text = str(exc)
            if any(t in text for t in ("401", "NotAuthorized", "400")):
                raise ProbeError("the camera refused the request (wrong username or password?)") from exc
            raise ProbeError(f"no ONVIF answer from {self.device_url}: {text}") from exc
        info = {}
        try:
            root = ET.fromstring(info_xml)
            for key, tag in (("manufacturer", "Manufacturer"), ("model", "Model"), ("firmware", "FirmwareVersion"),
                             ("hardware", "HardwareId")):
                info[key] = next((e.text for e in root.iter() if _local(e.tag) == tag and e.text), None)
        except ET.ParseError:
            pass

        services = parse_services(self._try(self.device_url, NS_DEVICE, "GetServices", "<IncludeCapability>true</IncludeCapability>") or "")
        xaddr = lambda ns: (services.get(ns) or {}).get("xaddr") or self.device_url  # noqa: E731
        media_url = xaddr(NS_MEDIA)

        profiles_xml = self._try(media_url, NS_MEDIA, "GetProfiles")
        if profiles_xml is None:
            raise ProbeError("the camera answered but returned no media profiles")
        profiles = parse_media_profiles(profiles_xml)
        for prof in profiles:
            prof["uri"] = None
            if prof.get("encoding") not in VIDEO_CODECS or not prof.get("token"):
                continue
            uri_xml = self._try(media_url, NS_MEDIA, "GetStreamUri",
                                "<StreamSetup><Stream xmlns=\"http://www.onvif.org/ver10/schema\">RTP-Unicast</Stream>"
                                "<Transport xmlns=\"http://www.onvif.org/ver10/schema\"><Protocol>RTSP</Protocol></Transport>"
                                f"</StreamSetup><ProfileToken>{prof['token']}</ProfileToken>")
            uri = None
            if uri_xml:
                try:
                    uri = next((e.text.strip() for e in ET.fromstring(uri_xml).iter() if _local(e.tag) == "Uri" and e.text), None)
                except ET.ParseError:
                    uri = None
            prof["uri"] = strip_credentials(uri) if uri else None

        # PTZ: the service, a profile with a PTZ configuration, a node, and a readable position.
        ptz: Dict[str, Any] = {"supported": False, "works": False}
        ptz_profile = next((p for p in profiles if p.get("ptz")), None)
        if NS_PTZ in services or ptz_profile:
            ptz_url = xaddr(NS_PTZ)
            node = parse_ptz_node(self._try(ptz_url, NS_PTZ, "GetNodes") or "")
            ptz.update({"supported": bool(node or ptz_profile), "node": node or None})
            if ptz_profile:
                status = parse_ptz_status(self._try(ptz_url, NS_PTZ, "GetStatus",
                                                    f"<ProfileToken>{ptz_profile['token']}</ProfileToken>") or "")
                u = urlparse(ptz_url)
                ptz.update({
                    "works": status is not None,
                    "position": status,
                    "profile": ptz_profile["token"],
                    "path": u.path or "/onvif/device_service",
                    "port": u.port or (443 if u.scheme == "https" else 80),
                })
            if not ptz["works"]:
                ptz["reason"] = "no PTZ profile" if not ptz_profile else "the camera did not report a PTZ position"

        # Imaging (read only now; Protect brightness/contrast/IR -> ONVIF imaging is roadmap Phase 4).
        imaging: Dict[str, Any] = {"supported": NS_IMAGING in services}
        source = next((p.get("videoSource") for p in profiles if p.get("videoSource")), None)
        if imaging["supported"] and source:
            imaging["settings"] = parse_imaging(self._try(xaddr(NS_IMAGING), NS_IMAGING, "GetImagingSettings",
                                                          f"<VideoSourceToken>{source}</VideoSourceToken>") or "")

        audio_prof = next((p for p in profiles if p.get("audio")), None)
        audio_in = {"supported": bool(audio_prof), **((audio_prof or {}).get("audio") or {})}

        # Audio out: ONVIF audio outputs with a configuration (needed for a back-channel, Profile T).
        outputs = count_tokens(self._try(media_url, NS_MEDIA, "GetAudioOutputs") or "", "AudioOutputs")
        output_cfgs = count_tokens(self._try(media_url, NS_MEDIA, "GetAudioOutputConfigurations") or "", "Configurations")
        deviceio_outputs = _int((services.get(NS_DEVICEIO) or {}).get("caps", {}).get("AudioOutputs"))
        audio_out = {
            "supported": bool(outputs and output_cfgs) or any(p.get("audioOutput") for p in profiles),
            "outputs": outputs,
            "configurations": output_cfgs,
            "deviceIoOutputs": deviceio_outputs,
        }
        audio_out["backchannel"] = audio_out["supported"]

        events: Dict[str, Any] = {"supported": NS_EVENTS in services, "topics": []}
        if events["supported"]:
            events["topics"] = parse_event_topics(self._try(xaddr(NS_EVENTS), NS_EVENTS, "GetEventProperties") or "")

        return {
            "kind": "onvif",
            "device": info,
            "services": sorted(ns.rsplit("/", 2)[-2] for ns in services),
            "profiles": profiles,
            "ptz": ptz,
            "imaging": imaging,
            "audioIn": audio_in,
            "audioOut": audio_out,
            "events": events,
        }


def probe_onvif(address: str, username: str, password: str, timeout: float = 6.0,
                client_factory: Optional[Callable[..., Any]] = None) -> Dict[str, Any]:
    """Probe an ONVIF camera at 'host', 'host:port' or its device-service URL."""
    host, port = split_host_port(address)
    if not host:
        raise ProbeError("no camera address")
    if client_factory is None:
        from Web.onvif_client import OnvifSoapClient

        client_factory = OnvifSoapClient
    https = address.strip().lower().startswith("https://")
    client = client_factory(host=host, port=port, username=username, password=password, timeout=timeout, https=https)
    path = urlparse(address).path if "://" in address else ""
    device_url = client.endpoint(path or "/onvif/device_service")
    result = OnvifProber(client, device_url).probe()
    result["host"], result["port"] = host, port
    result["device"]["tapo"] = looks_like_tapo(result["device"], port)
    return result


# ---------------------------------------------------------------------------- RTSP-only cameras
def ffprobe_summary(url: str, timeout: float = 15.0, runner: Callable[..., Any] = subprocess.run) -> Dict[str, Any]:
    """ffprobe one stream URL -> flight_check.summarize_probe() summary. Never requests a back-channel
    (ffprobe sends no ONVIF 'Require: backchannel'); go2rtc RTSP URLs are read as ?video&audio."""
    from Web.flight_check import summarize_probe

    cmd = ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-print_format", "json"]
    if url.lower().startswith(("rtsp://", "rtsps://")):
        cmd += ["-rtsp_transport", "tcp"]
    cmd.append(url)
    try:
        res = runner(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise ProbeError(f"no answer within {int(timeout)} s") from exc
    if getattr(res, "returncode", 1) != 0:
        msg = (getattr(res, "stderr", "") or "").strip().splitlines()
        raise ProbeError(strip_credentials(msg[-1]) if msg else "ffprobe failed")
    try:
        return summarize_probe(json.loads(res.stdout or "{}"))
    except json.JSONDecodeError as exc:
        raise ProbeError("ffprobe returned no stream information") from exc


def profile_from_summary(token: str, url: str, summary: Optional[Dict[str, Any]], error: Optional[str] = None) -> Dict[str, Any]:
    """A probed stream URL in the same shape as an ONVIF profile."""
    video = (summary or {}).get("video") or {}
    audio = (summary or {}).get("audio") or {}
    fps = (video.get("avg_frame_rate") or {}).get("value") or (video.get("r_frame_rate") or {}).get("value")
    codec = (video.get("codec") or "").upper() or None
    return {
        "token": token,
        "name": strip_credentials(url),
        "encoding": "H264" if codec == "H264" else ("H265" if codec in ("HEVC", "H265") else codec),
        "width": video.get("width"),
        "height": video.get("height"),
        "fps": fps,
        "bitrateKbps": round(video["bitrate"] / 1000) if video.get("bitrate") else None,
        "audio": {"encoding": audio.get("codec"), "sampleRate": _int(audio.get("sample_rate"))} if audio else None,
        "uri": strip_credentials(url),
        "error": error,
    }


def probe_urls(urls: List[str], prober: Callable[[str], Dict[str, Any]] = ffprobe_summary) -> Dict[str, Any]:
    """Probe stream URLs given by hand. tapo:// and other go2rtc-only sources can't be read without
    go2rtc; they are measured after their go2rtc streams are created."""
    profiles = []
    for idx, url in enumerate(u.strip() for u in urls if u and u.strip()):
        token = f"url{idx}"
        scheme = url.split("://", 1)[0].lower() if "://" in url else ""
        if scheme not in ("rtsp", "rtsps", "http", "https", "rtmp"):
            profiles.append({**profile_from_summary(token, url, None), "encoding": None,
                             "note": "measured after the go2rtc stream is created"})
            continue
        try:
            profiles.append(profile_from_summary(token, url, prober(url)))
        except ProbeError as exc:
            profiles.append(profile_from_summary(token, url, None, error=str(exc)))
    if profiles and all(p.get("error") for p in profiles):
        raise ProbeError("; ".join(f"{p['uri']}: {p['error']}" for p in profiles))
    host = next((url_host(u) for u in urls if url_host(u)), None)
    return {
        "kind": "urls",
        "host": host,
        "device": {"tapo": any(u.strip().lower().startswith("tapo://") for u in urls)},
        "profiles": profiles,
        "ptz": {"supported": False, "works": False, "reason": "no ONVIF"},
        "imaging": {"supported": False},
        "audioIn": {"supported": any(p.get("audio") for p in profiles)},
        "audioOut": {"supported": False, "backchannel": False},
        "events": {"supported": False, "topics": []},
    }


# ---------------------------------------------------------------------------- plan
def usable_profiles(profiles: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Profiles that can feed Protect: H.264/H.265 video with a stream URI (JPEG profiles don't)."""
    return [p for p in profiles or [] if not p.get("error") and p.get("uri")
            and (p.get("encoding") in VIDEO_CODECS or p.get("encoding") is None)]


def pick_channels(profiles: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Up to three profiles with distinct sizes, largest first (High, Medium, Low). Profiles of
    unknown size (tapo:// typed by hand) keep their order after the measured ones."""
    known = [p for p in profiles if p.get("width") and p.get("height")]
    unknown = [p for p in profiles if not (p.get("width") and p.get("height"))]
    known.sort(key=lambda p: (p["width"] * p["height"], p.get("fps") or 0), reverse=True)
    picked: List[Dict[str, Any]] = []
    sizes = set()
    for p in known:
        size = (p["width"], p["height"])
        if size in sizes:
            continue
        sizes.add(size)
        picked.append(p)
    return (picked + unknown)[:3]


def even(value: float) -> int:
    return max(2, int(round(value / 2.0)) * 2)


def derived_sizes(width: Optional[int], height: Optional[int], have: int) -> List[Tuple[int, int]]:
    """Sizes for the channels the camera lacks: below the smallest stream (width x height), same
    aspect ratio, so High/Medium/Low stay distinct."""
    if not width or not height or have >= 3:
        return []
    out: List[Tuple[int, int]] = []
    for w in DERIVED_WIDTHS:
        if len(out) >= 3 - have:
            break
        if w < width and (not out or w < out[-1][0]):
            out.append((w, even(w * height / width)))
    return out


def choose_model(ptz_works: bool) -> Dict[str, Any]:
    if ptz_works:
        return {"model": MODEL_PTZ, "reason": "the camera pans and tilts over ONVIF (G4 PTZ is the model proven for this)"}
    return {"model": MODEL_FIXED, "reason": "a fixed camera (G4 Dome is the model proven for this)"}


def _source_key(url: str) -> Tuple[Optional[str], str]:
    """(host, path?query) of a stream source without credentials or go2rtc #options."""
    u = urlparse(url.split("#", 1)[0])
    return (u.hostname.lower() if u.hostname else None, u.path.rstrip("/") + ("?" + u.query if u.query else ""))


def match_existing(sources: Dict[str, List[str]], profiles: List[Dict[str, Any]]) -> Dict[str, Optional[str]]:
    """{go2rtc stream name: profile token or None} for streams that already read this camera:
    rtsp:// by host + path, onvif://...?subtype=<token>, tapo://...?subtype=N (N-th video profile)."""
    video = [p for p in profiles if p.get("uri")]
    by_key = {_source_key(p["uri"]): p["token"] for p in video}
    out: Dict[str, Optional[str]] = {}
    for name, urls in sources.items():
        token = None
        for url in urls:
            scheme = url.split("://", 1)[0].lower()
            query = dict(q.split("=", 1) for q in urlparse(url.split("#", 1)[0]).query.split("&") if "=" in q)
            if scheme in ("rtsp", "rtsps"):
                token = by_key.get(_source_key(url))
            elif scheme == "onvif":
                token = query.get("subtype") if any(p["token"] == query.get("subtype") for p in video) else None
            elif scheme == "tapo":
                idx = _int(query.get("subtype", "0"))
                token = video[idx]["token"] if idx is not None and 0 <= idx < len(video) else None
            if token:
                break
        out[name] = token
    return out


def make_plan(probe: Dict[str, Any], existing: Optional[Dict[str, Optional[str]]] = None) -> Dict[str, Any]:
    """What the wizard proposes; the user can change every part of it before creating the camera.

    existing: {go2rtc stream already reading this camera: matching profile token or None}. Reusing
    them opens no extra camera session (some cameras, e.g. Tapo, allow only a few)."""
    existing = existing or {}
    channels = pick_channels(usable_profiles(probe.get("profiles") or []))
    smallest = channels[-1] if channels else {}
    derive = derived_sizes(smallest.get("width"), smallest.get("height"), len(channels))
    reuse = {token: name for name, token in existing.items() if token}
    picks = [f"e:{reuse[c['token']]}" if c["token"] in reuse else f"p:{c['token']}" for c in channels]
    if not picks and existing:
        picks = [f"e:{name}" for name in list(existing)[:3]]
    ptz = probe.get("ptz") or {}
    warnings: List[str] = []
    if not picks:
        warnings.append("No H.264/H.265 stream found.")
    elif len(picks) < 3 and not derive and all(c.get("width") for c in channels):
        warnings.append("Fewer than three stream sizes; Protect's Auto quality needs High, Medium and Low to differ.")
    for c in channels:
        label = c.get("name") or c["token"]
        if c.get("encoding") == "H265":
            warnings.append(f"{label} is H.265; Protect's web live view may need H.264.")
        if c.get("govLength") and c.get("fps") and c["govLength"] / c["fps"] > 2:
            warnings.append(f"{label}: keyframe every {c['govLength'] / c['fps']:.1f} s "
                            "(1 s is best; the stream normaliser comes in Phase 4).")
    model = choose_model(bool(ptz.get("works")))
    return {
        "channels": picks,
        "derive": [{"width": w, "height": h, "fps": smallest.get("fps")} for w, h in derive],
        "existing": [{"name": n, "profile": t} for n, t in existing.items()],
        "model": model["model"],
        "modelReason": model["reason"],
        "modelAlternatives": list(MODEL_ALTERNATIVES),
        "ptz": bool(ptz.get("works")),
        "frigate": bool(picks),
        "mic": bool((probe.get("audioIn") or {}).get("supported")),
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------- go2rtc streams
def clean_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", (name or "").strip()).strip("_")


def derived_source(from_stream: str, width: int, height: int, fps: Optional[float] = None) -> str:
    """go2rtc exec source re-encoding another go2rtc stream to a smaller size with 1 s keyframes.
    It reads go2rtc's own RTSP (?video&audio: no back-channel track), so the camera sees no extra
    session. exec (not ffmpeg:#raw) because go2rtc's ffmpeg h264 template fixes -g 50."""
    gop = max(1, int(round(fps or 15)))
    return (f"exec:ffmpeg -hide_banner -loglevel error -rtsp_transport tcp -i {GO2RTC_RTSP}/{from_stream}?video&audio "
            f"-c:v libx264 -preset superfast -tune zerolatency -g {gop} -keyint_min {gop} -sc_threshold 0 -bf 0 "
            f"-pix_fmt yuv420p -vf scale={width}:{height} -c:a copy -f rtsp {{output}}")


def tapo_source(host: str, cloud_password: str, subtype: int) -> str:
    """go2rtc tapo:// source (video, audio and the speaker's talk-back track). go2rtc takes the
    Tapo app (cloud) password as an upper-case SHA-256, the form Driveway's streams use."""
    digest = hashlib.sha256(cloud_password.encode("utf-8")).hexdigest().upper()
    return f"tapo://admin:{digest}@{host}?subtype={int(subtype)}"


def go2rtc_streams(base: str, channels: List[Dict[str, Any]], derive: List[Dict[str, Any]],
                   username: str = "", password: str = "", tapo_password: str = "") -> List[Dict[str, Any]]:
    """[{name, src or None (existing stream), role}] for the camera's channels.

    channels: High->Low, each {"existing": name} or {"uri": url, "tapo": subtype?} (credentials are
    added here; with tapo_password and a subtype the stream reads the Tapo through tapo://).
    derive: [{width, height, fps}] made from the last channel."""
    base = clean_name(base)
    if not base:
        raise ValueError("give the camera a name")
    out: List[Dict[str, Any]] = []
    for ch in channels[:3]:
        idx = len(out)
        if ch.get("existing"):
            out.append({"name": str(ch["existing"]), "src": None, "role": CHANNEL_LABELS[idx]})
            continue
        uri = str(ch.get("uri") or "").strip()
        if not uri:
            continue
        if tapo_password and ch.get("tapo") is not None and url_host(uri):
            src = tapo_source(url_host(uri), tapo_password, int(ch["tapo"]))
        elif uri.lower().startswith(("rtsp://", "rtsps://")):
            src = with_credentials(uri, username, password)
        else:
            src = uri
        out.append({"name": base + STREAM_SUFFIXES[idx], "src": src, "role": CHANNEL_LABELS[idx]})
    if not out:
        raise ValueError("choose at least one stream")
    for d in derive or []:
        if len(out) >= 3:
            break
        idx = len(out)
        out.append({"name": base + STREAM_SUFFIXES[idx],
                    "src": derived_source(out[-1]["name"], int(d["width"]), int(d["height"]), d.get("fps")),
                    "role": CHANNEL_LABELS[idx], "derived": True})
    return out


def merge_streams(config: Dict[str, Any], new: Dict[str, str]) -> Dict[str, Any]:
    """go2rtc config with `new` streams added. A name already used for another source is refused;
    the same name with the same source is fine (re-running the wizard)."""
    data = dict(config or {})
    current = dict(data.get("streams") or {})
    clash = sorted(n for n, src in new.items() if n in current and current[n] not in (src, [src]))
    if clash:
        raise ValueError(f"stream name already used: {', '.join(clash)}")
    current.update({n: src for n, src in new.items() if n not in current})
    data["streams"] = current
    return data


# ---------------------------------------------------------------------------- settings
def stream_entry(name: str, summary: Optional[Dict[str, Any]], go2rtc_api: str = "http://127.0.0.1:1984") -> Dict[str, Any]:
    """settings["streams"]["streamN"] for a go2rtc stream from its flight-check summary."""
    summary = summary or {}
    video = summary.get("video") or {}
    audio = summary.get("audio") or {}
    return {
        "codec": video.get("codec"),
        "profile": video.get("profile"),
        "level": video.get("level"),
        "pixFmt": video.get("pix_fmt"),
        "width": video.get("width"),
        "height": video.get("height"),
        "fps": (video.get("r_frame_rate") or {}).get("value"),
        "avgFps": (video.get("avg_frame_rate") or {}).get("value"),
        "bitrate": video.get("bitrate"),
        "container": summary.get("container"),
        "go2rtcChannel": name,
        "streamUrl": f"{go2rtc_api}/api/stream.flv?src={name}",
        "audioCodec": audio.get("codec"),
        "audioSampleRate": audio.get("sample_rate"),
        "audioChannels": audio.get("channels"),
    }


def order_channels(streams: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """[{name, summary}] -> three channels High, Medium, Low sorted by measured width (Protect sorts
    widths at adoption), plus warnings. Missing channels repeat the smallest stream."""
    measured = [s for s in streams if ((s.get("summary") or {}).get("video") or {}).get("width")]
    unmeasured = [s for s in streams if s not in measured]
    ordered = sorted(measured, key=lambda s: s["summary"]["video"]["width"], reverse=True) + unmeasured
    warnings: List[str] = []
    if unmeasured:
        warnings.append("No picture from " + ", ".join(s["name"] for s in unmeasured) + " yet; its size is unknown.")
    widths = [s["summary"]["video"]["width"] for s in measured]
    if len(set(widths)) < len(widths):
        warnings.append("Two channels have the same width; Protect's Auto quality needs distinct sizes.")
    if not ordered:
        raise ValueError("no streams")
    while len(ordered) < 3:
        ordered.append(ordered[-1])
        warnings.append(f"{CHANNEL_LABELS[len(ordered) - 1]} repeats {ordered[-1]['name']}.")
    return ordered[:3], warnings


def camera_features(mic: bool) -> Dict[str, Any]:
    return {"mic": bool(mic), **json.loads(json.dumps(BASE_FEATURES))}


def ptz_block(ptz: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """settings["ptz"] for the ONVIF PTZ backend (Unifi/drivers/onvif_ptz.py). The pan/tilt signs and
    field of view default to the Tapo C210's calibration (Unifi/drivers/ptz_controller.py)."""
    if not ptz or not ptz.get("host") or not ptz.get("profile"):
        return None
    return {
        "backend": "onvif",
        "host": str(ptz["host"]),
        "port": int(ptz.get("port") or 80),
        "path": str(ptz.get("path") or "/onvif/device_service"),
        "profile": str(ptz["profile"]),
        "username": str(ptz.get("username") or ""),
        "password": str(ptz.get("password") or ""),
    }


def build_camera_settings(model: str, mac: str, firmware: str, channels: List[Dict[str, Any]], name: str = "",
                          mic: bool = False, frigate: bool = False, ptz: Optional[Dict[str, Any]] = None,
                          host: str = "") -> Dict[str, Any]:
    """A camera settings file for the Bridge (same builder as /api/unifi/settings/generate)."""
    from Unifi.camera_data.camera_settings import CameraSettings

    streams = {f"stream{i}": stream_entry(c["name"], c.get("summary")) for i, c in enumerate(channels)}
    settings = CameraSettings.build_settings(market_name=model, mac=mac, host=host, firmware_version=firmware,
                                             streams=streams, features=camera_features(mic))
    if name:
        settings["name"] = name
    settings["frigate"] = {"enabled": bool(frigate)}
    block = ptz_block(ptz)
    if block:
        settings["ptz"] = block
    return settings


def settings_filename(mac: str) -> str:
    return f"{re.sub(r'[^0-9A-Fa-f]', '', mac).upper()}_Settings.json"
