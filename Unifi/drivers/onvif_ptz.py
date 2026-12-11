"""Minimal ONVIF PTZ client (pan/tilt) for a real camera behind a simulated UniFi PTZ.

Only what Protect's PTZ controls need: continuous move + stop (arrows), absolute and relative
moves, position, and the camera's presets. Positions and velocities use ONVIF's generic spaces
(-1..1). Camera-neutral defaults: the standard ONVIF port 80; without a configured `path` the PTZ
service address comes from the camera's GetServices (device service at /onvif/device_service, then
/onvif/service); without a configured `profile` the first media profile with a PTZ configuration
(GetProfiles) is used. Settings that name port/path/profile (Driveway's Tapo C210: port 2020, profile
"profile_1") are used as given. Tested against a Tapo C210 (8 presets, no home, no zoom; MoveStatus
is always UNKNOWN, so callers track motion themselves).

Blocking (requests); call it from an executor in async code.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import os
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import requests

PTZ_NS = "http://www.onvif.org/ver20/ptz/wsdl"
GENERIC_POSITION = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionGenericSpace"
GENERIC_TRANSLATION = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/TranslationGenericSpace"
GENERIC_VELOCITY = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/VelocityGenericSpace"


class OnvifError(Exception):
    pass


def _clamp(v: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, float(v)))


def security_header(username: str, password: str, nonce: Optional[bytes] = None, created: Optional[str] = None) -> str:
    """WS-Security UsernameToken with PasswordDigest = b64(sha1(nonce + created + password))."""
    nonce = nonce if nonce is not None else os.urandom(16)
    created = created or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest()).decode()
    return (
        '<Security xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">'
        f"<UsernameToken><Username>{username}</Username>"
        '<Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">'
        f"{digest}</Password>"
        '<Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-soap-message-security-1.0#Base64Binary">'
        f"{base64.b64encode(nonce).decode()}</Nonce>"
        '<Created xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
        f"{created}</Created></UsernameToken></Security>"
    )


def envelope(body: str, username: str, password: str) -> str:
    return (
        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:tt="http://www.onvif.org/ver10/schema">'
        f"<s:Header>{security_header(username, password)}</s:Header>"
        f'<s:Body xmlns:t="{PTZ_NS}">{body}</s:Body></s:Envelope>'
    )


def parse_status(xml: str) -> Tuple[Optional[Tuple[float, float]], Optional[str]]:
    """((pan, tilt), pan/tilt move status) from a GetStatus response."""
    m = re.search(r'PanTilt[^>]*\bx="([^"]+)"[^>]*\by="([^"]+)"', xml)
    pos = (float(m.group(1)), float(m.group(2))) if m else None
    mv = re.search(r"<tt:MoveStatus>\s*<tt:PanTilt>([^<]*)</tt:PanTilt>", xml)
    return pos, (mv.group(1) if mv else None)


def parse_presets(xml: str) -> List[Dict[str, object]]:
    out = []
    for token, inner in re.findall(r'<tptz:Preset[^>]*\btoken="([^"]+)"[^>]*>(.*?)</tptz:Preset>', xml, re.S):
        name = re.search(r"<tt:Name>([^<]*)</tt:Name>", inner)
        pt = re.search(r'PanTilt[^>]*\bx="([^"]+)"[^>]*\by="([^"]+)"', inner)
        out.append({
            "token": token,
            "name": name.group(1) if name else token,
            "pan": float(pt.group(1)) if pt else None,
            "tilt": float(pt.group(2)) if pt else None,
        })
    return out


DEFAULT_PORT = 80  # ONVIF's standard HTTP port; cameras on another port name it in settings["ptz"]["port"]
DEVICE_PATHS = ("/onvif/device_service", "/onvif/service")


def pick_ptz_profile(profiles: List[Dict[str, object]]) -> Optional[str]:
    """The profile PTZ commands go to: the first one with a PTZ configuration, else the first one."""
    tokens = [p for p in profiles if p.get("token")]
    ptz = next((p for p in tokens if p.get("ptz")), None)
    chosen = ptz or (tokens[0] if tokens else None)
    return str(chosen["token"]) if chosen else None


@dataclass
class OnvifPtz:
    host: str
    username: str
    password: str
    port: int = DEFAULT_PORT
    profile: Optional[str] = None  # None: discovered from GetProfiles
    path: Optional[str] = None     # None: the PTZ service address from GetServices
    timeout: float = 5.0

    @classmethod
    def from_settings(cls, cfg: Dict[str, object]) -> "OnvifPtz":
        return cls(
            host=str(cfg["host"]), username=str(cfg["username"]), password=str(cfg["password"]),
            port=int(cfg.get("port") or DEFAULT_PORT),
            profile=str(cfg["profile"]) if cfg.get("profile") else None,
            path=str(cfg["path"]) if cfg.get("path") else None,
        )

    def discover(self, client: object = None) -> None:
        """Fill in path and profile from the camera (GetServices, GetProfiles: Get calls only)."""
        if self.path and self.profile:
            return
        from Unifi.drivers import onvif_settings as onv

        client = client or onv.SettingsClient(self.host, self.port, self.username, self.password, timeout=self.timeout)
        services: Dict[str, str] = {}
        last: Optional[Exception] = None
        for dev in ([self.path] if self.path else []) + [p for p in DEVICE_PATHS if p != self.path]:
            try:
                services = onv.parse_services(client.call(dev, onv.NS_DEVICE, "GetServices",
                                                          "<IncludeCapability>false</IncludeCapability>"))
            except Exception as exc:  # pylint: disable=broad-except
                last = exc
                continue
            services.setdefault(onv.NS_DEVICE, dev)
            break
        if not services:
            raise OnvifError(f"no ONVIF device service answered on port {self.port} ({last})")
        if not self.path:
            self.path = services.get(PTZ_NS) or services[onv.NS_DEVICE]
        if not self.profile:
            media2 = onv.NS_MEDIA2 in services and onv.NS_MEDIA not in services
            ns = onv.NS_MEDIA2 if media2 else onv.NS_MEDIA
            xml = client.call(services.get(ns) or services[onv.NS_DEVICE], ns, "GetProfiles",
                              "<Type>All</Type>" if media2 else "")
            self.profile = pick_ptz_profile(onv.parse_profiles(xml))
            if not self.profile:
                raise OnvifError("the camera reported no media profile for PTZ")

    def _call(self, body: str) -> str:
        if not (self.path and self.profile):
            self.discover()
        r = requests.post(
            f"http://{self.host}:{self.port}{self.path}",
            data=envelope(body, self.username, self.password),
            headers={"Content-Type": "application/soap+xml"},
            timeout=self.timeout,
        )
        if r.status_code != 200 or "Fault>" in r.text:
            reason = re.search(r"<(?:\w+:)?Text[^>]*>([^<]*)<", r.text)
            code = re.findall(r"<(?:\w+:)?Value>([^<]*)<", r.text)
            raise OnvifError(f"HTTP {r.status_code} {code[-1] if code else ''} {reason.group(1) if reason else ''}".strip())
        return r.text

    def _tok(self) -> str:
        return f"<t:ProfileToken>{self.profile}</t:ProfileToken>"

    def status(self) -> Tuple[Optional[Tuple[float, float]], Optional[str]]:
        return parse_status(self._call(f"<t:GetStatus>{self._tok()}</t:GetStatus>"))

    def continuous_move(self, pan_speed: float, tilt_speed: float) -> None:
        x, y = _clamp(pan_speed), _clamp(tilt_speed)
        self._call(
            f"<t:ContinuousMove>{self._tok()}<t:Velocity>"
            f'<tt:PanTilt x="{x}" y="{y}" space="{GENERIC_VELOCITY}"/></t:Velocity></t:ContinuousMove>'
        )

    def stop(self) -> None:
        self._call(f"<t:Stop>{self._tok()}<t:PanTilt>true</t:PanTilt><t:Zoom>false</t:Zoom></t:Stop>")

    def absolute_move(self, pan: float, tilt: float) -> None:
        x, y = _clamp(pan), _clamp(tilt)
        self._call(
            f"<t:AbsoluteMove>{self._tok()}<t:Position>"
            f'<tt:PanTilt x="{x}" y="{y}" space="{GENERIC_POSITION}"/></t:Position></t:AbsoluteMove>'
        )

    def relative_move(self, d_pan: float, d_tilt: float) -> None:
        x, y = _clamp(d_pan, -2, 2), _clamp(d_tilt, -2, 2)
        self._call(
            f"<t:RelativeMove>{self._tok()}<t:Translation>"
            f'<tt:PanTilt x="{x}" y="{y}" space="{GENERIC_TRANSLATION}"/></t:Translation></t:RelativeMove>'
        )

    def presets(self) -> List[Dict[str, object]]:
        return parse_presets(self._call(f"<t:GetPresets>{self._tok()}</t:GetPresets>"))

    def goto_preset(self, token: str) -> None:
        self._call(f"<t:GotoPreset>{self._tok()}<t:PresetToken>{token}</t:PresetToken></t:GotoPreset>")

    def set_preset(self, name: str, token: Optional[str] = None) -> str:
        tok = f"<t:PresetToken>{token}</t:PresetToken>" if token else ""
        xml = self._call(f"<t:SetPreset>{self._tok()}<t:PresetName>{name}</t:PresetName>{tok}</t:SetPreset>")
        m = re.search(r"<tptz:PresetToken>([^<]*)</tptz:PresetToken>", xml)
        return m.group(1) if m else (token or "")

    def remove_preset(self, token: str) -> None:
        self._call(f"<t:RemovePreset>{self._tok()}<t:PresetToken>{token}</t:PresetToken></t:RemovePreset>")
