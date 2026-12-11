"""Talk-back: Protect's audio -> go2rtc "stream to camera" (Unifi/drivers/talkback.py, docs/talkback.md)."""
import asyncio
import json
import logging
import socket
import struct
from urllib.parse import parse_qs, urlparse

from Unifi.drivers.talkback import (
    AudioConverter,
    OggOpusWriter,
    TalkSession,
    Talkback,
    adts_header,
    apply_speaker_feature,
    go2rtc_codec_arg,
    is_adts,
    ogg_crc,
    opus_samples,
    pick_codec,
    play_url,
    rtp_payload,
    send_codecs,
    speaker_feature,
    stop_url,
    stream_info_url,
    talk_source,
    talkback_reply,
    talkback_stream,
)
from Unifi.wss_manager import ControllerMessage, SettingsHandlers, WssProtocol

# GET /api/streams?src=PTZ on the Bridge (go2rtc 1.9.14, Tapo C210 via tapo://), trimmed.
TAPO_INFO = {"producers": [{"format_name": "tapo", "medias": [
    "video, recvonly, H264", "audio, recvonly, PCMA/8000", "audio, sendonly, PCMA/8000"]}], "consumers": []}
PATTERN_INFO = {"producers": [{"format_name": "rtsp", "medias": ["video, recvonly, H264"]}]}
IDLE_INFO = {"producers": [{"url": "tapo://..."}]}

# Protect 7.3.74's ChangeTalkbackSettings, as stored by the Bridge (Driveway, 2026-11-28).
PROTECT_AAC = {"typeFmt": "aac", "typeIn": "serverudp", "bindAddr": "0.0.0.0", "bindPort": 7004, "filterAddr": None,
               "filterPort": None, "channels": 1, "samplingRate": 22050, "bitsPerSample": 16, "quality": 100}
PROTECT_OPUS = dict(PROTECT_AAC, typeFmt="opus", typeIn="serverudp-rtp", samplingRate=24000)


class Settings(dict):
    def get(self, key, default=None):
        node = self
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def update(self, d):
        for k, v in d.items():
            node = self
            parts = k.split(".")
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            node[parts[-1]] = v


def cam(**talkback):
    s = Settings(device={"mac": "00:00:5E:00:53:02", "features": {"mic": True, "speaker": False}},
                 streams={"stream0": {"go2rtcChannel": "PTZ"}, "stream1": {"go2rtcChannel": "PTZ_sub"}})
    if talkback:
        s["talkback"] = talkback
    return s


# --- go2rtc -------------------------------------------------------------------------------------

def test_send_codecs_reads_the_talkback_track():
    assert send_codecs(TAPO_INFO) == ["PCMA/8000"]
    assert send_codecs(PATTERN_INFO) == []          # running source without a talk-back track
    assert send_codecs(IDLE_INFO) is None           # not running: not known
    assert send_codecs(None) is None


def test_codec_presets():
    assert go2rtc_codec_arg("PCMA/8000") == "pcma" and go2rtc_codec_arg("PCMU/8000") == "pcmu"
    assert go2rtc_codec_arg("PCMA/16000") == "pcma/16000" and go2rtc_codec_arg("OPUS/48000/2") == "opus"
    assert go2rtc_codec_arg("MPEG4-GENERIC/16000") == "aac/16000" and go2rtc_codec_arg("L16/16000") == "pcm/16000"
    assert go2rtc_codec_arg("PCMA/11025") is None and go2rtc_codec_arg("H264") is None
    assert pick_codec(["H264", "PCMU/8000"]) == ("PCMU/8000", "pcmu") and pick_codec([]) is None


