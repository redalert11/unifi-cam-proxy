"""Protect image/stream settings -> ONVIF (Unifi/drivers/onvif_settings.py, docs/onvif-settings.md).

The fake camera below answers like the Tapo C210 behind Driveway (read-only probe 2026-11-29: Media
ver10 only, profiles profile_1 2304x1296 / profile_2 1280x720 / profile_3 JPEG, bitrate 256-2048 and
64-512 kbit/s, fps 15 and GovLength 25 fixed, Imaging Brightness/ColorSaturation/Contrast/Sharpness
0..100 and nothing else). A second variant has wide ranges, IR cut and WDR.
"""
import asyncio
import json
import logging
import re
import threading
import time

import pytest

from Unifi.drivers import onvif_settings as m
from Unifi.drivers.onvif_settings import (
    NS_DEVICE, NS_IMAGING, NS_MEDIA, OnvifSettingsApplier, OnvifSettingsBackend, OnvifSettingsError,
    SettingsClient, encoder_report, encoder_targets, imaging_targets, ir_cut_mode, isp_changes, map_channels,
    overlay_video_reply, parse_encoder_options, parse_imaging_options, scale_from_onvif, scale_to_onvif,
    video_changes, wdr_target,
)

LOG = logging.getLogger("test.onvif_settings")
TAPO_IMAGING_OPTIONS = {k: (0.0, 100.0) for k in ("Brightness", "ColorSaturation", "Contrast", "Sharpness")}
TAPO_MAIN_OPTIONS = {"bitrate_range": (256.0, 2048.0), "fps_range": (15.0, 15.0), "gov_range": (25.0, 25.0)}


class DotSettings(dict):
    """Like CameraSettings: dotted get/update on nested dicts."""

    def get(self, key, default=None):
        node = self
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def update(self, updates):  # noqa: D401 - dict API
        for key, value in updates.items():
            node = self
            parts = key.split(".")
            for p in parts[:-1]:
                node = node.setdefault(p, {})
            node[parts[-1]] = value


# --------------------------------------------------------------------------- fake camera
def _resp(body):
    return ('<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
            'xmlns:tt="http://www.onvif.org/ver10/schema" xmlns:tds="http://www.onvif.org/ver10/device/wsdl" '
            'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" xmlns:timg="http://www.onvif.org/ver20/imaging/wsdl">'
            f"<s:Body>{body}</s:Body></s:Envelope>")


