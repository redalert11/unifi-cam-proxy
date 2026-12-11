"""Protect's channel ranges from what each camera really does (Unifi/drivers/channel_caps.py and the
capability/learning part of Unifi/drivers/onvif_settings.py; docs/onvif-settings.md "Ranges").

Cameras (all fakes answer like the real ones; nothing in the code under test knows their names):
- Tapo C210 (Driveway, read-only probe 2026-11-29): Media ver10 only; main 2304x1296, minor 1280x720;
  fps 15..15 and GovLength 25..25 fixed; BitrateRange 256..2048 / 64..512 kbit/s; accepts a new
  BitrateLimit without a fault but keeps 1228 / 512 (live test after #80).
- General IP3M-956E "Front Door" (read-only probe 2026-11-29): Media ver10 on port 80; 000 1920x1080
  @20 fps, 6144 kbit/s, GovLength 40, options FrameRateRange 1..30, GovLengthRange 1..150 and no
  BitrateRange; 001 640x480 @10, 1024 kbit/s, GovLength 20, FrameRateRange 1..20.
- Synthetic: a Media2 camera with odd FrameRatesSupported and a fixed bitrate, a camera with a
  fractional frame-rate range, one that rejects Sets with a fault, one reporting unlimited bitrate.
"""
import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone

import pytest

from Unifi.drivers import channel_caps as cc
from Unifi.drivers import onvif_settings as m
from Unifi.drivers.onvif_ptz import OnvifPtz, pick_ptz_profile
from Unifi.drivers.onvif_settings import (
    NS_DEVICE, NS_IMAGING, NS_MEDIA, NS_MEDIA2, OnvifSettingsApplier, OnvifSettingsBackend, OnvifSettingsError,
)

LOG = logging.getLogger("test.channel_caps")
NS_PTZ = "http://www.onvif.org/ver20/ptz/wsdl"


class DotSettings(dict):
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


def _resp(body):
    return ('<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
            'xmlns:tt="http://www.onvif.org/ver10/schema" xmlns:tds="http://www.onvif.org/ver10/device/wsdl" '
            'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" xmlns:tr2="http://www.onvif.org/ver20/media/wsdl">'
            f"<s:Body>{body}</s:Body></s:Envelope>")


def _rng(tag, r):
    return f"<tt:{tag}><tt:Min>{r[0]}</tt:Min><tt:Max>{r[1]}</tt:Max></tt:{tag}>" if r else ""