def test_play_and_stop_requests():
    src = talk_source("http://127.0.0.1:41234/talkback/00005E005302.aac", "pcma")
    assert src == "ffmpeg:http://127.0.0.1:41234/talkback/00005E005302.aac#audio=pcma#input=file"
    url = play_url("PTZ", src)
    assert url.startswith("http://127.0.0.1:1984/api/streams?dst=PTZ&src=ffmpeg%3Ahttp")
    assert "#" not in url and "%23audio%3Dpcma%23input%3Dfile" in url   # '#' would end the URL before go2rtc sees it
    q = parse_qs(urlparse(url).query)
    assert q == {"dst": ["PTZ"], "src": [src]}
    stop = urlparse(stop_url("PTZ"))
    assert stop.path == "/api/streams" and parse_qs(stop.query, keep_blank_values=True) == {"dst": ["PTZ"], "src": [""]}
    assert stream_info_url("My Cam") == "http://127.0.0.1:1984/api/streams?src=My%20Cam"


# --- settings -------------------------------------------------------------------------------------

def test_stream_is_the_high_stream_unless_set():
    assert talkback_stream(cam()) == "PTZ"
    assert talkback_stream(cam(stream="PTZ_talk")) == "PTZ_talk"
    assert talkback_stream(Settings()) is None


def test_speaker_feature_follows_the_talkback_track():
    assert speaker_feature(cam()) is None                         # not probed yet: keep stored features
    assert speaker_feature(cam(sendCodec="PCMA/8000")) is True
    assert speaker_feature(cam(sendCodec="")) is False            # no talk-back track
    assert speaker_feature(cam(sendCodec="PCMA/8000", enabled=False)) is False
    assert apply_speaker_feature({"speaker": False, "mic": True}, cam(sendCodec="PCMA/8000")) == {"speaker": True, "mic": True}
    assert apply_speaker_feature({"speaker": True}, cam()) == {"speaker": True}


def test_camera_features_declare_the_speaker():
    p = WssProtocol.__new__(WssProtocol)
    p.settings = cam(sendCodec="PCMA/8000")
    assert p._camera_features()["speaker"] is True
    p.settings = cam(sendCodec="")
    assert p._camera_features()["speaker"] is False


def test_reply_carries_the_port_the_camera_listens_on():
    assert talkback_reply(PROTECT_AAC, 7005)["bindPort"] == 7005
    assert talkback_reply(PROTECT_AAC, None) == PROTECT_AAC


class _Proto:
    def __init__(self, talkback=None):
        self.sent, self.talkback = [], talkback

    def build_reply(self, in_msg, payload):
        from Unifi.wss_manager import CameraMessage

        return CameraMessage.reply_to(in_msg, 1, payload)

    async def send(self, ws, msg):
        self.sent.append(json.loads(msg.to_json()))


def _handler(talkback=None):
    h = SettingsHandlers.__new__(SettingsHandlers)
    h.settings, h.log, h.protocol = Settings(), logging.getLogger("test"), _Proto(talkback)
    h.persisted = []
    h._persist_incoming_payload = lambda fn, p: h.persisted.append((fn, p))
    h._device_id = lambda: "00005E005302"
    return h


def _msg(payload):
    return ControllerMessage.from_json(json.dumps({
        "from": "UniFiVideo", "to": "ubnt_avclient", "functionName": "ChangeTalkbackSettings", "messageId": 7,
        "inResponseTo": 0, "responseExpected": True, "payload": payload}))


def test_change_talkback_settings_answers_with_the_bridge_port():
    tb = Talkback(cam(), logging.getLogger("test"))
    tb.port = 7005
    h = _handler(tb)
    asyncio.run(h.on_change_talkback_settings(None, _msg(PROTECT_AAC)))
    reply = h.protocol.sent[0]["payload"]
    assert reply["bindPort"] == 7005 and reply["typeFmt"] == "aac" and reply["statusCode"] == 0
    assert h.persisted == [("ChangeTalkbackSettings", PROTECT_AAC)] and tb.fmt["typeIn"] == "serverudp"

    h = _handler()  # no talk-back (no go2rtc stream): echo as before
    asyncio.run(h.on_change_talkback_settings(None, _msg(PROTECT_AAC)))
    assert h.protocol.sent[0]["payload"]["bindPort"] == 7004


# --- audio framing --------------------------------------------------------------------------------