class FakeCamera:
    def __init__(self, wide=False, imaging=True, reject_set=False, delay=0.0):
        self.calls = []
        self.sets = []
        self.imaging = imaging
        self.reject_set = reject_set
        self.delay = delay
        self.img = {"Brightness": 50, "ColorSaturation": 50, "Contrast": 50, "Sharpness": 50}
        if wide:
            self.img.update({"IrCutFilter": "AUTO", "WDR": ("OFF", 50)})
        self.wide = wide
        self.enc = {
            "main": {"w": 2304, "h": 1296, "fps": 15, "br": 1228, "gov": 25, "prof": "profile_1"},
            "minor": {"w": 1280, "h": 720, "fps": 15, "br": 512, "gov": 25, "prof": "profile_2"},
        }

    # ONVIF answers
    def call(self, path, ns, op, inner=""):
        if self.delay:
            time.sleep(self.delay)
        self.calls.append(op)
        if op == "GetServices":
            svcs = [(NS_DEVICE, "/onvif/service"), (NS_MEDIA, "/onvif/service")]
            if self.imaging:
                svcs.append((NS_IMAGING, "/onvif/service"))
            return _resp("<tds:GetServicesResponse>" + "".join(
                f"<tds:Service><tds:Namespace>{n}</tds:Namespace><tds:XAddr>http://192.0.2.50:2020{p}</tds:XAddr></tds:Service>"
                for n, p in svcs) + "</tds:GetServicesResponse>")
        if op == "GetProfiles":
            prof = "".join(
                f'<trt:Profiles fixed="true" token="{e["prof"]}"><tt:Name>{tok}</tt:Name>'
                '<tt:VideoSourceConfiguration token="vsconf"><tt:Name>VSC</tt:Name><tt:SourceToken>raw_vs1</tt:SourceToken></tt:VideoSourceConfiguration>'
                f'<tt:VideoEncoderConfiguration token="{tok}"><tt:Name>{tok}</tt:Name><tt:Encoding>H264</tt:Encoding>'
                f'<tt:Resolution><tt:Width>{e["w"]}</tt:Width><tt:Height>{e["h"]}</tt:Height></tt:Resolution></tt:VideoEncoderConfiguration>'
                "</trt:Profiles>" for tok, e in self.enc.items())
            prof += ('<trt:Profiles fixed="true" token="profile_3"><tt:VideoEncoderConfiguration token="jpeg"><tt:Encoding>JPEG</tt:Encoding>'
                     '<tt:Resolution><tt:Width>640</tt:Width><tt:Height>360</tt:Height></tt:Resolution></tt:VideoEncoderConfiguration></trt:Profiles>')
            return _resp(f"<trt:GetProfilesResponse>{prof}</trt:GetProfilesResponse>")
        if op == "GetOptions":
            assert "<VideoSourceToken>raw_vs1</VideoSourceToken>" in inner
            body = "".join(f"<tt:{k}><tt:Min>0</tt:Min><tt:Max>100</tt:Max></tt:{k}>" for k in ("Brightness", "ColorSaturation", "Contrast"))
            if self.wide:
                body += "<tt:IrCutFilterModes>ON</tt:IrCutFilterModes><tt:IrCutFilterModes>OFF</tt:IrCutFilterModes><tt:IrCutFilterModes>AUTO</tt:IrCutFilterModes>"
            body += "<tt:Sharpness><tt:Min>0</tt:Min><tt:Max>100</tt:Max></tt:Sharpness>"
            if self.wide:
                body += "<tt:WideDynamicRange><tt:Mode>OFF</tt:Mode><tt:Mode>ON</tt:Mode><tt:Level><tt:Min>0</tt:Min><tt:Max>100</tt:Max></tt:Level></tt:WideDynamicRange>"
            return _resp(f"<timg:GetOptionsResponse><timg:ImagingOptions>{body}</timg:ImagingOptions></timg:GetOptionsResponse>")
        if op == "GetImagingSettings":
            body = "".join(f"<tt:{k}>{self.img[k]}</tt:{k}>" for k in ("Brightness", "ColorSaturation", "Contrast"))
            if "IrCutFilter" in self.img:
                body += f"<tt:IrCutFilter>{self.img['IrCutFilter']}</tt:IrCutFilter>"
            body += f"<tt:Sharpness>{self.img['Sharpness']}</tt:Sharpness>"
            if "WDR" in self.img:
                body += f"<tt:WideDynamicRange><tt:Mode>{self.img['WDR'][0]}</tt:Mode><tt:Level>{self.img['WDR'][1]}</tt:Level></tt:WideDynamicRange>"
            return _resp(f"<timg:GetImagingSettingsResponse><timg:ImagingSettings>{body}</timg:ImagingSettings></timg:GetImagingSettingsResponse>")
        if op == "SetImagingSettings":
            self.sets.append((op, inner))
            if self.reject_set:
                raise OnvifSettingsError("SetImagingSettings: HTTP 400 Settings Invalid")
            for k in ("Brightness", "ColorSaturation", "Contrast", "Sharpness", "IrCutFilter"):
                mt = re.search(rf"<tt:{k}>([^<]+)</tt:{k}>", inner)
                if mt:
                    self.img[k] = mt.group(1) if k == "IrCutFilter" else float(mt.group(1))
            mt = re.search(r"<tt:WideDynamicRange><tt:Mode>(\w+)</tt:Mode>(?:<tt:Level>([^<]+)</tt:Level>)?", inner)
            if mt:
                self.img["WDR"] = (mt.group(1), float(mt.group(2)) if mt.group(2) else self.img["WDR"][1])
            return _resp("<timg:SetImagingSettingsResponse/>")
        if op == "GetVideoEncoderConfiguration":
            tok = re.search(r"<ConfigurationToken>(\w+)</ConfigurationToken>", inner).group(1)
            e = self.enc[tok]
            return _resp(
                f'<trt:GetVideoEncoderConfigurationResponse><trt:Configuration token="{tok}"><tt:Name>{tok}</tt:Name>'
                f'<tt:UseCount>1</tt:UseCount><tt:Encoding>H264</tt:Encoding><tt:Resolution><tt:Width>{e["w"]}</tt:Width>'
                f'<tt:Height>{e["h"]}</tt:Height></tt:Resolution><tt:Quality>5</tt:Quality><tt:RateControl>'
                f'<tt:FrameRateLimit>{e["fps"]}</tt:FrameRateLimit><tt:EncodingInterval>1</tt:EncodingInterval>'
                f'<tt:BitrateLimit>{e["br"]}</tt:BitrateLimit></tt:RateControl><tt:H264><tt:GovLength>{e["gov"]}</tt:GovLength>'
                '<tt:H264Profile>Main</tt:H264Profile></tt:H264><tt:Multicast><tt:Address><tt:Type>IPv4</tt:Type>'
                '<tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address><tt:Port>0</tt:Port><tt:TTL>0</tt:TTL>'
                '<tt:AutoStart>false</tt:AutoStart></tt:Multicast><tt:SessionTimeout>PT0H1M5S</tt:SessionTimeout>'
                "</trt:Configuration></trt:GetVideoEncoderConfigurationResponse>")
        if op == "GetVideoEncoderConfigurationOptions":
            tok = re.search(r"<ConfigurationToken>(\w+)</ConfigurationToken>", inner).group(1)
            br = (256, 2048) if tok == "main" else (64, 512)
            fps, gov = ((1, 30), (1, 150)) if self.wide else ((15, 15), (25, 25))
            h264 = (f"<tt:GovLengthRange><tt:Min>{gov[0]}</tt:Min><tt:Max>{gov[1]}</tt:Max></tt:GovLengthRange>"
                    f"<tt:FrameRateRange><tt:Min>{fps[0]}</tt:Min><tt:Max>{fps[1]}</tt:Max></tt:FrameRateRange>")
            return _resp(
                "<trt:GetVideoEncoderConfigurationOptionsResponse><trt:Options><tt:QualityRange><tt:Min>1</tt:Min><tt:Max>5</tt:Max></tt:QualityRange>"
                f"<tt:H264>{h264}</tt:H264><tt:Extension><tt:H264>{h264}"
                f"<tt:BitrateRange><tt:Min>{br[0]}</tt:Min><tt:Max>{br[1]}</tt:Max></tt:BitrateRange></tt:H264></tt:Extension>"
                "</trt:Options></trt:GetVideoEncoderConfigurationOptionsResponse>")
        if op == "SetVideoEncoderConfiguration":
            self.sets.append((op, inner))
            if self.reject_set:
                raise OnvifSettingsError("SetVideoEncoderConfiguration: HTTP 400 ConfigModify")
            tok = re.search(r'<Configuration token="(\w+)"', inner).group(1)
            e = self.enc[tok]
            e["fps"] = int(float(re.search(r"<tt:FrameRateLimit>([^<]+)<", inner).group(1)))
            e["br"] = int(re.search(r"<tt:BitrateLimit>([^<]+)<", inner).group(1))
            e["gov"] = int(re.search(r"<tt:GovLength>([^<]+)<", inner).group(1))
            if not self.wide:  # the Tapo keeps its fixed values whatever is sent
                e["fps"], e["gov"] = 15, 25
            return _resp("<trt:SetVideoEncoderConfigurationResponse/>")
        raise OnvifSettingsError(f"{op}: not implemented by the fake")


