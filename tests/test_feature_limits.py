"""A camera tells Protect only what the Bridge can do (docs/settings-honesty.md, "Answers from Protect 7.3.74")."""
import asyncio
import copy
import json
import logging

import pytest

from Unifi import feature_limits
from Unifi.feature_limits import apply_feature_limits
from Unifi.wss_manager import WssProtocol
from Web.onboarding import camera_features

NO = {
    "privacyMask": False, "hdr": False, "videoMode": ["default"], "videoCodecs": ["h264"], "clarityZones": None,
    "excludeZone": None, "maxScaleDownLevel": None, "downScaleLevels": [], "verticalFlip": False,
    "horizontalFlip": False, "touchFocus": False, "ledStatus": False, "ldc": False, "magicZoom": False,
}

# A G4 Dome's list (HELLO_FEATURES at commit cf413d2), with "yes" for everything that is refused.
G4_DOME = {
    "accelerometer": True, "adjustableIR": False, "adjustableSpeakerVolume": False, "aec": ["fullband"],
    "audioCodecs": ["aac", "opus"], "clarityZones": {"maxZones": 16, "rectangleOnly": False},
    "excludeZone": {"maxZones": 16, "rectangleOnly": True}, "hdr": True, "ldc": True, "ledIR": True,
    "ledStatus": True, "magicZoom": True, "maxScaleDownLevel": 1, "downScaleLevels": [1], "mic": True,
    "motionDetect": ["enhanced"], "opticalZoom": False, "opusSampleRates": [12000, 16000, 24000, 48000],
    "privacyMask": True, "privacyMasks": {"maxZones": 16, "rectangleOnly": False}, "ptz": False,
    "smartDetect": ["person", "vehicle", "animal", "lineCrossing", "tamper", "alrmSmoke", "alrmSpeak"],
    "speaker": True, "touchFocus": True, "verticalFlip": True, "horizontalFlip": True,
    "videoCodecs": ["h264", "h265", "mjpg"], "videoMode": ["default", "highFps", "sport", "slowShutter"],
    "videoModeMaxFps": [24, 48, 24, 20],
}


class Settings(dict):
    def get(self, key, default=None):
        node = self
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node


class Socket:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def cam(features, **extra):
    return Settings(device={"mac": "00:00:5E:00:53:E1", "features": copy.deepcopy(features)}, **extra)


def protocol(settings):
    p = WssProtocol.__new__(WssProtocol)
    p.settings = settings
    return p


def sent_features(settings):
    """(hello's features, EventFeatureFlagsUpdated's payload), as they go over the wire."""
    p = protocol(settings)
    p.minimal_mode = False
    p.log = logging.getLogger("test")
    p.log_filter = type("Quiet", (), {"log": lambda *a: None})()
    p.tcp_out_log = None
    p._raw_dump = lambda *a: None
    p._next_msg_id = lambda: 1
    ws = Socket()

    async def run():
        await p.send_hello(ws)
        await p.send_feature_flags_updated(ws)

    asyncio.run(run())
    hello, update = ws.sent
    assert hello["functionName"] == "ubnt_avclient_hello"
    assert update["functionName"] == "EventFeatureFlagsUpdated"
    return hello["payload"]["features"], update["payload"]


@pytest.mark.parametrize("features", [G4_DOME, camera_features(mic=True), camera_features(mic=False), {}],
                         ids=["g4-dome", "wizard-mic", "wizard-no-mic", "none-stored"])
def test_hello_and_update_say_no_alike(features):
    hello, update = sent_features(cam(features))
    assert hello == update
    for key, value in NO.items():
        assert key in hello and hello[key] == value, key
    assert "privacyMasks" not in hello
    assert "tamper" not in hello.get("smartDetect", [])


def test_other_keys_of_a_full_list_are_unchanged():
    hello, _ = sent_features(cam(G4_DOME))
    untouched = set(G4_DOME) - set(NO) - {"privacyMasks", "smartDetect"}
    assert {k: hello[k] for k in untouched} == {k: G4_DOME[k] for k in untouched}
    assert hello["smartDetect"] == ["person", "vehicle", "animal", "lineCrossing", "alrmSmoke", "alrmSpeak"]


@pytest.mark.parametrize("stored", [G4_DOME, camera_features(mic=True)], ids=["g4-dome", "wizard"])
def test_detection_package_ptz_mic_and_speaker_are_unchanged(stored, monkeypatch):
    settings = cam(stored, frigate={"enabled": True}, package={"enabled": True},
                   ptz={"backend": "onvif"}, talkback={"sendCodec": "PCMA/8000"})
    limited = protocol(settings)._camera_features()
    monkeypatch.setattr(feature_limits, "apply_feature_limits", lambda features, settings: features)
    plain = protocol(settings)._camera_features()

    assert limited["smartDetect"] == [t for t in plain["smartDetect"] if t != "tamper"]
    for key in ("person", "package", "packageMaincam", "lineCrossing", "alrmSmoke"):
        assert key in limited["smartDetect"]
    for key in ("mic", "speaker", "audioCodecs", "opusSampleRates", "adjustableSpeakerVolume",
                "ptz", "opticalZoom", "presetTour", "pan", "tilt", "zoom", "focus"):
        assert limited[key] == plain[key], key
    assert limited["ptz"] is True and limited["speaker"] is True and limited["mic"] is True


def test_the_settings_file_is_not_changed():
    settings = cam(G4_DOME)
    protocol(settings)._camera_features()
    assert settings["device"]["features"] == G4_DOME


def test_a_camera_that_can_keeps_its_features(monkeypatch):
    def masks_work(settings):
        return bool(settings.get("masks"))

    limits = tuple((key, no, masks_work if key in ("privacyMask", "privacyMasks") else can)
                   for key, no, can in feature_limits.FEATURE_LIMITS)
    monkeypatch.setattr(feature_limits, "FEATURE_LIMITS", limits)
    able = apply_feature_limits(G4_DOME, Settings(masks=True))
    assert able["privacyMask"] is True and able["privacyMasks"] == G4_DOME["privacyMasks"]
    assert able["hdr"] is False
    unable = apply_feature_limits(G4_DOME, Settings())
    assert unable["privacyMask"] is False and "privacyMasks" not in unable


def test_a_caller_cannot_change_the_table():
    apply_feature_limits({}, Settings())["videoMode"].append("sport")
    assert apply_feature_limits({}, Settings())["videoMode"] == ["default"]


def test_a_module_wins_over_the_table(monkeypatch):
    """The modules' hook runs last (docs/modules.md): what a module declares is not taken back."""
    import logging

    from Unifi import wss_manager as wm

    proto = wm.WssProtocol.__new__(wm.WssProtocol)
    proto.settings = {"device": {"features": {"hdr": True}}}
    proto.log = logging.getLogger("test")
    monkeypatch.setattr(wm, "_camera_features_hook", lambda settings, f: {**f, "doorbell": True, "ledStatus": True})
    features = proto._camera_features()
    assert features["hdr"] is False and features["doorbell"] is True and features["ledStatus"] is True