class Camera:
    """A configurable ONVIF camera. encoders: token -> {profile, w, h, fps, br, gov, codec, opts, honour}.

    opts: {"br": (lo, hi) | None, "fps": (lo, hi) | None, "fps_list": "30 25" (Media2), "gov": (lo, hi)}.
    honour: the encoder fields a Set really changes ("bitrate_kbps", "fps", "gov_length")."""

    def __init__(self, encoders, media2=False, services_path="/onvif/service", device_paths=("/onvif/service",),
                 fault_on_set=False, ptz_profile=None):
        self.enc = encoders
        self.media2 = media2
        self.path = services_path
        self.device_paths = device_paths
        self.fault_on_set = fault_on_set
        self.ptz_profile = ptz_profile
        self.calls = []
        self.sets = []

    def call(self, path, ns, op, inner=""):
        self.calls.append(op)
        if op == "GetServices":
            if path not in self.device_paths:
                raise OnvifSettingsError("GetServices: HTTP 404")
            media = NS_MEDIA2 if self.media2 else NS_MEDIA
            svcs = [(NS_DEVICE, self.device_paths[0]), (media, self.path), (NS_IMAGING, self.path)]
            if self.ptz_profile:
                svcs.append((NS_PTZ, self.path.replace("service", "ptz") if self.path != "/onvif/service" else self.path))
            return _resp("<tds:GetServicesResponse>" + "".join(
                f"<tds:Service><tds:Namespace>{n}</tds:Namespace><tds:XAddr>http://192.0.2.7{p}</tds:XAddr></tds:Service>"
                for n, p in svcs) + "</tds:GetServicesResponse>")
        if op == "GetProfiles":
            return self._profiles()
        tok = (re.search(r"<ConfigurationToken>([\w.-]+)</ConfigurationToken>", inner)
               or re.search(r'<Configuration token="([\w.-]+)"', inner)).group(1)
        e = self.enc[tok]
        if op in ("GetVideoEncoderConfiguration", "GetVideoEncoderConfigurations"):
            return self._config(tok, e)
        if op == "GetVideoEncoderConfigurationOptions":
            return self._options(e)
        if op == "SetVideoEncoderConfiguration":
            self.sets.append(inner)
            if self.fault_on_set:
                raise OnvifSettingsError("SetVideoEncoderConfiguration: HTTP 400 ConfigModify")
            honour = e.get("honour", set())
            br = int(re.search(r"<tt:BitrateLimit>([^<]+)<", inner).group(1))
            fps = float(re.search(r"<tt:FrameRateLimit>([^<]+)<", inner).group(1))
            gm = re.search(r'GovLength="(\d+)"', inner) or re.search(r"<tt:GovLength>([^<]+)<", inner)
            if "bitrate_kbps" in honour:
                e["br"] = br
            if "fps" in honour:
                e["fps"] = fps
            if "gov_length" in honour:
                e["gov"] = int(gm.group(1))
            return _resp("<trt:SetVideoEncoderConfigurationResponse/>")
        raise OnvifSettingsError(f"{op}: not implemented by the fake")

    def _profiles(self):
        out = ""
        for tok, e in self.enc.items():
            ptz = self.ptz_profile == e["profile"]
            if self.media2:
                ptzx = '<tr2:PTZ token="ptz0"><tt:NodeToken>n</tt:NodeToken></tr2:PTZ>' if ptz else ""
                out += (f'<tr2:Profiles token="{e["profile"]}"><tt:Name>{tok}</tt:Name><tr2:Configurations>'
                        '<tr2:VideoSource token="vs"><tt:SourceToken>src</tt:SourceToken></tr2:VideoSource>'
                        f'<tr2:VideoEncoder token="{tok}" GovLength="{e["gov"]}"><tt:Encoding>{e.get("codec", "H264")}</tt:Encoding>'
                        f'<tt:Resolution><tt:Width>{e["w"]}</tt:Width><tt:Height>{e["h"]}</tt:Height></tt:Resolution></tr2:VideoEncoder>'
                        f"{ptzx}</tr2:Configurations></tr2:Profiles>")
            else:
                ptzx = '<tt:PTZConfiguration token="ptz0"><tt:NodeToken>n</tt:NodeToken></tt:PTZConfiguration>' if ptz else ""
                out += (f'<trt:Profiles token="{e["profile"]}"><tt:Name>{tok}</tt:Name>'
                        '<tt:VideoSourceConfiguration token="vsc"><tt:SourceToken>src</tt:SourceToken></tt:VideoSourceConfiguration>'
                        f'<tt:VideoEncoderConfiguration token="{tok}"><tt:Encoding>{e.get("codec", "H264")}</tt:Encoding>'
                        f'<tt:Resolution><tt:Width>{e["w"]}</tt:Width><tt:Height>{e["h"]}</tt:Height></tt:Resolution>'
                        f"</tt:VideoEncoderConfiguration>{ptzx}</trt:Profiles>")
        wrap = "tr2:GetProfilesResponse" if self.media2 else "trt:GetProfilesResponse"
        return _resp(f"<{wrap}>{out}</{wrap}>")

    def _config(self, tok, e):
        rc = (f"<tt:RateControl><tt:FrameRateLimit>{e['fps']}</tt:FrameRateLimit>"
              f"<tt:BitrateLimit>{e['br']}</tt:BitrateLimit></tt:RateControl>")
        res = f"<tt:Resolution><tt:Width>{e['w']}</tt:Width><tt:Height>{e['h']}</tt:Height></tt:Resolution>"
        if self.media2:
            return _resp(f'<tr2:GetVideoEncoderConfigurationsResponse><tr2:Configurations token="{tok}" GovLength="{e["gov"]}">'
                         f"<tt:Name>{tok}</tt:Name><tt:Encoding>{e.get('codec', 'H264')}</tt:Encoding>{res}{rc}"
                         "</tr2:Configurations></tr2:GetVideoEncoderConfigurationsResponse>")
        return _resp(f'<trt:GetVideoEncoderConfigurationResponse><trt:Configuration token="{tok}"><tt:Name>{tok}</tt:Name>'
                     f"<tt:UseCount>1</tt:UseCount><tt:Encoding>H264</tt:Encoding>{res}<tt:Quality>5</tt:Quality>{rc}"
                     f"<tt:H264><tt:GovLength>{e['gov']}</tt:GovLength><tt:H264Profile>Main</tt:H264Profile></tt:H264>"
                     "<tt:SessionTimeout>PT60S</tt:SessionTimeout></trt:Configuration></trt:GetVideoEncoderConfigurationResponse>")

    def _options(self, e):
        o = e["opts"]
        if self.media2:
            return _resp(f'<tr2:GetVideoEncoderConfigurationOptionsResponse><tr2:Options GovLengthRange="{o["gov"][0]} {o["gov"][1]}" '
                         f'FrameRatesSupported="{o["fps_list"]}"><tt:Encoding>{e.get("codec", "H264")}</tt:Encoding>'
                         f'{_rng("BitrateRange", o.get("br"))}</tr2:Options></tr2:GetVideoEncoderConfigurationOptionsResponse>')
        h264 = _rng("GovLengthRange", o.get("gov")) + _rng("FrameRateRange", o.get("fps"))
        ext = f"<tt:Extension><tt:H264>{h264}{_rng('BitrateRange', o['br'])}</tt:H264></tt:Extension>" if o.get("br") else ""
        return _resp("<trt:GetVideoEncoderConfigurationOptionsResponse><trt:Options>"
                     f"<tt:QualityRange><tt:Min>1</tt:Min><tt:Max>6</tt:Max></tt:QualityRange><tt:H264>{h264}</tt:H264>{ext}"
                     "</trt:Options></trt:GetVideoEncoderConfigurationOptionsResponse>")