def test_adts_header_fields():
    h = adts_header(100, 22050, 1)
    assert len(h) == 7 and is_adts(h + bytes(100))
    assert (h[2] >> 6) == 1                    # AAC-LC
    assert (h[2] >> 2) & 0xF == 7              # 22050 Hz
    assert ((h[2] & 1) << 2) | (h[3] >> 6) == 1  # mono
    assert ((h[3] & 3) << 11) | (h[4] << 3) | (h[5] >> 5) == 107
    assert not is_adts(b"\x21\x10\x05\x00\x00\x00\x00")


def _rtp(seq, ts, payload, pt=111):
    return struct.pack(">BBHII", 0x80, pt, seq, ts, 0x1234) + payload


def test_rtp_and_opus_durations():
    assert rtp_payload(_rtp(5, 960, b"\x78abc")) == (5, 960, b"\x78abc")
    assert rtp_payload(b"\xff\xf1abc") is None
    assert opus_samples(b"\x78") == 960          # CELT 20 ms, one frame (WebRTC's usual)
    assert opus_samples(b"\x08") == 960 and opus_samples(b"\x00") == 480   # SILK 20 ms / 10 ms
    assert opus_samples(b"\x79") == 1920         # two frames
    assert opus_samples(b"\x7b\x03") == 2880     # code 3: three frames


def test_ogg_pages_are_well_formed():
    w = OggOpusWriter(channels=1)
    head = w.header()
    assert head[:4] == b"OggS" and head[5] == 0x02 and b"OpusHead" in head and b"OpusTags" in head
    page = w.page(b"\x78" + bytes(40))
    assert page[:4] == b"OggS" and struct.unpack("<q", page[6:14])[0] == 960 and struct.unpack("<I", page[18:22])[0] == 2
    zeroed = page[:22] + b"\0\0\0\0" + page[26:]
    assert struct.unpack("<I", page[22:26])[0] == ogg_crc(zeroed)
    assert ogg_crc(b"123456789") == 0x89A1897F   # CRC-32/MPEG-2 without the final inversion of init


def test_converter_modes():
    frame = adts_header(20) + bytes(20)
    c = AudioConverter(frame, PROTECT_AAC)
    assert c.mode == "adts" and c.content_type == "audio/aac" and c.convert(b"\x01\x02") == b"\x01\x02"
    c = AudioConverter(b"\x21\x10\x05", PROTECT_AAC)
    assert c.mode == "aac-raw" and is_adts(c.convert(b"\x21\x10\x05"))
    assert c.convert(frame) == frame                     # an ADTS frame later on is not wrapped twice
    c = AudioConverter(_rtp(1, 0, b"\x78\x00"), PROTECT_OPUS)
    assert c.mode == "rtp-opus" and c.extension == "ogg" and c.header().startswith(b"OggS")
    assert c.convert(_rtp(1, 0, b"\x78\x00")).startswith(b"OggS")
    assert c.convert(_rtp(1, 0, b"\x78\x00")) == b""     # duplicate dropped
    assert c.convert(_rtp(2, 960, b"\x78\x00")).startswith(b"OggS")


def test_session_ends_when_audio_stops():
    s = TalkSession(100.0, ("192.0.2.1", 40000), AudioConverter(adts_header(1) + b"\0", PROTECT_AAC), idle_timeout=3)
    s.feed(b"x", 101.0)
    assert s.should_end(103.9) is None and s.should_end(104.0) == "idle"
    assert s.accepts(("192.0.2.1", 40001)) and not s.accepts(("192.0.2.9", 40000))
    s.last_rx = 800.0
    assert s.should_end(800.0) == "max duration"


# --- runtime: UDP in, HTTP out to "ffmpeg", go2rtc calls ------------------------------------------

