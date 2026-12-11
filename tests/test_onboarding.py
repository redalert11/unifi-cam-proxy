"""Onboarding wizard (Web/onboarding.py, Web/onboarding_api.py): ONVIF answers -> plan -> go2rtc
streams -> settings. The XML is trimmed from a Tapo C210 (ONVIF on port 2020) probed 2026-11-28."""
import json
from types import SimpleNamespace

import pytest
import yaml
from fastapi import HTTPException

from Web import onboarding as ob
from Web.onboarding_api import build_router

ENV = '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:tt="http://www.onvif.org/ver10/schema" ' \
      'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" xmlns:tds="http://www.onvif.org/ver10/device/wsdl" ' \
      'xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl" xmlns:timg="http://www.onvif.org/ver20/imaging/wsdl" ' \
      'xmlns:tev="http://www.onvif.org/ver10/events/wsdl" xmlns:wstop="http://docs.oasis-open.org/wsn/t-1" ' \
      'xmlns:tns1="http://www.onvif.org/ver10/topics" xmlns:tmd="http://www.onvif.org/ver10/deviceIO/wsdl"><s:Body>{}</s:Body></s:Envelope>'


def profile(token, name, enc, w, h, ptz=True):
    return (f'<trt:Profiles fixed="true" token="{token}"><tt:Name>{name}</tt:Name>'
            '<tt:VideoSourceConfiguration token="vsconf"><tt:Name>VideoSourceConfig</tt:Name><tt:SourceToken>raw_vs1</tt:SourceToken></tt:VideoSourceConfiguration>'
            '<tt:AudioSourceConfiguration token="asconf"><tt:SourceToken>raw_as1</tt:SourceToken></tt:AudioSourceConfiguration>'
            f'<tt:VideoEncoderConfiguration token="{token}_enc"><tt:Name>VideoEncoder</tt:Name><tt:Encoding>{enc}</tt:Encoding>'
            f'<tt:Resolution><tt:Width>{w}</tt:Width><tt:Height>{h}</tt:Height></tt:Resolution><tt:Quality>5</tt:Quality>'
            '<tt:RateControl><tt:FrameRateLimit>15</tt:FrameRateLimit><tt:EncodingInterval>1</tt:EncodingInterval><tt:BitrateLimit>1228</tt:BitrateLimit></tt:RateControl>'
            '<tt:H264><tt:GovLength>25</tt:GovLength><tt:H264Profile>Main</tt:H264Profile></tt:H264></tt:VideoEncoderConfiguration>'
            '<tt:AudioEncoderConfiguration token="microphone"><tt:Name>AudioEncoder_1</tt:Name><tt:Encoding>G711</tt:Encoding>'
            '<tt:Bitrate>65536</tt:Bitrate><tt:SampleRate>8000</tt:SampleRate></tt:AudioEncoderConfiguration>'
            + ('<tt:PTZConfiguration token="PTZTOKEN"><tt:Name>PTZ</tt:Name><tt:NodeToken>PTZNODETOKEN</tt:NodeToken></tt:PTZConfiguration>' if ptz else '')
            + '</trt:Profiles>')


