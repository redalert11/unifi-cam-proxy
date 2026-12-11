"""Frigate audio detection: config from Protect's ChangeAudioEventsSettings, label mapping, EventSmartAudio."""
import json
from types import SimpleNamespace

import yaml

from Unifi import frigate_config as FC
from Unifi.frigate_events import FrigateAudioTranslator
from Unifi.sim.audio import AUDIO_TYPES, AudioSimulator
from Web.frigate_bridge import FrigateBridge

NAME = "ucp_00005e005302"
FLAGS_OFF = {f"enableAlrm{t[4:]}": 0 for t in AUDIO_TYPES}


def settings(**flags):
    caes = dict(FLAGS_OFF, recordEventSpeak=0, sendPulse=0)
    caes.update({f"enableAlrm{k}": v for k, v in flags.items()})
    return {"device": {"mac": "00:00:5E:00:53:02"}, "frigate": {"enabled": True},
            "streams": {"stream0": {"go2rtcChannel": "PTZ", "width": 2304, "height": 1296},
                        "stream1": {"go2rtcChannel": "PTZ_sub", "width": 1280, "height": 720}},
            "lastReceived": {"ChangeAudioEventsSettings": caes}}


def _valid(p):  # Protect 7.3.74 audioMessageSchema (see tests/test_sim_audio.py)
    for key in ("clockMonotonic", "clockStream", "clockStreamRate", "clockWall", "eventId", "leveldB", "levels"):
        assert isinstance(p[key], (int, float)), key
    assert p["loudNoise"] == "none" and p["soundLoss"] == "none"
    assert all(p[t] in ("enter", "moving", "leave", "none") for t in AUDIO_TYPES)
    return {t: p[t] for t in AUDIO_TYPES if p[t] != "none"}


# --- mapping -----------------------------------------------------------------------------------

def test_protect_flags_to_frigate_labels():
    s = settings(Smoke=1, Cmonx=1, Speak=1, BabyCry=1)  # what Protect sent Test Camera
    assert FC.audio_types_enabled(s) == ["alrmSmoke", "alrmCmonx", "alrmBabyCry", "alrmSpeak"]
    assert FC.audio_listen(FC.audio_types_enabled(s)) == ["smoke_detector", "fire_alarm", "alarm", "crying", "speech"]
    assert FC.audio_types_enabled(settings()) == [] and FC.audio_types_enabled({}) == []
    assert FC.audio_listen(AUDIO_TYPES) == ["smoke_detector", "fire_alarm", "car_alarm", "alarm", "siren",
                                            "civil_defense_siren", "crying", "speech", "bark", "dog", "honk",
                                            "air_horn", "glass", "shatter", "breaking"]
    assert {t for t, _ in FC.AUDIO_LABELS} == set(AUDIO_TYPES)


def test_label_to_protect_type():
    assert FC.audio_label_type("speech", ["alrmSpeak"]) == "alrmSpeak"
    assert FC.audio_label_type("speech", ["alrmBark"]) is None          # type not enabled
    assert FC.audio_label_type("yell", AUDIO_TYPES) is None             # no Protect type
    assert FC.audio_label_type("alarm", ["alrmCmonx"]) == "alrmCmonx"
    assert FC.audio_label_type("alarm", ["alrmCmonx", "alrmBurglar"]) == "alrmBurglar"  # priority order
    assert FC.audio_label_type("glass", AUDIO_TYPES) == "alrmGlassBreak"


def test_audio_channel():
    assert FC.audio_channel(settings()) == "PTZ"  # High: always read (Protect records it)
    s = settings()
    del s["streams"]["stream0"]
    assert FC.audio_channel(s) == "PTZ_sub"


def test_stream_has_audio_from_go2rtc():
    tapo = {"producers": [{"medias": ["video, recvonly, H264", "audio, recvonly, PCMA/8000", "audio, sendonly, PCMA/8000"]}]}
    pattern = {"producers": [{"medias": ["video, recvonly, H264"]}]}
    talkback_only = {"producers": [{"medias": ["video, recvonly, H264", "audio, sendonly, PCMA/8000"]}]}
    assert FC.stream_has_audio(tapo) is True
    assert FC.stream_has_audio(pattern) is False and FC.stream_has_audio(talkback_only) is False
    assert FC.stream_has_audio({"producers": [{"medias": None}]}) is None and FC.stream_has_audio(None) is None