def tapo():
    return Camera({
        "main": {"profile": "profile_1", "w": 2304, "h": 1296, "fps": 15, "br": 1228, "gov": 25,
                 "opts": {"br": (256, 2048), "fps": (15, 15), "gov": (25, 25)}, "honour": set()},
        "minor": {"profile": "profile_2", "w": 1280, "h": 720, "fps": 15, "br": 512, "gov": 25,
                  "opts": {"br": (64, 512), "fps": (15, 15), "gov": (25, 25)}, "honour": set()},
    }, ptz_profile="profile_1")


def front_door():
    return Camera({
        "000": {"profile": "MediaProfile000", "w": 1920, "h": 1080, "fps": 20, "br": 6144, "gov": 40,
                "opts": {"br": None, "fps": (1, 30), "gov": (1, 150)}, "honour": {"bitrate_kbps", "fps", "gov_length"}},
        "001": {"profile": "MediaProfile001", "w": 640, "h": 480, "fps": 10, "br": 1024, "gov": 20,
                "opts": {"br": None, "fps": (1, 20), "gov": (1, 150)}, "honour": {"bitrate_kbps", "fps", "gov_length"}},
    }, services_path="/onvif/media_service", device_paths=("/onvif/device_service",))


TAPO_STREAMS = {  # Driveway's flight-check summaries (stream1 and stream2 are the same 720p sub-stream)
    "stream0": {"width": 2304, "height": 1296, "fps": 15.0, "avgFps": 15.167, "bitrate": None},
    "stream1": {"width": 1280, "height": 720, "fps": 15.0, "avgFps": 15.167, "bitrate": None},
    "stream2": {"width": 1280, "height": 720, "fps": 15.0, "avgFps": 15.167, "bitrate": None},
}
FRONT_DOOR_STREAMS = {  # the Front Door's summaries: ffprobe's r_frame_rate says 100 for the 20 fps main stream
    "stream0": {"width": 1920, "height": 1080, "fps": 100.0, "avgFps": 20.0, "bitrate": None},
    "stream1": {"width": 640, "height": 480, "fps": 10.0, "avgFps": 10.0, "bitrate": None},
    "stream2": {"width": 480, "height": 360, "fps": 10.0, "avgFps": 10.0, "bitrate": None},
}