SVC = 'http://192.0.2.50:2020/onvif/service'
TAPO = {
    "GetDeviceInformation": '<tds:GetDeviceInformationResponse><tds:Manufacturer>tp-link</tds:Manufacturer><tds:Model>Tapo C210</tds:Model>'
                            '<tds:FirmwareVersion>1.1.1 Build 241224</tds:FirmwareVersion><tds:SerialNumber>x</tds:SerialNumber>'
                            '<tds:HardwareId>3.0</tds:HardwareId></tds:GetDeviceInformationResponse>',
    "GetServices": '<tds:GetServicesResponse>' + ''.join(
        f'<tds:Service><tds:Namespace>{ns}</tds:Namespace><tds:XAddr>{SVC}</tds:XAddr><tds:Capabilities>{caps}</tds:Capabilities></tds:Service>'
        for ns, caps in [
            (ob.NS_DEVICE, ''), (ob.NS_MEDIA, ''), (ob.NS_EVENTS, ''), (ob.NS_IMAGING, ''), (ob.NS_PTZ, ''),
            (ob.NS_DEVICEIO, '<tmd:Capabilities VideoSources="1" AudioSources="1" AudioOutputs="1"/>')]) + '</tds:GetServicesResponse>',
    "GetProfiles": '<trt:GetProfilesResponse>' + profile("profile_1", "mainStream", "H264", 2304, 1296)
                   + profile("profile_2", "minorStream", "H264", 1280, 720) + profile("profile_3", "jpegStream", "JPEG", 640, 360)
                   + '</trt:GetProfilesResponse>',
    "GetNodes": '<tptz:GetNodesResponse><tptz:PTZNode token="PTZNODETOKEN"><tt:Name>PTZNODE</tt:Name><tt:SupportedPTZSpaces>'
                '<tt:AbsolutePanTiltPositionSpace/><tt:RelativePanTiltTranslationSpace/><tt:ContinuousPanTiltVelocitySpace/><tt:PanTiltSpeedSpace/>'
                '</tt:SupportedPTZSpaces><tt:MaximumNumberOfPresets>8</tt:MaximumNumberOfPresets><tt:HomeSupported>false</tt:HomeSupported>'
                '</tptz:PTZNode></tptz:GetNodesResponse>',
    "GetStatus": '<tptz:GetStatusResponse><tptz:PTZStatus><tt:Position><tt:PanTilt x="-0.13" y="-0.57" space="x"/></tt:Position>'
                 '</tptz:PTZStatus></tptz:GetStatusResponse>',
    "GetImagingSettings": '<timg:GetImagingSettingsResponse><timg:ImagingSettings><tt:Brightness>50</tt:Brightness>'
                          '<tt:ColorSaturation>50</tt:ColorSaturation><tt:Contrast>50</tt:Contrast><tt:Sharpness>50</tt:Sharpness>'
                          '</timg:ImagingSettings></timg:GetImagingSettingsResponse>',
    "GetAudioOutputs": '<trt:GetAudioOutputsResponse><trt:AudioOutputs></trt:AudioOutputs></trt:GetAudioOutputsResponse>',
    "GetAudioOutputConfigurations": '<trt:GetAudioOutputConfigurationsResponse></trt:GetAudioOutputConfigurationsResponse>',
    "GetEventProperties": '<tev:GetEventPropertiesResponse><wstop:TopicSet><tns1:RuleEngine>'
                          '<tns1:CellMotionDetector><tns1:Motion wstop:topic="true"><tt:MessageDescription/></tns1:Motion></tns1:CellMotionDetector>'
                          '<tns1:PeopleDetector><tns1:People wstop:topic="true"/></tns1:PeopleDetector>'
                          '</tns1:RuleEngine></wstop:TopicSet></tev:GetEventPropertiesResponse>',
}


class FakeClient:
    def __init__(self, answers, fail=(), **kw):
        self.answers, self.fail, self.calls, self.kw = answers, set(fail), [], kw

    def endpoint(self, path):
        return f"http://{self.kw.get('host', '192.0.2.50')}:{self.kw.get('port', 2020)}{path}"

    def request(self, url, ns, op, inner=""):
        self.calls.append((url, op, inner))
        if op in self.fail or op not in self.answers and op != "GetStreamUri":
            raise RuntimeError(f"500 Server Error for {op}")
        if op == "GetStreamUri":
            n = "1" if "profile_1" in inner else "2"
            return ENV.format(f'<trt:GetStreamUriResponse><trt:MediaUri><tt:Uri>rtsp://192.0.2.50:554/stream{n}</tt:Uri></trt:MediaUri></trt:GetStreamUriResponse>')
        return ENV.format(self.answers[op])


def tapo_probe(**over):
    answers = {**TAPO, **over}
    return ob.probe_onvif("192.0.2.50:2020", "user", "secret", client_factory=lambda **kw: FakeClient(answers, **kw))