class FakeGo2rtc:
    """Answers the stream probe and, for a play request, reads the audio URL like go2rtc's ffmpeg."""

    def __init__(self, info=TAPO_INFO, play_status=200):
        self.info, self.play_status = info, play_status
        self.calls, self.audio, self.headers = [], b"", b""

    async def __call__(self, method, url, timeout):
        q = parse_qs(urlparse(url).query, keep_blank_values=True)
        self.calls.append((method, q))
        if method == "GET":
            return 200, json.dumps(self.info)
        if q["src"] == [""]:
            return 200, "{}"
        if self.play_status != 200:
            return self.play_status, "can't find consumer"
        audio = urlparse(q["src"][0].split(":", 1)[1].split("#")[0])
        reader, writer = await asyncio.open_connection(audio.hostname, audio.port)
        writer.write(f"GET {audio.path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        data = await reader.read()  # until the Bridge ends the stream
        writer.close()
        self.headers, _, self.audio = data.partition(b"\r\n\r\n")
        return 200, "{}"


def _run_session(go2rtc, datagrams, settings=None, gap=0.01):
    settings = settings or cam(idleTimeoutSec=0.3)
    changes = []

    async def main():
        async def changed():
            changes.append(True)

        tb = Talkback(settings, logging.getLogger("test"), http=go2rtc, bind_host="127.0.0.1", ports=[0], tick=0.02,
                      on_speaker_change=changed)
        port = await tb.open()
        tb.configure(PROTECT_AAC)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for d in datagrams:
            sock.sendto(d, ("127.0.0.1", port))
            await asyncio.sleep(gap)
        sock.close()
        for _ in range(100):
            await asyncio.sleep(0.05)
            if tb.session is None:
                break
        state = (tb.session, tb.sessions)
        await tb.close()
        return state

    session, count = asyncio.run(main())
    return session, count, settings, changes


def test_talk_session_plays_into_go2rtc_and_stops():
    frames = [adts_header(30) + bytes([i]) * 30 for i in range(10)]
    go2rtc = FakeGo2rtc()
    session, count, settings, changes = _run_session(go2rtc, frames)
    assert session is None and count == 1
    assert go2rtc.audio == b"".join(frames)
    assert b"200 OK" in go2rtc.headers and b"audio/aac" in go2rtc.headers
    methods = [(m, q.get("dst"), q.get("src", [None])[0]) for m, q in go2rtc.calls]
    assert methods[0] == ("GET", None, "PTZ")
    assert methods[1][:2] == ("POST", ["PTZ"]) and methods[1][2].endswith(".aac#audio=pcma#input=file")
    assert methods[-1] == ("POST", ["PTZ"], "")   # stop
    assert settings["talkback"]["sendCodec"] == "PCMA/8000" and changes == [True]   # speaker now declared


def test_raw_aac_frames_get_adts_headers():
    go2rtc = FakeGo2rtc()
    _run_session(go2rtc, [b"\x21\x10" + bytes(10)] * 3)
    assert go2rtc.audio == (adts_header(12) + b"\x21\x10" + bytes(10)) * 3


def test_no_talkback_track_drops_the_audio():
    go2rtc = FakeGo2rtc(info=PATTERN_INFO)
    session, count, settings, _ = _run_session(go2rtc, [adts_header(5) + bytes(5)] * 3)
    assert session is None and count == 1 and [m for m, _ in go2rtc.calls] == ["GET"]
    assert settings["talkback"]["sendCodec"] == ""


def test_go2rtc_refusal_ends_quietly_once():
    go2rtc = FakeGo2rtc(play_status=500)
    session, count, _, _ = _run_session(go2rtc, [adts_header(5) + bytes(5)] * 5)
    assert session is None and count == 1   # the rest of the push-to-talk does not retry
    assert [(m, q["src"][0] == "") for m, q in go2rtc.calls if m == "POST"] == [("POST", False), ("POST", True)]


def test_no_receiver_without_a_go2rtc_stream_or_when_off():
    async def main(settings):
        return await Talkback(settings, logging.getLogger("test"), bind_host="127.0.0.1", ports=[0]).open()

    assert asyncio.run(main(Settings(device={"mac": "x"}))) is None
    assert asyncio.run(main(cam(enabled=False))) is None