def _backend(cam):
    return OnvifSettingsBackend(cam, LOG, ["/onvif/service"])


STREAMS = {  # Driveway: video1 main, video2 and video3 both from the Tapo's 720p sub-stream
    "stream0": {"width": 2304, "height": 1296},
    "stream1": {"width": 1280, "height": 720},
    "stream2": {"width": 1280, "height": 720},
}


# --------------------------------------------------------------------------- mapping functions
def test_scalar_scaling_into_the_cameras_range():
    assert scale_to_onvif(70, (0.0, 100.0)) == 70
    assert scale_to_onvif(50, (0.0, 255.0)) == 128
    assert scale_to_onvif(30, (-100.0, 100.0)) == -40
    assert scale_to_onvif(25, (0.0, 1.0)) == 0.25  # fractional ranges keep fractions
    assert scale_to_onvif(150, (0.0, 100.0)) == 100 and scale_to_onvif(-5, (0.0, 100.0)) == 0
    assert scale_to_onvif(50, (10.0, 10.0)) is None and scale_to_onvif(50, None) is None
    assert scale_to_onvif(None, (0.0, 100.0)) is None
    assert scale_from_onvif(128, (0.0, 255.0)) == 50 and scale_from_onvif(-40, (-100.0, 100.0)) == 30