# ---------------------------------------------------------------- discovery
def test_discovery_lists_cameras_and_what_uses_them():
    raw = [
        {"from": "192.0.2.50", "xaddrs": ["http://192.0.2.50:2020/onvif/device_service"],
         "scopes": ["onvif://www.onvif.org/name/C210", "onvif://www.onvif.org/hardware/C210", "onvif://www.onvif.org/Profile/Streaming"]},
        {"from": "192.0.2.42", "xaddrs": ["http://192.0.2.42/onvif/device_service"],
         "scopes": ["onvif://www.onvif.org/name/General", "onvif://www.onvif.org/hardware/IP3M-956E", "onvif://www.onvif.org/Profile/Q/Operational"]},
    ]
    config = {"streams": {"PTZ": ["tapo://admin:HASH@192.0.2.50?subtype=0"], "PTZ_sub": "tapo://admin:HASH@192.0.2.50?subtype=1",
                          "SIM_TestPattern": "exec:ffmpeg -i x {output}"}}
    files = [("00005E005302_Settings.json", {"name": "Driveway", "streams": {"stream0": {"go2rtcChannel": "PTZ"}},
                                              "ptz": {"host": "192.0.2.50"}})]
    in_use = ob.hosts_in_use(config, files)
    assert in_use == {"192.0.2.50": ["Driveway", "stream PTZ_sub"]}
    devices = ob.discovered_devices(raw, in_use)
    assert [d["address"] for d in devices] == ["192.0.2.42", "192.0.2.50:2020"]
    assert devices[0]["hardware"] == "IP3M-956E" and devices[0]["profiles"] == ["Q"] and devices[0]["inUse"] == []
    assert devices[1]["name"] == "C210" and devices[1]["port"] == 2020 and devices[1]["inUse"] == ["Driveway", "stream PTZ_sub"]


# ---------------------------------------------------------------- probe
def test_probe_reads_tapo_abilities_without_credentials_in_the_result():
    r = tapo_probe()
    assert r["device"] == {"manufacturer": "tp-link", "model": "Tapo C210", "firmware": "1.1.1 Build 241224", "hardware": "3.0", "tapo": True}
    main, sub, jpeg = r["profiles"]
    assert (main["width"], main["height"], main["fps"], main["govLength"], main["uri"]) == (2304, 1296, 15, 25, "rtsp://192.0.2.50:554/stream1")
    assert main["audio"] == {"encoding": "G711", "sampleRate": 8000, "bitrate": 65536}
    assert jpeg["encoding"] == "JPEG" and jpeg["uri"] is None  # no GetStreamUri for JPEG profiles
    assert r["ptz"]["works"] and r["ptz"]["profile"] == "profile_1" and r["ptz"]["path"] == "/onvif/service" and r["ptz"]["port"] == 2020
    assert r["ptz"]["node"]["presets"] == 8 and r["ptz"]["node"]["continuous"] and not r["ptz"]["node"]["zoom"]
    assert r["imaging"]["settings"] == {"brightness": 50, "contrast": 50, "saturation": 50, "sharpness": 50}
    assert r["audioIn"]["supported"] and r["audioIn"]["encoding"] == "G711"
    # deviceIO says one output, but there is no ONVIF audio output configuration: no back-channel
    assert r["audioOut"] == {"supported": False, "outputs": 0, "configurations": 0, "deviceIoOutputs": 1, "backchannel": False}
    assert r["events"]["topics"] == ["RuleEngine/CellMotionDetector/Motion", "RuleEngine/PeopleDetector/People"]
    assert "secret" not in json.dumps(r)


def test_probe_ptz_not_working_and_refused_credentials():
    r = tapo_probe(GetStatus='<tptz:GetStatusResponse/>')
    assert r["ptz"]["supported"] and not r["ptz"]["works"] and "position" in r["ptz"]["reason"]

    def refuse(**kw):
        return FakeClient({}, fail={"GetDeviceInformation"}, **kw)
    with pytest.raises(ob.ProbeError):
        ob.probe_onvif("192.0.2.50:2020", "u", "bad", client_factory=refuse)