# --- config ------------------------------------------------------------------------------------

def test_camera_config_audio_input_and_listen():
    name, cfg = FC.camera_config(settings(Speak=1, GlassBreak=1), audio_source=True)
    inputs = cfg["ffmpeg"]["inputs"]
    assert inputs[0] == {"path": "rtsp://127.0.0.1:8554/PTZ_sub?video", "input_args": "preset-rtsp-restream", "roles": ["detect"]}
    assert inputs[1] == {"path": "rtsp://127.0.0.1:8554/PTZ?audio", "input_args": "preset-rtsp-restream", "roles": ["audio"]}
    assert cfg["audio"] == {"enabled": True, "listen": ["speech", "glass", "shatter", "breaking"], "max_not_heard": 10, "min_volume": 25}
    # Source with audio, nothing enabled in Protect: input kept, detection off.
    _, off = FC.camera_config(settings(), audio_source=True)
    assert len(off["ffmpeg"]["inputs"]) == 2 and off["audio"] == {"enabled": False, "listen": [], "max_not_heard": 10, "min_volume": 25}
    # No source audio (e.g. the test pattern): no audio input, no audio section, whatever Protect enabled.
    _, none = FC.camera_config(settings(Speak=1))
    assert len(none["ffmpeg"]["inputs"]) == 1 and "audio" not in none
    assert all(i["path"].endswith(("?video", "?audio")) for i in inputs)  # never the unfiltered URL (talk-back)


def test_audio_changes_apply_live():
    base = FC.build_config({}, dict([FC.camera_config(settings(), audio_source=False)]))
    with_src = FC.build_config(base, dict([FC.camera_config(settings(), audio_source=True)]))
    assert FC.plan_changes(base, with_src) == {"restart": False, "topics": [f"config/cameras/{NAME}/ffmpeg", f"config/cameras/{NAME}/audio"]}
    on = FC.build_config(with_src, dict([FC.camera_config(settings(Bark=1), audio_source=True)]))
    assert FC.plan_changes(with_src, on) == {"restart": False, "topics": [f"config/cameras/{NAME}/audio"]}


# --- events ------------------------------------------------------------------------------------

def clock_factory():
    t = {"n": 0}

    def clock():
        t["n"] += 1000
        return {"clockMonotonic": t["n"], "clockStream": t["n"], "clockStreamRate": 1000, "clockWall": 1_700_000_000_000 + t["n"]}
    return clock


def test_audio_event_sequence():
    t = FrigateAudioTranslator(["alrmSpeak", "alrmSmoke"], clock=clock_factory())
    assert t.on_label("bark", "ON") == [] and t.on_label("yell", "ON") == []  # type off / no Protect type
    assert t.tick() is None
    enter = t.on_label("speech", "ON")
    assert len(enter) == 1 and _valid(enter[0]) == {"alrmSpeak": "enter"} and enter[0]["levels"] == 80
    assert t.on_label("speech", "ON") == []                                     # repeated ON
    t.on_scores({"speech": {"id": "x", "score": 0.91, "last_detection": 1.0}, "bark": {"score": 0.99}})
    moving = t.tick()
    assert _valid(moving) == {"alrmSpeak": "moving"} and moving["levels"] == 91 and moving["leveldB"] == 78
    both = t.on_label("smoke_detector", "ON")
    assert _valid(both[0]) == {"alrmSpeak": "moving", "alrmSmoke": "enter"}
    assert t.on_label("fire_alarm", "ON") == []                                  # same Protect type
    assert t.on_label("speech", "OFF") == [] and t.on_label("fire_alarm", "OFF") == []
    assert _valid(t.tick()) == {"alrmSmoke": "moving"}                           # speech no longer heard: none
    leave = t.on_label("smoke_detector", "OFF")
    assert _valid(leave[0]) == {"alrmSpeak": "leave", "alrmSmoke": "leave"} and leave[0]["levels"] == 0
    assert leave[0]["leveldB"] == 30
    assert t.tick() is None and t.on_label("smoke_detector", "OFF") == [] and t.status()["active"] is False
    ids = [p["eventId"] for p in (enter[0], moving, both[0], leave[0])]
    assert ids == sorted(ids) and len(set(ids)) == 4
    clocks = [p["clockStream"] for p in (enter[0], moving, both[0], leave[0])]
    assert clocks == sorted(clocks)