def test_ir_modes_from_protects_wire_and_model_values():
    assert ir_cut_mode({"irLedMode": "auto", "irLedLevel": 255}) == "AUTO"
    assert ir_cut_mode({"irLedMode": "auto", "irLedLevel": 0}) == "AUTO"      # auto, filter only
    assert ir_cut_mode({"irLedMode": "manual", "irLedLevel": 0}) == "ON"      # IR off: always day
    assert ir_cut_mode({"irLedMode": "manual", "irLedLevel": 255}) == "OFF"   # IR on: always night
    assert ir_cut_mode({"irLedMode": "on"}) == "OFF" and ir_cut_mode({"irLedMode": "off"}) == "ON"
    assert ir_cut_mode({"irLedMode": "customFilterOnly"}) == "AUTO"
    assert ir_cut_mode({"irLedMode": "manual"}) is None and ir_cut_mode({}) is None


def test_wdr_levels():
    assert wdr_target({"wdr": 0, "hdrMode": "normal"}, (0.0, 100.0)) == ("OFF", None)
    assert wdr_target({"wdr": 3}, (0.0, 100.0)) == ("ON", 100)
    assert wdr_target({"wdr": 1}, (0.0, 90.0)) == ("ON", 30)
    assert wdr_target({"wdr": 0, "hdrMode": "superHdr"}, (0.0, 100.0)) == ("ON", None)
    assert wdr_target({"wdr": 2}, None) == ("ON", None)


def test_only_changed_fields_count():
    prev = {"brightness": 50, "contrast": 50, "irLedMode": "manual", "irLedLevel": 0, "hue": 50}
    assert isp_changes(prev, {**prev, "brightness": 70, "hue": 10}) == {"brightness"}  # hue is not applied
    assert isp_changes(prev, dict(prev)) == set()
    assert isp_changes(None, {"brightness": 50, "denoise": 3}) == {"brightness"}
    prev_v = {"video1": {"bitRateVbrMax": 4000000, "fps": 15, "nMultiplier": 5}, "video2": {"fps": 15}}
    inc = {"video1": {"bitRateVbrMax": 3000000, "fps": None, "nMultiplier": 5},
           "video2": {"bitRateVbrMax": None, "fps": 15, "avSerializer": {}}, "videoMode": "default"}
    assert video_changes(prev_v, inc) == {"video1": {"bitRateVbrMax"}}
    assert video_changes(None, {"video3": {"fps": 10}}) == {"video3": {"fps"}}


def test_imaging_targets_for_the_tapo():
    current = {"Brightness": 50.0, "ColorSaturation": 50.0, "Contrast": 50.0, "Sharpness": 50.0}
    desired = {"brightness": 70, "contrast": 50, "irLedMode": "manual", "irLedLevel": 255, "wdr": 2}
    targets, skipped = imaging_targets(desired, {"brightness", "contrast", "irLedMode", "irLedLevel", "wdr"},
                                       TAPO_IMAGING_OPTIONS, current)
    assert targets == {"Brightness": 70}  # contrast unchanged on the camera: not sent
    assert set(skipped) == {"irLedMode", "wdr"}  # the C210's ONVIF has no IrCutFilter and no WDR


def test_imaging_targets_ir_and_wdr_when_supported():
    options = {**TAPO_IMAGING_OPTIONS, "IrCutFilterModes": ["ON", "OFF", "AUTO"],
               "WideDynamicRange": {"Mode": ["OFF", "ON"], "Level": (0.0, 100.0)}}
    current = {"IrCutFilter": "AUTO", "WideDynamicRange": {"Mode": "OFF", "Level": 50.0}}
    targets, skipped = imaging_targets({"irLedMode": "manual", "irLedLevel": 0, "wdr": 3}, {"irLedLevel", "wdr"},
                                       options, current)
    assert targets == {"IrCutFilter": "ON", "WideDynamicRange": {"Mode": "ON", "Level": 100}} and not skipped