def test_probe_urls_with_ffprobe_and_tapo():
    out = json.dumps({"format": {"format_name": "rtsp"}, "streams": [
        {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "r_frame_rate": "20/1", "avg_frame_rate": "20/1"},
        {"codec_type": "audio", "codec_name": "aac", "sample_rate": "16000", "channels": 1}]})
    cmds = []

    def runner(cmd, **kw):
        cmds.append(cmd)
        return SimpleNamespace(returncode=0, stdout=out, stderr="")
    r = ob.probe_urls(["rtsp://u:p@198.51.100.5/main", "tapo://admin:x@198.51.100.5?subtype=1"],
                      prober=lambda url: ob.ffprobe_summary(url, runner=runner))
    assert cmds == [["ffprobe", "-v", "error", "-show_streams", "-show_format", "-print_format", "json",
                     "-rtsp_transport", "tcp", "rtsp://u:p@198.51.100.5/main"]]
    a, b = r["profiles"]
    assert (a["encoding"], a["width"], a["fps"], a["uri"]) == ("H264", 1920, 20, "rtsp://198.51.100.5/main")
    assert b["width"] is None and b["uri"] == "tapo://198.51.100.5?subtype=1" and "after" in b["note"]
    assert r["audioIn"]["supported"] and r["host"] == "198.51.100.5"
    assert "u:p" not in json.dumps(r)


# ---------------------------------------------------------------- plan
def test_plan_for_tapo_picks_two_sizes_derives_low_and_chooses_g4_ptz():
    plan = ob.make_plan(tapo_probe())
    assert plan["channels"] == ["p:profile_1", "p:profile_2"]  # JPEG profile is not a Protect stream
    assert plan["derive"] == [{"width": 640, "height": 360, "fps": 15}]
    assert plan["model"] == "UVC_G4_PTZ" and plan["ptz"] and plan["frigate"] and plan["mic"]


def test_plan_for_fixed_camera_is_g4_dome_and_dedupes_sizes():
    probe = {"profiles": [
        {"token": "a", "encoding": "H264", "width": 1280, "height": 720, "uri": "rtsp://c/a"},
        {"token": "b", "encoding": "H264", "width": 2560, "height": 1440, "uri": "rtsp://c/b"},
        {"token": "c", "encoding": "H264", "width": 1280, "height": 720, "uri": "rtsp://c/c"},
        {"token": "d", "encoding": "H264", "width": 640, "height": 480, "uri": "rtsp://c/d"},
        {"token": "e", "encoding": "H264", "width": 320, "height": 240, "uri": "rtsp://c/e"},
    ], "ptz": {"supported": False, "works": False}}
    plan = ob.make_plan(probe)
    assert plan["channels"] == ["p:b", "p:a", "p:d"] and plan["derive"] == []
    assert plan["model"] == "UVC_G4_DOME" and not plan["ptz"] and not plan["mic"]


def test_derived_sizes_keep_aspect_and_stay_below_the_smallest():
    assert ob.derived_sizes(1280, 720, 2) == [(640, 360)]
    assert ob.derived_sizes(1920, 1080, 1) == [(1280, 720), (640, 360)]
    assert ob.derived_sizes(640, 480, 2) == [(480, 360)]
    assert ob.derived_sizes(None, None, 1) == []