def _settings(streams, apply=True, **onvif):
    s = DotSettings({"streams": streams, "ptz": {"host": "192.0.2.10", "port": 80, "username": "u", "password": "p"}})
    if apply:
        s["onvif"] = {"applySettings": True, "minIntervalS": 0.5, **onvif}
    return s


def _applier(cam, s, **kw):
    return OnvifSettingsApplier(lambda: OnvifSettingsBackend(cam, LOG, list(cam.device_paths)), s, LOG, min_interval=0.5, **kw)


def _reply(s, requested=None, protect=None):
    """The channel part of a ChangeVideoSettings reply after the merge with Protect's own entries."""
    video = {vid: {"fps": 15, "validFpsValues": [15], "bitRateVbrMax": 4_000_000,
                   "validBitrateRangeMin": cc.GENERIC_BITRATE_MIN, "validBitrateRangeMax": cc.GENERIC_BITRATE_MAX,
                   **((protect or {}).get(vid) or {})} for vid in cc.CHANNELS}
    cc.report_channel_caps(s, video, requested)
    return video


def _probe(cam, s, **kw):
    a = _applier(cam, s, **kw)
    assert a.submit_probe(s["streams"], (s.get("onvif") or {}).get("channels"))
    assert a.wait_idle(5)
    return a


# --------------------------------------------------------------------------- Tapo C210
def test_tapo_probe_is_read_only_and_maps_the_shared_sub_stream():
    cam, s = tapo(), _settings(TAPO_STREAMS)
    _probe(cam, s)
    assert cam.sets == [] and all(op.startswith("Get") for op in cam.calls)
    st = s["onvifState"]
    assert st["channels"]["video1"] == {"encoder": "main", "profile": "profile_1", "drivenBy": "video1"}
    assert st["channels"]["video3"] == {"encoder": "minor", "profile": "profile_2", "drivenBy": "video2"}
    main = st["encoders"]["main"]
    assert main["options"] == {"bitrate_kbps": [256, 2048], "fps": [15, 15], "gov_length": [25, 25]}
    assert main["current"]["bitrate_kbps"] == 1228 and main["current"]["fps"] == 15
    assert main["fields"]["fps"]["status"] == "fixed" and main["fields"]["gov_length"]["status"] == "fixed"
    assert "bitrate_kbps" not in main["fields"]  # settable on paper until a Set shows otherwise


def test_tapo_reply_before_and_after_learning_that_it_ignores_the_bitrate():
    cam, s = tapo(), _settings(TAPO_STREAMS)
    a = _probe(cam, s)
    video = _reply(s, protect={"video1": {"fps": 30, "bitRateVbrMax": 1_500_000}})
    assert video["video1"]["validFpsValues"] == [15] and video["video1"]["fps"] == 15  # fixed fps, whatever Protect asked
    assert (video["video1"]["validBitrateRangeMin"], video["video1"]["validBitrateRangeMax"]) == (256_000, 2_048_000)
    assert (video["video2"]["validBitrateRangeMin"], video["video2"]["validBitrateRangeMax"]) == (64_000, 512_000)
    assert video["video3"]["validBitrateRangeMin"] == video["video3"]["validBitrateRangeMax"] == 512_000  # driven by video2

    # Protect asks 1.5 Mbit/s: the C210 answers without a fault and keeps 1228 kbit/s.
    a.submit_video({"video1": {"bitRateVbrMax": 1_500_000}}, {"video1": {"bitRateVbrMax"}}, s["streams"])
    assert a.wait_idle(5)
    assert len(cam.sets) == 1 and "<tt:BitrateLimit>1500</tt:BitrateLimit>" in cam.sets[0]
    rec = s["onvifState"]["encoders"]["main"]["fields"]["bitrate_kbps"]
    assert rec["status"] == "ignored" and rec["asked"] == 1500 and rec["camera"] == 1228
    assert s["onvifState"]["video"]["video1"]["learned"] == {"bitrate_kbps": "ignored"}
    video = _reply(s, protect={"video1": {"bitRateVbrMax": 1_500_000}})
    assert video["video1"]["validBitrateRangeMin"] == video["video1"]["validBitrateRangeMax"] == 1_228_000
    assert video["video1"]["bitRateVbrMax"] == 1_228_000

    # Next connect: Protect still asks 1.5 Mbit/s (or anything else): no Set again.
    a.submit_video({"video1": {"bitRateVbrMax": 1_800_000}}, {"video1": {"bitRateVbrMax"}}, s["streams"])
    assert a.wait_idle(5)
    assert len(cam.sets) == 1
    assert "ignored" in s["onvifState"]["video"]["video1"]["skipped"]["bitRateVbrMax"]