def test_encoder_targets_tapo_clamps():
    current = {"fps": 15.0, "bitrate_kbps": 1228.0, "gov_length": 25.0}
    t, _ = encoder_targets({"bitRateVbrMax": 3000000}, {"bitRateVbrMax"}, TAPO_MAIN_OPTIONS, current)
    assert t == {"bitrate_kbps": 2048}  # 3000 kbit/s capped at the camera's 2048
    t, _ = encoder_targets({"bitRateVbrMax": 100000}, {"bitRateVbrMax"}, TAPO_MAIN_OPTIONS, current)
    assert t == {"bitrate_kbps": 256}
    t, _ = encoder_targets({"bitRateVbrMax": 1228000}, {"bitRateVbrMax"}, TAPO_MAIN_OPTIONS, current)
    assert t == {}  # already there: no Set
    t, _ = encoder_targets({"fps": 10, "nMultiplier": 5}, {"fps", "nMultiplier"}, TAPO_MAIN_OPTIONS, current)
    assert t == {}  # fps and GOP are fixed on the C210 (15 / 25)
    t, skipped = encoder_targets({"bitRateVbrMax": None}, {"bitRateVbrMax"}, TAPO_MAIN_OPTIONS, current)
    assert t == {} and "bitRateVbrMax" in skipped


def test_encoder_targets_gop_follows_fps():
    opts = {"bitrate_range": (32.0, 8192.0), "fps_range": (1.0, 30.0), "gov_range": (1.0, 150.0)}
    current = {"fps": 25.0, "bitrate_kbps": 4096.0, "gov_length": 50.0}
    t, _ = encoder_targets({"fps": 10, "nMultiplier": 2}, {"fps"}, opts, current)
    assert t == {"fps": 10, "gov_length": 20}
    t, _ = encoder_targets({"fps": 25, "nMultiplier": 1}, {"nMultiplier"}, opts, current)
    assert t == {"gov_length": 25}
    t, _ = encoder_targets({"fps": 60}, {"fps"}, {"fps_values": [5.0, 15.0, 30.0]}, {"fps": 15.0})
    assert t == {"fps": 30.0}


def test_encoder_report_in_protect_terms():
    assert encoder_report({"bitrate_kbps": 2048.0, "fps": 15.0, "gov_length": 25.0, "width": 2304, "height": 1296}) == {
        "bitRateVbrMax": 2048000, "fps": 15, "govLength": 25, "nMultiplier": 2, "width": 2304, "height": 1296}
    assert "bitRateVbrMax" not in encoder_report({"bitrate_kbps": 2147483647})


def test_channels_map_to_profiles_by_size_and_never_share_one():
    profiles = [
        {"token": "profile_1", "encoder_token": "main", "encoding": "H264", "width": 2304, "height": 1296},
        {"token": "profile_2", "encoder_token": "minor", "encoding": "H264", "width": 1280, "height": 720},
        {"token": "profile_3", "encoder_token": "jpeg", "encoding": "JPEG", "width": 640, "height": 360},
    ]
    got = map_channels(profiles, STREAMS)
    assert {k: v["token"] for k, v in got.items()} == {"video1": "profile_1", "video2": "profile_2"}
    got = map_channels(profiles, STREAMS, {"video3": "profile_2", "video2": "profile_3"})
    assert {k: v["token"] for k, v in got.items()} == {"video3": "profile_2"}  # JPEG profile is never used


def test_option_parsers():
    cam = FakeCamera(wide=True)
    opts = parse_imaging_options(cam.call("/", NS_IMAGING, "GetOptions", "<VideoSourceToken>raw_vs1</VideoSourceToken>"))
    assert opts["Brightness"] == (0.0, 100.0) and opts["IrCutFilterModes"] == ["ON", "OFF", "AUTO"]
    assert opts["WideDynamicRange"]["Mode"] == ["OFF", "ON"]
    enc = parse_encoder_options(FakeCamera().call("/", NS_MEDIA, "GetVideoEncoderConfigurationOptions",
                                                  "<ConfigurationToken>main</ConfigurationToken>"), "H264", False)
    assert enc == TAPO_MAIN_OPTIONS
    media2 = ('<r xmlns:tt="http://www.onvif.org/ver10/schema"><Options GovLengthRange="1 300" FrameRatesSupported="30 25 15 5">'
              "<tt:Encoding>H265</tt:Encoding><tt:BitrateRange><tt:Min>64</tt:Min><tt:Max>8192</tt:Max></tt:BitrateRange></Options></r>")
    assert parse_encoder_options(media2, "H265", True) == {"bitrate_range": (64.0, 8192.0), "fps_values": [5.0, 15.0, 25.0, 30.0],
                                                           "gov_range": (1.0, 300.0)}