def test_plan_reuses_streams_that_already_read_the_camera():
    probe = tapo_probe()
    sources = {"PTZ": ["tapo://admin:HASH@192.0.2.50?subtype=0"], "PTZ_sub": ["tapo://admin:HASH@192.0.2.50?subtype=1"]}
    existing = ob.match_existing(sources, probe["profiles"])
    assert existing == {"PTZ": "profile_1", "PTZ_sub": "profile_2"}
    plan = ob.make_plan(probe, existing)
    assert plan["channels"] == ["e:PTZ", "e:PTZ_sub"] and plan["derive"][0]["width"] == 640
    rtsp = ob.match_existing({"cam": ["rtsp://u:p@192.0.2.50:554/stream2#backchannel=0"],
                              "onv": ["onvif://u:p@192.0.2.50:2020?subtype=profile_1"], "other": ["rtsp://u:p@192.0.2.50/x"]},
                             probe["profiles"])
    assert rtsp == {"cam": "profile_2", "onv": "profile_1", "other": None}


# ---------------------------------------------------------------- go2rtc streams
def test_go2rtc_streams_add_credentials_reuse_existing_and_derive_low():
    out = ob.go2rtc_streams("Front Door", [{"uri": "rtsp://192.0.2.9:554/stream1"}, {"existing": "PTZ_sub"}],
                            [{"width": 640, "height": 360, "fps": 15}], "admin", "p@ss:word")
    assert [s["name"] for s in out] == ["Front_Door", "PTZ_sub", "Front_Door_low"]
    assert out[0]["src"] == "rtsp://admin:p%40ss%3Aword@192.0.2.9:554/stream1"
    assert out[1]["src"] is None and out[1]["role"] == "Medium"
    low = out[2]["src"]
    assert low.startswith("exec:ffmpeg ") and "rtsp://127.0.0.1:8554/PTZ_sub?video&audio" in low
    assert "-g 15" in low and "scale=640:360" in low and low.endswith("-f rtsp {output}") and out[2]["derived"]
    # URLs typed with credentials (or tapo://) are used as they are
    typed = ob.go2rtc_streams("X", [{"uri": "rtsp://a:b@h/s"}, {"uri": "tapo://admin:H@h?subtype=1"}], [], "admin", "pw")
    assert [s["src"] for s in typed] == ["rtsp://a:b@h/s", "tapo://admin:H@h?subtype=1"]
    with pytest.raises(ValueError):
        ob.go2rtc_streams("", [{"uri": "rtsp://h/s"}], [])


def test_tapo_streams_through_tapo_source_when_the_app_password_is_given():
    import hashlib
    digest = hashlib.sha256(b"cloud pw").hexdigest().upper()
    out = ob.go2rtc_streams("C210", [{"uri": "rtsp://192.0.2.50:554/stream1", "tapo": 0},
                                     {"uri": "rtsp://192.0.2.50:554/stream2", "tapo": 1}], [], "onvif", "pw", "cloud pw")
    assert [s["src"] for s in out] == [f"tapo://admin:{digest}@192.0.2.50?subtype=0", f"tapo://admin:{digest}@192.0.2.50?subtype=1"]
    # without the app password: the camera's RTSP with its ONVIF account
    plain = ob.go2rtc_streams("C210", [{"uri": "rtsp://192.0.2.50:554/stream1", "tapo": 0}], [], "onvif", "pw")
    assert plain[0]["src"] == "rtsp://onvif:pw@192.0.2.50:554/stream1"
    # and the reuse matcher maps them back to the profiles
    assert ob.match_existing({"C210": [out[0]["src"]], "C210_sub": [out[1]["src"]]}, tapo_probe()["profiles"]) == \
        {"C210": "profile_1", "C210_sub": "profile_2"}


def test_merge_streams_refuses_a_name_used_for_another_source():
    cfg = {"api": {"listen": ":1984"}, "streams": {"Driveway": "rtsp://old/x"}}
    with pytest.raises(ValueError):
        ob.merge_streams(cfg, {"Driveway": "rtsp://new/x"})
    same = ob.merge_streams(cfg, {"Driveway": "rtsp://old/x", "Driveway_sub": "rtsp://old/y"})
    assert same == {"api": {"listen": ":1984"}, "streams": {"Driveway": "rtsp://old/x", "Driveway_sub": "rtsp://old/y"}}