def test_learned_state_survives_a_probe_and_is_reset_when_the_options_change():
    cam, s = tapo(), _settings(TAPO_STREAMS)
    a = _probe(cam, s)
    a.submit_video({"video1": {"bitRateVbrMax": 1_500_000}}, {"video1": {"bitRateVbrMax"}}, s["streams"])
    assert a.wait_idle(5)
    assert a.submit_probe(s["streams"], force=True) and a.wait_idle(5)
    assert s["onvifState"]["encoders"]["main"]["fields"]["bitrate_kbps"]["status"] == "ignored"
    assert not a.submit_probe(s["streams"])  # rate-limited (CAPS_REFRESH_S)

    cam.enc["main"]["opts"]["br"] = (256, 4096)  # e.g. a firmware update
    cam.enc["main"]["honour"] = {"bitrate_kbps"}
    assert a.submit_probe(s["streams"], force=True) and a.wait_idle(5)
    assert "bitrate_kbps" not in s["onvifState"]["encoders"]["main"]["fields"]
    a.submit_video({"video1": {"bitRateVbrMax": 3_000_000}}, {"video1": {"bitRateVbrMax"}}, s["streams"])
    assert a.wait_idle(5)
    assert len(cam.sets) == 2 and cam.enc["main"]["br"] == 3000
    assert s["onvifState"]["encoders"]["main"]["fields"]["bitrate_kbps"]["status"] == "honoured"
    video = _reply(s)
    assert video["video1"]["validBitrateRangeMax"] == 4_096_000