# --------------------------------------------------------------------------- backend against the fake camera
def test_backend_sets_only_changed_imaging_elements_and_reads_back():
    cam = FakeCamera()
    rep = _backend(cam).apply_imaging({"brightness": 70, "contrast": 50, "irLedMode": "auto"},
                                      {"brightness", "contrast", "irLedMode"})
    (op, inner), = cam.sets
    assert op == "SetImagingSettings"
    assert "<tt:Brightness>70</tt:Brightness>" in inner and "Contrast" not in inner and "IrCutFilter" not in inner
    assert "<VideoSourceToken>raw_vs1</VideoSourceToken>" in inner
    assert rep["accepted"] is True and rep["applied"] == {"brightness": 70, "contrast": 50}
    assert "irLedMode" in rep["skipped"]
    assert all(c.startswith("Get") or c in m.SET_OPERATIONS for c in cam.calls)


def test_backend_without_imaging_service_does_nothing():
    cam = FakeCamera(imaging=False)
    rep = _backend(cam).apply_imaging({"brightness": 70}, {"brightness"})
    assert cam.sets == [] and "Imaging" in rep["error"]


def test_backend_rejected_set_reports_the_cameras_real_values():
    cam = FakeCamera(reject_set=True)
    b = _backend(cam)
    rep = b.apply_imaging({"brightness": 70}, {"brightness"})
    assert rep["accepted"] is False and rep["applied"] == {"brightness": 50}
    b.discover()
    rep = b.apply_encoder("video1", b.profiles[0], {"bitRateVbrMax": 3000000}, {"bitRateVbrMax"})
    assert rep["accepted"] is False and rep["applied"]["bitRateVbrMax"] == 1228000


def test_backend_encoder_round_trip_keeps_resolution_and_multicast():
    cam = FakeCamera()
    b = _backend(cam)
    b.discover()
    prof = map_channels(b.profiles, STREAMS)["video1"]
    rep = b.apply_encoder("video1", prof, {"bitRateVbrMax": 3000000, "fps": 15, "nMultiplier": 5}, {"bitRateVbrMax"})
    (op, inner), = cam.sets
    assert op == "SetVideoEncoderConfiguration"
    assert '<Configuration token="main">' in inner and "<ForcePersistence>true</ForcePersistence>" in inner
    assert "<tt:BitrateLimit>2048</tt:BitrateLimit>" in inner
    assert "<tt:Width>2304</tt:Width><tt:Height>1296</tt:Height>" in inner  # resolution sent back unchanged
    assert "<tt:Multicast>" in inner and "<tt:SessionTimeout>PT0H1M5S</tt:SessionTimeout>" in inner
    assert 'xmlns:tt="' not in inner  # declared once on the envelope
    assert rep["applied"] == {"bitRateVbrMax": 2048000, "fps": 15, "govLength": 25, "nMultiplier": 2, "width": 2304, "height": 1296}
    assert cam.enc["main"]["w"] == 2304


def test_settings_client_refuses_anything_but_imaging_and_encoder_sets():
    class Session:
        posts = []

        def post(self, *a, **k):
            self.posts.append(a)
            raise AssertionError("must not reach the network")

    client = SettingsClient("192.0.2.1", 80, "u", "p", session=Session())
    for op in ("SetNetworkInterfaces", "CreateUsers", "SetSystemDateAndTime", "SystemReboot", "UpgradeSystemFirmware",
               "AbsoluteMove", "SetVideoSourceConfiguration"):
        with pytest.raises(OnvifSettingsError):
            client.call("/onvif/service", NS_DEVICE, op)
    assert Session.posts == []