# ---------------------------------------------------------------- settings
def summary(w, h, codec="h264"):
    return {"container": "flv", "video": {"codec": codec, "width": w, "height": h, "r_frame_rate": {"value": 15.0}}, "audio": {}}


def test_order_channels_by_measured_width():
    chans, warnings = ob.order_channels([{"name": "low", "summary": summary(640, 360)}, {"name": "hi", "summary": summary(2304, 1296)},
                                         {"name": "mid", "summary": summary(1280, 720)}])
    assert [c["name"] for c in chans] == ["hi", "mid", "low"] and warnings == []
    chans, warnings = ob.order_channels([{"name": "a", "summary": summary(1280, 720)}, {"name": "b", "summary": {}}])
    assert [c["name"] for c in chans] == ["a", "b", "b"] and len(warnings) == 2


def test_build_camera_settings_for_a_ptz_camera():
    chans = [{"name": "Cam", "summary": summary(2304, 1296)}, {"name": "Cam_sub", "summary": summary(1280, 720)},
             {"name": "Cam_low", "summary": summary(640, 360)}]
    s = ob.build_camera_settings("UVC_G4_PTZ", "00:00:5E:00:53:FF", "UVC.S5L.v5.5.51", chans, name="Cam", mic=True, frigate=True,
                                 ptz={"host": "192.0.2.50", "port": 2020, "path": "/onvif/service", "profile": "profile_1",
                                      "username": "u", "password": "p"})
    assert s["device"]["marketName"] == "UVC_G4_PTZ" and s["device"]["sysid"] == "0xa564" and s["device"]["mac"] == "00:00:5E:00:53:FF"
    assert s["device"]["features"] == {"mic": True, "speaker": False, "audioCodecs": ["aac", "opus"],
                                       "opusSampleRates": [12000, 16000, 24000], "adjustableSpeakerVolume": False}
    assert [s["streams"][f"stream{i}"]["go2rtcChannel"] for i in range(3)] == ["Cam", "Cam_sub", "Cam_low"]
    assert s["streams"]["stream2"]["width"] == 640 and s["streams"]["stream0"]["streamUrl"] == "http://127.0.0.1:1984/api/stream.flv?src=Cam"
    assert s["name"] == "Cam" and s["frigate"] == {"enabled": True} and s["management"]["canAdopt"] is True
    assert s["ptz"] == {"backend": "onvif", "host": "192.0.2.50", "port": 2020, "path": "/onvif/service",
                        "profile": "profile_1", "username": "u", "password": "p"}
    fixed = ob.build_camera_settings("UVC_G4_DOME", "00:00:5E:00:53:E1", "", chans)
    assert "ptz" not in fixed and fixed["frigate"] == {"enabled": False} and fixed["device"]["features"]["mic"] is False


# ---------------------------------------------------------------- API
class FakeGo2rtc:
    def __init__(self, content):
        self.content, self.reloaded = content, 0

    def read_config(self):
        return self.content

    def write_config(self, content):
        self.content = content

    def reload(self):
        self.reloaded += 1


def _endpoint(router, path, method):
    for r in router.routes:
        if r.path == path and method in r.methods:
            return r.endpoint
    raise AssertionError(f"{method} {path} not found")


@pytest.fixture
def api(tmp_path):
    g = FakeGo2rtc(yaml.safe_dump({"streams": {"PTZ": ["tapo://admin:HASH@192.0.2.50?subtype=0"],
                                               "PTZ_sub": ["tapo://admin:HASH@192.0.2.50?subtype=1"]}}))
    (tmp_path / "00005E005302_Settings.json").write_text(json.dumps({"name": "Driveway", "streams": {"stream0": {"go2rtcChannel": "PTZ"}}}))
    router = build_router(tmp_path, g, discover=lambda timeout, in_use: [{"inUse": in_use}],
                          probe_onvif=lambda a, u, p: tapo_probe(), probe_urls=lambda urls: ob.probe_urls(urls, prober=lambda u: {}),
                          new_mac=lambda: "00:00:5E:00:53:55", firmware=lambda: "UVC.S5L.v5.5.51")
    return SimpleNamespace(dir=tmp_path, go2rtc=g, router=router)