def test_ignored_field_is_rechecked_after_the_recheck_time():
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    old = (now - timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
    fresh = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    state = {"optionsFp": "fp", "fields": {"bitrate_kbps": {"status": "ignored", "ts": old},
                                           "fps": {"status": "rejected", "ts": fresh},
                                           "gov_length": {"status": "honoured", "ts": fresh}}}
    week = 7 * 86400
    assert set(m.learned_blocks(state, "fp", week, now)) == {"fps"}
    assert m.learned_blocks(state, "other", week, now) == {}  # options changed: everything again
    merged = m.merge_fields(state, {"fps_range": (1.0, 30.0)}, "fp", None, week, now)
    assert "bitrate_kbps" not in merged and merged["fps"]["status"] == "rejected"


def test_switching_apply_off_reports_the_measured_stream_again():
    cam, s = tapo(), _settings(TAPO_STREAMS)
    _probe(cam, s)
    s["onvif"]["applySettings"] = False
    video = _reply(s)
    assert video["video1"]["validFpsValues"] == [15]
    assert (video["video1"]["validBitrateRangeMin"], video["video1"]["validBitrateRangeMax"]) == (32_000, 16_000_000)


# --------------------------------------------------------------------------- General IP3M-956E (Front Door)
FRONT_DOOR_000_OPTIONS = (  # GetVideoEncoderConfigurationOptions, 2026-11-29 (read-only probe), body only
    "<trt:GetVideoEncoderConfigurationOptionsResponse><trt:Options><tt:QualityRange><tt:Min>1</tt:Min><tt:Max>6</tt:Max></tt:QualityRange>"
    "<tt:JPEG><tt:ResolutionsAvailable><tt:Width>1920</tt:Width><tt:Height>1080</tt:Height></tt:ResolutionsAvailable>"
    "<tt:FrameRateRange><tt:Min>1</tt:Min><tt:Max>30</tt:Max></tt:FrameRateRange></tt:JPEG><tt:H264><tt:ResolutionsAvailable>"
    "<tt:Width>1920</tt:Width><tt:Height>1080</tt:Height></tt:ResolutionsAvailable><tt:GovLengthRange><tt:Min>1</tt:Min>"
    "<tt:Max>150</tt:Max></tt:GovLengthRange><tt:FrameRateRange><tt:Min>1</tt:Min><tt:Max>30</tt:Max></tt:FrameRateRange>"
    "<tt:EncodingIntervalRange><tt:Min>1</tt:Min><tt:Max>1</tt:Max></tt:EncodingIntervalRange><tt:H264ProfilesSupported>Main"
    "</tt:H264ProfilesSupported></tt:H264></trt:Options></trt:GetVideoEncoderConfigurationOptionsResponse>"
)


def test_front_door_real_options_have_no_bitrate_range():
    assert m.parse_encoder_options(_resp(FRONT_DOOR_000_OPTIONS), "H264", False) == {"fps_range": (1.0, 30.0), "gov_range": (1.0, 150.0)}


def test_front_door_with_onvif_offers_its_frame_rates_and_learns_the_bitrate():
    cam, s = front_door(), _settings(FRONT_DOOR_STREAMS)
    a = _probe(cam, s)
    st = s["onvifState"]
    assert set(st["channels"]) == {"video1", "video2"}  # Low (480x360, go2rtc's own) has no ONVIF profile
    assert st["encoders"]["000"]["options"] == {"bitrate_kbps": None, "fps": [1, 30], "gov_length": [1, 150]}
    video = _reply(s, protect={"video1": {"fps": 100}})
    v1, v2, v3 = video["video1"], video["video2"], video["video3"]
    assert v1["fps"] == 20 and v1["validFpsValues"][0] == 1 and v1["validFpsValues"][-1] == 30 and 20 in v1["validFpsValues"]
    assert v2["fps"] == 10 and v2["validFpsValues"][-1] == 20
    assert v3["fps"] == 10 and v3["validFpsValues"] == [10]  # measured, nobody can change it
    # no BitrateRange published: the generic range stays until the camera shows what it does
    assert (v1["validBitrateRangeMin"], v1["validBitrateRangeMax"]) == (32_000, 16_000_000)

    a.submit_video({"video1": {"bitRateVbrMax": 4_000_000, "fps": 15, "nMultiplier": 2}},
                   {"video1": {"bitRateVbrMax", "fps", "nMultiplier"}}, s["streams"])
    assert a.wait_idle(5)
    assert (cam.enc["000"]["br"], cam.enc["000"]["fps"], cam.enc["000"]["gov"]) == (4000, 15, 30)
    fields = st["encoders"]["000"]["fields"]
    assert {f: r["status"] for f, r in fields.items()} == {"bitrate_kbps": "honoured", "fps": "honoured", "gov_length": "honoured"}
    video = _reply(s, requested={"video1": {"fps": 15}})
    assert video["video1"]["fps"] == 15 and video["video1"]["validBitrateRangeMax"] == 16_000_000


def test_front_door_without_onvif_reports_the_measured_stream_as_fixed():
    s = _settings(FRONT_DOOR_STREAMS, apply=False)
    video = _reply(s, protect={"video1": {"fps": 100}})  # Protect stored the old 100 from r_frame_rate
    assert [video[v]["fps"] for v in cc.CHANNELS] == [20, 10, 10]
    assert [video[v]["validFpsValues"] for v in cc.CHANNELS] == [[20], [10], [10]]
    assert video["video1"]["maxFps"] == 20


def test_fps_change_pending_is_reported_as_asked_so_protect_does_not_undo_it():
    cam, s = front_door(), _settings(FRONT_DOOR_STREAMS)
    _probe(cam, s)
    video = _reply(s, requested={"video1": {"fps": 14}})  # not applied yet; 14 is not offered -> nearest offered
    assert video["video1"]["fps"] == 15


# --------------------------------------------------------------------------- synthetic cameras
def test_media2_odd_frame_rates_and_a_fixed_bitrate():
    cam = Camera({"enc.0": {"profile": "p0", "w": 2688, "h": 1520, "fps": 12.5, "br": 3000, "gov": 1, "codec": "H265",
                            "opts": {"br": (3000, 3000), "fps_list": "30 25 12.5 7", "gov": (1, 1)}}},
                 media2=True)
    s = _settings({"stream0": {"width": 2688, "height": 1520, "avgFps": 12.5}})
    _probe(cam, s)
    assert set(s["onvifState"]["encoders"]) == {"enc_0"}  # the token's dot is not a settings key separator
    v1 = _reply(s)["video1"]
    assert v1["validFpsValues"] == [7, 12.5, 25, 30] and v1["fps"] == 12.5
    assert v1["validBitrateRangeMin"] == v1["validBitrateRangeMax"] == v1["bitRateVbrMax"] == 3_000_000


def test_fractional_frame_rate_range():
    assert cc.fps_values_in_range(0.5, 7.5) == [1, 2, 3, 4, 5, 6, 7.5]
    assert cc.fps_values_in_range(5, 5) == [5]
    assert cc.fps_values_in_range(1, 60, current=13) == [1, 2, 3, 4, 5, 6, 8, 10, 12, 13, 15, 16, 20, 24, 25, 30, 50, 60]
    assert cc.fps_values_in_range(10, 5) == [] and cc.fps_values_in_range(None, 5) == []


def test_camera_that_faults_on_a_one_field_set_is_not_asked_again():
    cam = Camera({"v": {"profile": "p", "w": 1280, "h": 720, "fps": 25, "br": 2000, "gov": 50,
                        "opts": {"br": (500, 4000), "fps": (1, 25), "gov": (1, 100)}}}, fault_on_set=True)
    s = _settings({"stream0": {"width": 1280, "height": 720, "avgFps": 25}})
    a = _probe(cam, s)
    a.submit_video({"video1": {"bitRateVbrMax": 3_000_000}}, {"video1": {"bitRateVbrMax"}}, s["streams"])
    assert a.wait_idle(5)
    assert s["onvifState"]["encoders"]["v"]["fields"]["bitrate_kbps"]["status"] == "rejected"
    a.submit_video({"video1": {"bitRateVbrMax": 3_500_000}}, {"video1": {"bitRateVbrMax"}}, s["streams"])
    assert a.wait_idle(5)
    assert len(cam.sets) == 1
    v1 = _reply(s)["video1"]
    assert v1["validBitrateRangeMin"] == v1["validBitrateRangeMax"] == 2_000_000
    assert v1["fps"] == 25 and v1["validFpsValues"][-1] == 25  # fps was never tried: still offered


def test_a_fault_on_a_set_with_several_fields_teaches_nothing():
    before = {"bitrate_kbps": 2000.0, "fps": 25.0}
    learned = m.learn_from_set(before, {"bitrate_kbps": 3000, "fps": 10}, dict(before), False, True, "t")
    assert learned == {}
    assert m.learn_from_set(before, {"fps": 10}, dict(before), False, False, "t") == {}  # timeout, not a fault


def test_unlimited_bitrate_is_never_reported_as_fixed():
    enc = {"current": {"bitrate_kbps": 0, "fps": 30}, "options": {"bitrate_kbps": [64, 8192], "fps": [1, 30]},
           "fields": {"bitrate_kbps": {"status": "ignored"}}}
    caps = cc.onvif_caps("video1", {"drivenBy": "video1"}, enc)
    assert "validBitrateRangeMin" not in caps or caps["validBitrateRangeMin"] != caps.get("validBitrateRangeMax")


def test_measured_caps():
    assert cc.measured_fps({"fps": 100.0, "avgFps": 20.0}) == 20
    assert cc.measured_fps({"fps": 15.0, "avgFps": None}) == 15
    assert cc.measured_fps({}) is None and cc.measured_caps(None) == {}
    assert cc.measured_caps({"avgFps": 15.167, "bitrate": 2_500_000}) == {
        "fps": 15, "maxFps": 15, "validFpsValues": [15],
        "bitRateVbrMax": 2_500_000, "validBitrateRangeMin": 2_500_000, "validBitrateRangeMax": 2_500_000}


# --------------------------------------------------------------------------- through the Protect handler
def test_change_video_settings_reply_carries_the_learned_ranges():
    from test_onvif_settings import _handler, _msg  # tests/ is on sys.path (pytest rootdir-less import)

    cam, s = tapo(), _settings(TAPO_STREAMS)
    a = _probe(cam, s)
    a.submit_video({"video1": {"bitRateVbrMax": 1_500_000}}, {"video1": {"bitRateVbrMax"}}, s["streams"])
    assert a.wait_idle(5)
    m._APPLIERS.pop(id(s), None)
    m.get_applier(s, LOG, backend_factory=lambda: OnvifSettingsBackend(cam, LOG, ["/onvif/service"]))
    h = _handler(s)
    h._persist_incoming_payload = lambda fn, p: s.update({f"lastReceived.{fn}": p})

    async def ensure_ingest():
        return True

    h.driver.ensure_ingest = ensure_ingest
    sets_before = len(cam.sets)
    asyncio.run(h.on_change_video_settings(None, _msg("ChangeVideoSettings", {"video": {
        "video1": {"bitRateVbrMax": 1_500_000, "fps": 15, "nMultiplier": 5},
        "video2": {"bitRateVbrMax": None, "fps": 15}, "video3": {"fps": 15}}})))
    v = h.protocol.sent[-1]["payload"]["video"]
    assert v["video1"]["validBitrateRangeMin"] == v["video1"]["validBitrateRangeMax"] == v["video1"]["bitRateVbrMax"] == 1_228_000
    assert v["video1"]["validFpsValues"] == [15] and v["video2"]["validBitrateRangeMax"] == 512_000
    assert m._APPLIERS[id(s)][1].wait_idle(5)
    assert len(cam.sets) == sets_before  # learned: the C210 is not asked again
    m._APPLIERS.pop(id(s), None)


# --------------------------------------------------------------------------- PTZ defaults
def test_ptz_defaults_are_camera_neutral():
    c = OnvifPtz.from_settings({"host": "192.0.2.5", "username": "u", "password": "p"})
    assert (c.port, c.profile, c.path) == (80, None, None)


def test_ptz_discovers_service_path_and_ptz_profile():
    cam = front_door()
    cam.ptz_profile = "MediaProfile001"
    c = OnvifPtz.from_settings({"host": "192.0.2.5", "username": "u", "password": "p"})
    c.discover(cam)
    assert c.path == "/onvif/media_ptz" and c.profile == "MediaProfile001"
    assert all(op.startswith("Get") for op in cam.calls)


def test_ptz_keeps_explicit_tapo_settings_and_only_looks_up_the_path():
    cam = tapo()
    c = OnvifPtz.from_settings({"host": "192.0.2.5", "port": 2020, "profile": "profile_1", "username": "u", "password": "p"})
    assert (c.port, c.profile) == (2020, "profile_1")
    c.discover(cam)  # /onvif/device_service answers 404 on the C210; /onvif/service has GetServices
    assert c.path == "/onvif/service" and set(cam.calls) == {"GetServices"}  # no GetProfiles: profile is given
    full = OnvifPtz.from_settings({"host": "h", "port": 2020, "profile": "profile_1", "path": "/onvif/service",
                                   "username": "u", "password": "p"})
    full.discover(object())  # nothing to look up: no call at all
    assert full.path == "/onvif/service"


def test_ptz_profile_choice_media2_and_without_ptz_config():
    cam = Camera({"e": {"profile": "Main", "w": 1920, "h": 1080, "fps": 25, "br": 4096, "gov": 50, "opts": {"gov": (1, 1), "fps_list": "25"}},
                  "f": {"profile": "Sub", "w": 640, "h": 360, "fps": 25, "br": 512, "gov": 50, "opts": {"gov": (1, 1), "fps_list": "25"}}},
                 media2=True, ptz_profile="Sub", device_paths=("/onvif/device_service",))
    c = OnvifPtz(host="h", username="u", password="p")
    c.discover(cam)
    assert c.profile == "Sub"
    assert pick_ptz_profile([{"token": "A"}, {"token": "B"}]) == "A"
    assert pick_ptz_profile([]) is None


def test_ptz_discovery_failure_is_an_onvif_error():
    from Unifi.drivers.onvif_ptz import OnvifError

    cam = Camera({}, device_paths=("/elsewhere",))
    with pytest.raises(OnvifError):
        OnvifPtz(host="h", username="u", password="p").discover(cam)