# --------------------------------------------------------------------------- applier (background thread)
def _settings(**onvif):
    return DotSettings({
        "onvif": {"applySettings": True, "minIntervalS": 0.5, **onvif},
        "ptz": {"backend": "onvif", "host": "192.0.2.10", "port": 2020, "username": "u", "password": "p"},
        "streams": STREAMS,
    })


def test_config_switch_defaults_off_and_falls_back_to_ptz_credentials():
    assert m.onvif_config(DotSettings({"ptz": {"host": "h"}})) is None
    assert m.onvif_config(DotSettings({"onvif": {"applySettings": False}, "ptz": {"host": "h"}})) is None
    cfg = m.onvif_config(_settings())
    assert cfg["host"] == "192.0.2.10" and cfg["port"] == 2020 and cfg["username"] == "u"
    assert m.onvif_config(_settings(host="192.0.2.20", port=80))["host"] == "192.0.2.20"


def test_applier_records_state_and_merges_requests():
    cam = FakeCamera()
    s = _settings()
    a = OnvifSettingsApplier(lambda: _backend(cam), s, LOG, min_interval=0.3)
    a.submit_isp({"brightness": 60}, {"brightness"})
    a.submit_isp({"brightness": 70, "contrast": 40}, {"brightness", "contrast"})
    a.submit_video({"video1": {"bitRateVbrMax": 3000000, "fps": 15}}, {"video1": {"bitRateVbrMax"}}, STREAMS)
    a.submit_video({"video3": {"fps": 10}}, {"video3": {"fps"}}, STREAMS)
    assert a.wait_idle(5)
    assert cam.img["Brightness"] == 70 and cam.img["Contrast"] == 40
    assert s["onvifState"]["isp"]["applied"] == {"brightness": 70, "contrast": 40}
    assert s["onvifState"]["video"]["video1"]["applied"]["bitRateVbrMax"] == 2048000
    assert "no ONVIF profile" in s["onvifState"]["video"]["video3"]["error"]  # 720p sub-stream is driven by video2
    assert a.rounds <= 2


def test_applier_rate_limits_set_rounds():
    cam = FakeCamera()
    a = OnvifSettingsApplier(lambda: _backend(cam), _settings(), LOG, min_interval=0.4)
    t0 = time.monotonic()
    a.submit_isp({"brightness": 60}, {"brightness"})
    assert a.wait_idle(5)
    a.submit_isp({"brightness": 61}, {"brightness"})
    assert a.wait_idle(5)
    assert time.monotonic() - t0 >= 0.4 and len(cam.sets) == 2


def test_overlay_reports_applied_values_only_while_protect_still_asks_for_them():
    s = DotSettings({"onvifState": {"video": {"video1": {
        "requested": {"bitRateVbrMax": 3000000, "fps": 10}, "applied": {"bitRateVbrMax": 2048000, "fps": 15}}}}})
    video = {"video1": {"bitRateVbrMax": 3000000, "fps": 10}, "video2": {"bitRateVbrMax": 2000000}}
    overlay_video_reply(s, video)
    assert video == {"video1": {"bitRateVbrMax": 2048000, "fps": 15}, "video2": {"bitRateVbrMax": 2000000}}
    newer = {"video1": {"bitRateVbrMax": 1000000, "fps": 10}}  # a newer request not applied yet
    overlay_video_reply(s, newer)
    assert newer["video1"] == {"bitRateVbrMax": 1000000, "fps": 15}


# --------------------------------------------------------------------------- Protect handlers stay instant
class _Proto:
    def __init__(self):
        self.sent = []
        self._n = 0

    def build_reply(self, in_msg, payload):
        from Unifi.wss_manager import CameraMessage

        self._n += 1
        return CameraMessage.reply_to(in_msg, self._n, payload)

    async def send(self, ws, msg):
        self.sent.append(json.loads(msg.to_json()))


def _msg(fn, payload):
    from Unifi.wss_manager import ControllerMessage

    return ControllerMessage.from_json(json.dumps({
        "from": "UniFiVideo", "to": "ubnt_avclient", "functionName": fn, "messageId": 7,
        "inResponseTo": 0, "responseExpected": True, "payload": payload,
    }))