def test_api_discover_and_probe(api):
    assert _endpoint(api.router, "/api/onboarding/discover", "GET")()["devices"][0]["inUse"]["192.0.2.50"] == ["Driveway", "stream PTZ_sub"]
    r = _endpoint(api.router, "/api/onboarding/probe", "POST")({"address": "192.0.2.50:2020", "username": "u", "password": "secret"})
    assert r["inUse"] == ["Driveway", "stream PTZ_sub"]
    assert r["plan"]["channels"] == ["e:PTZ", "e:PTZ_sub"] and r["plan"]["model"] == "UVC_G4_PTZ"
    assert "HASH" not in json.dumps(r) and "secret" not in json.dumps(r)
    with pytest.raises(HTTPException) as exc:
        _endpoint(api.router, "/api/onboarding/probe", "POST")({})
    assert exc.value.status_code == 400


def test_api_streams_then_settings(api):
    add = _endpoint(api.router, "/api/onboarding/streams", "POST")
    res = add({"name": "Tapo Test", "channels": [{"existing": "PTZ"}, {"existing": "PTZ_sub"}],
               "derive": [{"width": 640, "height": 360, "fps": 15}], "username": "u", "password": "p"})
    assert [(s["name"], s["role"], s["added"]) for s in res["streams"]] == [("PTZ", "High", False), ("PTZ_sub", "Medium", False),
                                                                           ("Tapo_Test_low", "Low", True)]
    cfg = yaml.safe_load(api.go2rtc.content)
    assert set(cfg["streams"]) == {"PTZ", "PTZ_sub", "Tapo_Test_low"} and api.go2rtc.reloaded == 1
    assert "HASH" not in json.dumps(res)
    # same request again: nothing new, no reload; another source under the same name: refused
    add({"name": "Tapo Test", "channels": [{"existing": "PTZ"}, {"existing": "PTZ_sub"}], "derive": [{"width": 640, "height": 360, "fps": 15}]})
    assert api.go2rtc.reloaded == 1
    with pytest.raises(HTTPException) as exc:
        add({"name": "PTZ", "channels": [{"uri": "rtsp://192.0.2.50:554/stream1"}]})
    assert exc.value.status_code == 409
    with pytest.raises(HTTPException) as exc:
        add({"name": "X", "channels": [{"existing": "nope"}]})
    assert exc.value.status_code == 400

    out = _endpoint(api.router, "/api/onboarding/settings", "POST")({
        "name": "Tapo_Test", "model": "UVC_G4_PTZ", "mic": True, "frigate": True,
        "streams": [{"name": "Tapo_Test_low", "summary": summary(640, 360)}, {"name": "PTZ", "summary": summary(2304, 1296)},
                    {"name": "PTZ_sub", "summary": summary(1280, 720)}],
        "ptz": {"host": "192.0.2.50", "port": 2020, "path": "/onvif/service", "profile": "profile_1", "username": "u", "password": "p"}})
    assert out["filename"] == "00005E005355_Settings.json" and out["ptz"] and out["frigate"] and out["warnings"] == []
    assert [(c["label"], c["stream"]) for c in out["channels"]] == [("High", "PTZ"), ("Medium", "PTZ_sub"), ("Low", "Tapo_Test_low")]
    assert '"p"' not in json.dumps(out)
    data = json.loads((api.dir / out["filename"]).read_text())
    assert data["device"]["firmwareVersion"] == "UVC.S5L.v5.5.51" and data["ptz"]["profile"] == "profile_1"
    with pytest.raises(HTTPException) as exc:  # same MAC again
        _endpoint(api.router, "/api/onboarding/settings", "POST")({"model": "UVC_G4_PTZ", "streams": [{"name": "PTZ", "summary": summary(1, 1)}]})
    assert exc.value.status_code == 409