def test_end_when_websocket_closes():
    t = FrigateAudioTranslator(["alrmBark"])
    assert t.end() is None
    t.on_label("dog", "ON")
    assert _valid(t.end()) == {"alrmBark": "leave"} and t.tick() is None and t.end() is None


# --- runtime -----------------------------------------------------------------------------------

class FakeWss:
    def __init__(self):
        self.sent = []
        self.audio = AudioSimulator(wall_ms=lambda: 1_700_000_000_000)
        self.audio.stream_clock_ms = lambda: 42_000

    def is_connected(self):
        return True

    def send_event(self, fn, payload):
        self.sent.append((fn, payload))


def test_bridge_audio_config_and_events(tmp_path):
    camdir = tmp_path / "cams"
    camdir.mkdir()
    path = camdir / "00005E005302_Settings.json"
    path.write_text(json.dumps(settings(Speak=1)))
    cfg_file = tmp_path / "config.yml"
    probes, topics = [], []
    answers = iter([None, True])  # go2rtc doesn't know yet, then does

    def probe(channel):
        probes.append(channel)
        return next(answers)

    wss = FakeWss()
    cm = SimpleNamespace(runtimes={path.name: SimpleNamespace(wss_service=SimpleNamespace(_manager=wss))})
    fb = FrigateBridge(cm, camdir, frigate_config=cfg_file, restart=lambda: True, live_update=lambda t: topics.append(t) or True,
                       frigate_up=lambda: True, audio_probe=probe, model_file=tmp_path / "none.onnx")
    fb.sync_once()
    assert "audio" not in yaml.safe_load(cfg_file.read_text())["cameras"][NAME]
    assert fb.sync_once() is True and topics == [f"config/cameras/{NAME}/ffmpeg", f"config/cameras/{NAME}/audio"]
    cam = yaml.safe_load(cfg_file.read_text())["cameras"][NAME]
    assert cam["audio"]["listen"] == ["speech"] and cam["ffmpeg"]["inputs"][1]["path"].endswith("/PTZ?audio")
    fb.sync_once()
    assert probes == ["PTZ", "PTZ"]  # the High stream; the answer is kept

    wss.audio.enter("alrmBark")  # a simulated audio detection shares the eventId counter
    fb.handle({"topic": f"{NAME}/audio/bark", "payload": "ON"})       # bark not enabled in Protect
    fb.handle({"topic": f"{NAME}/audio/dBFS", "payload": -40.0})
    fb.handle({"topic": f"{NAME}/audio/all", "payload": "ON"})
    fb.handle({"topic": f"{NAME}/audio/speech", "payload": "ON"})
    fb.handle({"topic": "audio_detections", "payload": json.dumps({NAME: {"speech": {"score": 0.85}}})})
    fb.handle({"topic": f"{NAME}/audio/speech", "payload": "OFF"})
    sent = [(fn, _valid(p), p["eventId"], p["clockStream"], p["levels"]) for fn, p in wss.sent]
    assert sent == [("EventSmartAudio", {"alrmSpeak": "enter"}, 2, 42_000, 80),
                    ("EventSmartAudio", {"alrmSpeak": "leave"}, 3, 42_000, 0)]
    st = fb.status()
    assert st["audioIn"] == 4 and st["cameras"][path.name]["audioSource"] is True
    assert st["cameras"][path.name]["audioTypes"] == ["alrmSpeak"] and st["cameras"][path.name]["audio"]["sent"] == 2

    # Protect turns speech off and bark on: only the audio section changes, live.
    topics.clear()
    path.write_text(json.dumps(settings(Bark=1)))
    assert fb.sync_once() is True and topics == [f"config/cameras/{NAME}/audio"]
    fb.handle({"topic": f"{NAME}/audio/dog", "payload": "ON"})
    assert _valid(wss.sent[-1][1]) == {"alrmBark": "enter"}