def _handler(settings):
    from Unifi.drivers.stream_driver import StreamDriver
    from Unifi.wss_manager import SettingsHandlers

    h = SettingsHandlers.__new__(SettingsHandlers)
    h.settings = settings
    h.driver = StreamDriver.__new__(StreamDriver)
    h.driver.settings = settings
    h.driver.log = LOG
    h.log = LOG
    h.protocol = _Proto()
    h._device_id = lambda: "00:00:5E:00:53:02"
    return h


def test_isp_change_is_answered_at_once_and_applied_in_the_background():
    cam = FakeCamera(delay=0.3)  # a slow camera: every ONVIF call takes 0.3 s
    s = _settings()
    s["lastReceived"] = {"ChangeIspSettings": {"brightness": 50, "contrast": 50, "irLedMode": "manual", "irLedLevel": 0}}
    m._APPLIERS.pop(id(s), None)
    applier = m.get_applier(s, LOG, backend_factory=lambda: _backend(cam))
    h = _handler(s)
    t0 = time.monotonic()
    asyncio.run(h.on_change_isp_settings(None, _msg("ChangeIspSettings", {"brightness": 80, "contrast": 50})))
    assert time.monotonic() - t0 < 0.25  # the reply did not wait for the camera
    (reply,) = h.protocol.sent
    assert reply["payload"]["statusCode"] == 0 and reply["payload"]["brightness"] == 80
    assert applier.wait_idle(10)
    assert cam.img["Brightness"] == 80 and cam.img["Contrast"] == 50
    assert [op for op, _ in cam.sets] == ["SetImagingSettings"]
    m._APPLIERS.pop(id(s), None)


def test_unchanged_isp_at_connect_touches_nothing():
    cam = FakeCamera()
    s = _settings()
    full = {"brightness": 50, "contrast": 50, "saturation": 50, "sharpness": 50, "irLedMode": "manual", "irLedLevel": 0, "wdr": 1}
    s["lastReceived"] = {"ChangeIspSettings": dict(full)}
    m._APPLIERS.pop(id(s), None)
    m.get_applier(s, LOG, backend_factory=lambda: _backend(cam))
    asyncio.run(_handler(s).on_change_isp_settings(None, _msg("ChangeIspSettings", dict(full))))
    time.sleep(0.2)
    assert cam.calls == []
    m._APPLIERS.pop(id(s), None)


def test_switch_off_means_no_onvif_at_all():
    s = DotSettings({"ptz": {"host": "192.0.2.10"}, "lastReceived": {"ChangeIspSettings": {"brightness": 50}}})
    h = _handler(s)
    asyncio.run(h.on_change_isp_settings(None, _msg("ChangeIspSettings", {"brightness": 90})))
    assert h.protocol.sent[0]["payload"]["statusCode"] == 0
    assert id(s) not in m._APPLIERS


def test_video_change_is_answered_at_once_and_the_reply_carries_the_cameras_bitrate():
    cam = FakeCamera(delay=0.2)
    s = _settings()
    s["lastReceived"] = {"ChangeVideoSettings": {"video": {"video1": {"bitRateVbrMax": 4000000, "fps": 15, "nMultiplier": 5}}}}
    m._APPLIERS.pop(id(s), None)
    applier = m.get_applier(s, LOG, backend_factory=lambda: _backend(cam))
    h = _handler(s)
    h._persist_incoming_payload = lambda fn, p: s.update({f"lastReceived.{fn}": p})

    async def ensure_ingest():
        return True

    h.driver.ensure_ingest = ensure_ingest
    t0 = time.monotonic()
    asyncio.run(h.on_change_video_settings(None, _msg("ChangeVideoSettings", {"video": {"video1": {"bitRateVbrMax": 3000000}}})))
    assert time.monotonic() - t0 < 0.2
    assert h.protocol.sent[0]["payload"]["video"]["video1"]["bitRateVbrMax"] == 3000000  # not applied yet
    assert applier.wait_idle(10)
    assert cam.enc["main"]["br"] == 2048
    asyncio.run(h.on_change_video_settings(None, _msg("ChangeVideoSettings", {})))  # Protect's query
    assert h.protocol.sent[-1]["payload"]["video"]["video1"]["bitRateVbrMax"] == 2048000
    m._APPLIERS.pop(id(s), None)
