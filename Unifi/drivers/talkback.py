"""Talk-back: Protect's two-way audio played on the real camera's speaker through go2rtc.

How Protect 7.3.74 talks to a camera (docs/talkback.md has the code references):

- At every connect, and when a client starts talking with a different format, Protect sends
  ``ChangeTalkbackSettings`` (``typeIn serverudp``, ``typeFmt aac``, 22050 Hz mono, ``bindPort 7004``;
  or ``typeIn serverudp-rtp``, ``typeFmt opus`` for the UniFi Core WebRTC path). It stores the
  camera's *reply* as the camera's talkbackSettings, so the port the Bridge answers with is the one
  Protect sends to. Several Bridge cameras share one IP, so each gets its own port (7004, 7005, ...).
- While someone holds the talk button, Protect sends the audio as UDP datagrams to
  ``<camera host>:<bindPort>``: an AAC byte stream (its TCP bridge forwards each chunk it gets from
  the browser), or RTP/Opus. There is no start or stop message: audio arriving is the session.

The Bridge listens on that port, and on the first datagram plays the audio into the camera's go2rtc
stream (go2rtc "stream to camera": ``POST /api/streams?dst=<stream>&src=ffmpeg:<url>#audio=<codec>#input=file``).
The ffmpeg source reads a short-lived HTTP endpoint the session serves on 127.0.0.1 and transcodes
to what the source's talk-back (sendonly) track wants, e.g. PCMA/8000 for a Tapo. When the datagrams
stop the HTTP stream ends (ffmpeg exits, go2rtc drops the producer and closes the camera's talk-back
channel), and ``POST ...?dst=<stream>&src=`` makes sure go2rtc's talk-back producer is gone.

Only talk-back opens the source's sendonly track, and only while audio arrives; readers use
``?video&audio`` (Unifi/drivers/source_audio.py).
"""
from __future__ import annotations

import asyncio
import errno
import json
import logging
import struct
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, urlencode

GO2RTC_API = "http://127.0.0.1:1984"
BASE_PORT = 7004          # Protect's default talkbackSettings.bindPort
PORT_SPAN = 64            # 7004..7067: one port per Bridge camera
IDLE_TIMEOUT_S = 3.0      # no datagram for this long ends the session (Opus DTX sends ~every 400 ms)
MAX_SESSION_S = 600.0     # safety cap on one talk session
PLAY_TIMEOUT_S = 40.0     # go2rtc waits up to 30 s for ffmpeg to connect (exec starttimeout)
QUEUE_PACKETS = 100       # backlog kept for ffmpeg (a few seconds); oldest dropped beyond it

HttpFn = Callable[[str, str, float], Awaitable[Tuple[int, str]]]

# --------------------------------------------------------------------------- #
# go2rtc: talk-back track and requests                                         #
# --------------------------------------------------------------------------- #


def send_codecs(info: Any) -> Optional[List[str]]:
    """Codecs of the talk-back (sendonly audio) track of a go2rtc stream (GET /api/streams?src=<name>).

    ``["PCMA/8000"]`` for a Tapo (medias "audio, sendonly, PCMA/8000"), ``[]`` when a running source has
    no talk-back track, None when it isn't known (no producer running, so no medias)."""
    medias = [m for p in ((info or {}).get("producers") or []) if isinstance(p, dict) for m in (p.get("medias") or [])]
    if not medias:
        return None
    for m in medias:
        parts = [x.strip() for x in m.split(",")] if isinstance(m, str) else []
        if len(parts) >= 3 and parts[0] == "audio" and parts[1] == "sendonly":
            return parts[2:]
    return []


def go2rtc_codec_arg(codec: str) -> Optional[str]:
    """go2rtc ffmpeg ``#audio=`` preset that produces a talk-back codec, e.g. PCMA/8000 -> pcma."""
    name, _, rate = str(codec).upper().partition("/")
    rate = rate.split("/")[0]
    if name in ("PCMA", "PCMU"):
        base = name.lower()
        if rate in ("", "8000"):
            return base
        return f"{base}/{rate}" if rate in ("16000", "48000") else None
    if name == "OPUS":
        return "opus"
    if name == "MPEG4-GENERIC":
        return "aac/16000" if rate == "16000" else "aac"
    if name == "L16":
        return f"pcm/{rate}" if rate in ("8000", "16000", "48000") else None
    return None


def pick_codec(codecs: Optional[List[str]]) -> Optional[Tuple[str, str]]:
    """First talk-back codec go2rtc's ffmpeg can produce: (codec, preset)."""
    for c in codecs or []:
        arg = go2rtc_codec_arg(c)
        if arg:
            return c, arg
    return None


def stream_info_url(stream: str, api: str = GO2RTC_API) -> str:
    return f"{api}/api/streams?src={quote(stream, safe='')}"


def talk_source(audio_url: str, codec_arg: str) -> str:
    """go2rtc source that transcodes the Bridge's audio to the talk-back codec.

    ``#input=file`` makes go2rtc run ``ffmpeg -re -i <url>`` instead of its http template
    (``-fflags nobuffer -flags low_delay -i``): with ``-fflags nobuffer`` ffmpeg 8.0 turned 3 s of
    ADTS AAC into 0.74 s of output (tested 2026-11-29 with Frigate's ffmpeg), and ``-re`` keeps a
    start-up backlog from reaching the camera as one burst."""
    return f"ffmpeg:{audio_url}#audio={codec_arg}#input=file"


def play_url(stream: str, source: str, api: str = GO2RTC_API) -> str:
    """go2rtc "stream to camera": plays ``source`` into the talk-back track of ``stream``.
    ``#`` in the source must reach go2rtc encoded (%23)."""
    return f"{api}/api/streams?" + urlencode({"dst": stream, "src": source}, quote_via=quote, safe="")


def stop_url(stream: str, api: str = GO2RTC_API) -> str:
    """An empty source stops what was played into ``stream`` (go2rtc Stream.Play(""): it stops only
    the internal producers that "stream to camera" added, not the camera's own source)."""
    return f"{api}/api/streams?" + urlencode({"dst": stream, "src": ""})


# --------------------------------------------------------------------------- #
# Settings: stream, feature, reply                                             #
# --------------------------------------------------------------------------- #


def _get(settings: Any, key: str) -> Any:
    try:
        return settings.get(key)
    except Exception:
        return None


def talkback_enabled(settings: Any) -> bool:
    return _get(settings, "talkback.enabled") is not False


def talkback_stream(settings: Any) -> Optional[str]:
    """go2rtc stream whose source has the speaker: talkback.stream, else the High stream's."""
    name = _get(settings, "talkback.stream")
    if isinstance(name, str) and name.strip():
        return name.strip()
    high = _get(settings, "streams.stream0")
    if isinstance(high, dict) and high.get("go2rtcChannel"):
        return str(high["go2rtcChannel"])
    return None


def speaker_feature(settings: Any) -> Optional[bool]:
    """features.speaker to declare (Protect's featureFlags.hasSpeaker, which shows the talk button):
    True when the camera's go2rtc source has a talk-back track the Bridge can feed, False when it has
    none (or talk-back is off), None while not known (the stored features are kept)."""
    if not talkback_enabled(settings):
        return False
    codec = _get(settings, "talkback.sendCodec")
    if codec is None:
        return None
    return bool(codec) and go2rtc_codec_arg(codec) is not None


def apply_speaker_feature(features: Dict[str, Any], settings: Any) -> Dict[str, Any]:
    speaker = speaker_feature(settings)
    if speaker is not None:
        features["speaker"] = speaker
    return features


def talkback_reply(incoming: Dict[str, Any], port: Optional[int]) -> Dict[str, Any]:
    """ChangeTalkbackSettings reply: Protect's settings with the port this camera listens on. Protect
    deserializes the reply into the camera's talkbackSettings (updateTalkbackSettings), and sends the
    audio to that port."""
    out = dict(incoming or {})
    if port:
        out["bindPort"] = int(port)
    return out


# --------------------------------------------------------------------------- #
# Audio framing                                                                #
# --------------------------------------------------------------------------- #

ADTS_RATES = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350]


def is_adts(data: bytes) -> bool:
    return len(data) >= 7 and data[0] == 0xFF and (data[1] & 0xF6) == 0xF0


def adts_header(payload_len: int, sample_rate: int = 22050, channels: int = 1) -> bytes:
    """7-byte ADTS header (MPEG-4 AAC-LC, no CRC) for one raw AAC frame."""
    try:
        sf = ADTS_RATES.index(int(sample_rate))
    except ValueError:
        sf = ADTS_RATES.index(22050)
    ch = max(1, min(7, int(channels or 1)))
    n = payload_len + 7
    return bytes([
        0xFF, 0xF1,
        (1 << 6) | (sf << 2) | (ch >> 2),
        ((ch & 3) << 6) | ((n >> 11) & 0x03),
        (n >> 3) & 0xFF,
        ((n & 7) << 5) | 0x1F,
        0xFC,
    ])


def rtp_payload(data: bytes) -> Optional[Tuple[int, int, bytes]]:
    """(sequence, timestamp, payload) of an RTP v2 packet, None if it isn't one."""
    if len(data) < 12 or (data[0] >> 6) != 2:
        return None
    cc = data[0] & 0x0F
    off = 12 + 4 * cc
    if data[0] & 0x10:  # header extension
        if len(data) < off + 4:
            return None
        off += 4 + 4 * struct.unpack(">H", data[off + 2:off + 4])[0]
    end = len(data)
    if data[0] & 0x20 and end > off:  # padding
        end -= data[-1]
    if end <= off:
        return None
    seq, ts = struct.unpack(">HI", data[2:8])
    return seq, ts, data[off:end]


def opus_samples(packet: bytes) -> int:
    """Samples at 48 kHz in one Opus packet (RFC 6716 section 3.1, TOC byte)."""
    if not packet:
        return 0
    toc = packet[0]
    config = toc >> 3
    if config < 12:
        frame = (480, 960, 1920, 2880)[config & 3]
    elif config < 16:
        frame = (480, 960)[config & 1]
    else:
        frame = (120, 240, 480, 960)[config & 3]
    code = toc & 3
    if code == 0:
        frames = 1
    elif code in (1, 2):
        frames = 2
    else:
        frames = packet[1] & 0x3F if len(packet) > 1 else 0
    return frame * frames


def _ogg_crc_table() -> List[int]:
    table = []
    for i in range(256):
        r = i << 24
        for _ in range(8):
            r = ((r << 1) ^ 0x04C11DB7) if r & 0x80000000 else (r << 1)
        table.append(r & 0xFFFFFFFF)
    return table


_OGG_CRC = _ogg_crc_table()


def ogg_crc(data: bytes) -> int:
    crc = 0
    for b in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _OGG_CRC[((crc >> 24) & 0xFF) ^ b]
    return crc


def ogg_page(packet: bytes, granule: int, serial: int, seq: int, header_type: int = 0) -> bytes:
    """One Ogg page holding one packet (RFC 3533)."""
    lacing = [255] * (len(packet) // 255) + [len(packet) % 255]
    head = b"OggS" + bytes([0, header_type]) + struct.pack("<qIII", granule, serial, seq, 0)
    page = bytearray(head + bytes([len(lacing)]) + bytes(lacing) + packet)
    struct.pack_into("<I", page, 22, ogg_crc(bytes(page)))
    return bytes(page)


class OggOpusWriter:
    """RTP/Opus packets -> an Ogg Opus byte stream ffmpeg can read (RFC 7845)."""

    SERIAL = 0x7A6B0001

    def __init__(self, channels: int = 1, input_rate: int = 48000):
        self.channels = max(1, min(2, int(channels or 1)))
        self.input_rate = int(input_rate or 48000)
        self.seq = 0
        self.granule = 0

    def header(self) -> bytes:
        head = b"OpusHead" + bytes([1, self.channels]) + struct.pack("<HIhB", 0, self.input_rate, 0, 0)
        vendor = b"unifi-cam-proxy"
        tags = b"OpusTags" + struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", 0)
        out = ogg_page(head, 0, self.SERIAL, 0, header_type=0x02) + ogg_page(tags, 0, self.SERIAL, 1)
        self.seq = 2
        return out

    def page(self, packet: bytes) -> bytes:
        self.granule += opus_samples(packet)
        out = ogg_page(packet, self.granule, self.SERIAL, self.seq)
        self.seq += 1
        return out


class AudioConverter:
    """Protect's datagrams -> one byte stream for ffmpeg. The mode is taken from the first datagram:

    - ``adts``: AAC with ADTS headers (the TCP bridge's chunks), passed through as a byte stream;
    - ``rtp-opus``: RTP/Opus (typeIn serverudp-rtp), muxed into Ogg;
    - ``aac-raw``: anything else while AAC is configured, one raw AAC frame per datagram, given an
      ADTS header from the configured rate and channels.
    """

    def __init__(self, first: bytes, fmt: Optional[Dict[str, Any]] = None):
        fmt = fmt or {}
        type_fmt = str(fmt.get("typeFmt") or "aac").lower()
        type_in = str(fmt.get("typeIn") or "serverudp").lower()
        self.rate = int(fmt.get("samplingRate") or 22050)
        self.channels = int(fmt.get("channels") or 1)
        self._last_seq: Optional[int] = None
        self._ogg: Optional[OggOpusWriter] = None
        if is_adts(first):
            self.mode = "adts"
        elif rtp_payload(first) is not None and (type_fmt == "opus" or "rtp" in type_in):
            self.mode = "rtp-opus"
            self._ogg = OggOpusWriter(self.channels, self.rate if type_fmt == "opus" else 48000)
        else:
            self.mode = "aac-raw"

    @property
    def content_type(self) -> str:
        return "audio/ogg" if self.mode == "rtp-opus" else "audio/aac"

    @property
    def extension(self) -> str:
        return "ogg" if self.mode == "rtp-opus" else "aac"

    def header(self) -> bytes:
        return self._ogg.header() if self._ogg else b""

    def convert(self, data: bytes) -> bytes:
        if self.mode == "adts":
            return data
        if self.mode == "aac-raw":
            if not data or is_adts(data):
                return data
            return adts_header(len(data), self.rate, self.channels) + data
        rtp = rtp_payload(data)
        if rtp is None:
            return b""
        seq, _ts, payload = rtp
        if self._last_seq is not None and not 0 < ((seq - self._last_seq) & 0xFFFF) < 0x8000:
            return b""  # duplicate or late packet
        self._last_seq = seq
        return self._ogg.page(payload) if self._ogg else b""


# --------------------------------------------------------------------------- #
# Session state (pure)                                                         #
# --------------------------------------------------------------------------- #


class TalkSession:
    """One push-to-talk: from the first datagram until none arrived for ``idle_timeout`` seconds."""

    def __init__(self, now: float, addr: Any, converter: AudioConverter,
                 idle_timeout: float = IDLE_TIMEOUT_S, max_duration: float = MAX_SESSION_S):
        self.started = now
        self.last_rx = now
        self.addr = addr
        self.converter = converter
        self.idle_timeout = idle_timeout
        self.max_duration = max_duration
        self.state = "starting"  # starting -> playing -> ended | failed
        self.packets = 0
        self.bytes = 0
        self.dropped = 0
        self.ignored = 0
        self.reason = ""
        self.played = False  # a play request went to go2rtc (so a stop is sent at the end)
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_PACKETS)  # chunks for ffmpeg; None ends

    def accepts(self, addr: Any) -> bool:
        """Datagrams from another sender than the one that started the session are ignored."""
        return addr is None or self.addr is None or addr[0] == self.addr[0]

    def feed(self, data: bytes, now: float) -> bytes:
        self.last_rx = now
        self.packets += 1
        self.bytes += len(data)
        if self.state in ("ended", "failed"):
            return b""
        return self.converter.convert(data)

    def should_end(self, now: float) -> Optional[str]:
        if now - self.last_rx >= self.idle_timeout:
            return "idle"
        if now - self.started >= self.max_duration:
            return "max duration"
        return None

    def summary(self, now: float) -> str:
        return (f"{self.converter.mode}, {now - self.started:.1f} s, {self.packets} datagrams, {self.bytes} bytes"
                + (f", {self.dropped} dropped" if self.dropped else "")
                + (f", {self.ignored} from other senders ignored" if self.ignored else ""))


# --------------------------------------------------------------------------- #
# Runtime (one per camera connection, on its event loop)                       #
# --------------------------------------------------------------------------- #


async def aiohttp_request(method: str, url: str, timeout: float) -> Tuple[int, str]:
    import aiohttp
    from yarl import URL

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as http:
        async with http.request(method, URL(url, encoded=True)) as resp:
            return resp.status, await resp.text()


class _Receiver(asyncio.DatagramProtocol):
    def __init__(self, owner: "Talkback"):
        self.owner = owner

    def datagram_received(self, data: bytes, addr) -> None:
        try:
            self.owner.on_datagram(data, addr)
        except Exception:
            self.owner.log.exception("TALKBACK: datagram handling failed")


class Talkback:
    """Talk-back for one camera connection: UDP receiver, sessions and the go2rtc calls."""

    def __init__(self, settings: Any, logger: logging.Logger, *, api: str = GO2RTC_API,
                 http: Optional[HttpFn] = None, bind_host: str = "0.0.0.0", ports: Optional[List[int]] = None,
                 audio_host: str = "127.0.0.1", clock: Callable[[], float] = time.monotonic,
                 tick: float = 0.25, on_speaker_change: Optional[Callable[[], Awaitable[None]]] = None):
        self.settings = settings
        self.log = logger
        self.api = api
        self.http = http or aiohttp_request
        self.bind_host = bind_host
        self.ports = ports
        self.audio_host = audio_host
        self.clock = clock
        self.tick = tick
        self.on_speaker_change = on_speaker_change  # e.g. re-send EventFeatureFlagsUpdated
        self.port: Optional[int] = None
        self.fmt: Dict[str, Any] = {}
        self.session: Optional[TalkSession] = None
        self._transport = None
        self._tasks: set = set()
        self.sessions = 0

    # -- setup -------------------------------------------------------------
    def _candidate_ports(self) -> List[int]:
        if self.ports is not None:
            return list(self.ports)
        ports = list(range(BASE_PORT, BASE_PORT + PORT_SPAN))
        saved = _get(self.settings, "talkback.bindPort")
        if isinstance(saved, int) and saved in ports:
            ports.remove(saved)
            ports.insert(0, saved)
        return ports

    async def open(self) -> Optional[int]:
        """Bind the UDP port Protect sends this camera's talk-back audio to (local, no waiting)."""
        if not talkback_enabled(self.settings) or not talkback_stream(self.settings):
            return None
        loop = asyncio.get_running_loop()
        for port in self._candidate_ports():
            try:
                transport, _ = await loop.create_datagram_endpoint(lambda: _Receiver(self), local_addr=(self.bind_host, port))
            except OSError as exc:
                if exc.errno in (errno.EADDRINUSE, errno.EACCES):
                    continue
                self.log.warning("TALKBACK: cannot listen on udp %s: %s", port, exc)
                return None
            self._transport = transport
            self.port = transport.get_extra_info("sockname")[1]
            self.log.info("TALKBACK: listening on udp %s for stream %s", self.port, talkback_stream(self.settings))
            if _get(self.settings, "talkback.bindPort") != self.port:
                try:
                    self.settings.update({"talkback.bindPort": self.port})
                except Exception:
                    pass
            return self.port
        self.log.warning("TALKBACK: no free udp port for talk-back")
        return None

    def configure(self, incoming: Dict[str, Any]) -> Dict[str, Any]:
        """ChangeTalkbackSettings: remember the format, return the reply payload."""
        if isinstance(incoming, dict) and incoming:
            self.fmt = dict(incoming)
            self.log.info("TALKBACK: Protect format %s %s %s Hz -> udp %s", incoming.get("typeIn"),
                          incoming.get("typeFmt"), incoming.get("samplingRate"), self.port or incoming.get("bindPort"))
        return talkback_reply(incoming, self.port)

    async def close(self) -> None:
        if self.session is not None and self.session.state in ("starting", "playing"):
            self.session.state = "ended"
            self.session.reason = "connection closed"
        for t in list(self._tasks):
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # -- go2rtc ------------------------------------------------------------
    async def probe(self) -> Optional[List[str]]:
        """Talk-back codecs of the camera's go2rtc source (None: not known yet). Persists the answer
        as talkback.sendCodec ("" = no talk-back track) and returns it."""
        stream = talkback_stream(self.settings)
        if not stream:
            return None
        try:
            status, text = await self.http("GET", stream_info_url(stream, self.api), 3.0)
            codecs = send_codecs(json.loads(text)) if status == 200 else None
        except Exception as exc:
            self.log.debug("TALKBACK: go2rtc probe of %s failed: %s", stream, exc)
            return None
        if codecs is None:
            return None
        picked = pick_codec(codecs)
        value = picked[0] if picked else ""
        if _get(self.settings, "talkback.sendCodec") != value:
            before = speaker_feature(self.settings)
            self.log.info("TALKBACK: stream %s talk-back track: %s", stream, value or "none")
            try:
                self.settings.update({"talkback.sendCodec": value})
            except Exception:
                pass
            if speaker_feature(self.settings) != before and self.on_speaker_change is not None:
                try:
                    await self.on_speaker_change()
                except Exception as exc:
                    self.log.warning("TALKBACK: could not update the speaker feature: %s", exc)
        return codecs

    # -- sessions ----------------------------------------------------------
    def on_datagram(self, data: bytes, addr: Any) -> None:
        now = self.clock()
        s = self.session
        if s is None:
            s = TalkSession(now, addr, AudioConverter(data, self.fmt),
                            idle_timeout=float(_get(self.settings, "talkback.idleTimeoutSec") or IDLE_TIMEOUT_S))
            self.session = s
            self.sessions += 1
            self.log.info("TALKBACK: audio from %s:%s (%s, first bytes %s): starting talk-back",
                          addr[0] if addr else "?", addr[1] if addr else "?", s.converter.mode, data[:16].hex())
            self._spawn(self._run(s))
        elif not s.accepts(addr):
            s.ignored += 1
            return
        chunk = s.feed(data, now)
        if chunk:
            q = s.queue
            if q.full():
                try:
                    q.get_nowait()
                    s.dropped += 1
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(chunk)

    async def _run(self, s: TalkSession) -> None:
        stream = talkback_stream(self.settings) or ""
        server = None
        writer_box: Dict[str, Any] = {}
        play = None
        try:
            codecs = await self.probe()
            picked = pick_codec(codecs)
            if not picked:
                s.state, s.reason = "failed", f"stream {stream} has no usable talk-back track ({codecs})"
                self.log.warning("TALKBACK: %s; audio dropped", s.reason)
                await self._wait_end(s)
                return
            codec, arg = picked

            async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                if "w" in writer_box or s.state not in ("starting", "playing"):
                    writer.close()
                    return
                writer_box["w"] = writer
                try:
                    await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
                    writer.write(b"HTTP/1.0 200 OK\r\nContent-Type: " + s.converter.content_type.encode()
                                 + b"\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\n" + s.converter.header())
                    s.state = "playing"
                    self.log.info("TALKBACK: go2rtc's ffmpeg is reading the audio (%s -> %s on %s)", s.converter.mode, codec, stream)
                    q = s.queue
                    while True:
                        chunk = await q.get()
                        if chunk is None:
                            break
                        writer.write(chunk)
                        await writer.drain()
                except (ConnectionError, asyncio.IncompleteReadError, asyncio.TimeoutError, asyncio.LimitOverrunError):
                    pass
                finally:
                    writer.close()

            server = await asyncio.start_server(serve, self.audio_host, 0)
            http_port = server.sockets[0].getsockname()[1]
            mac = str(_get(self.settings, "device.mac") or "camera").replace(":", "").upper()
            source = talk_source(f"http://{self.audio_host}:{http_port}/talkback/{mac}.{s.converter.extension}", arg)
            self.log.info("TALKBACK: playing into go2rtc stream %s as %s", stream, codec)
            s.played = True
            play = self._spawn(self._play(s, stream, source))
            await self._wait_end(s)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            s.state, s.reason = "failed", str(exc)
            self.log.exception("TALKBACK: session failed")
        finally:
            if s.state in ("starting", "playing"):
                s.state = "ended"
            _end_stream(s)
            if server is not None:
                server.close()
            if play is not None and not play.done():
                try:
                    await asyncio.wait_for(asyncio.shield(play), timeout=2)
                except Exception:
                    play.cancel()
            if s.played:
                try:
                    await self.http("POST", stop_url(stream, self.api), 5.0)
                except Exception as exc:
                    self.log.debug("TALKBACK: go2rtc stop failed: %s", exc)
            self.log.info("TALKBACK: talk-back ended (%s): %s", s.reason or s.state, s.summary(self.clock()))
            if self.session is s:
                self.session = None

    async def _play(self, s: TalkSession, stream: str, source: str) -> None:
        """POST the "stream to camera" request. go2rtc answers once ffmpeg is up (or failed)."""
        try:
            status, text = await self.http("POST", play_url(stream, source, self.api), PLAY_TIMEOUT_S)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status, text = 0, str(exc)
        if status != 200 and s.state in ("starting", "playing"):
            s.state, s.reason = "failed", f"go2rtc refused: {status} {text.strip()[:200]}"
            self.log.warning("TALKBACK: %s; audio dropped until the talker stops", s.reason)
            _end_stream(s)

    async def _wait_end(self, s: TalkSession) -> None:
        while True:
            reason = s.should_end(self.clock())
            if reason:
                if not s.reason:
                    s.reason = reason
                return
            await asyncio.sleep(self.tick)

    def status(self) -> Dict[str, Any]:
        s = self.session
        return {
            "port": self.port,
            "stream": talkback_stream(self.settings),
            "sendCodec": _get(self.settings, "talkback.sendCodec"),
            "format": {k: self.fmt.get(k) for k in ("typeIn", "typeFmt", "samplingRate")} if self.fmt else None,
            "sessions": self.sessions,
            "active": None if s is None else {"state": s.state, "mode": s.converter.mode, "packets": s.packets},
        }



def _end_stream(s: TalkSession) -> None:
    """Queue the end marker (dropping the oldest chunk if full): the HTTP stream to ffmpeg closes."""
    try:
        s.queue.put_nowait(None)
    except asyncio.QueueFull:
        try:
            s.queue.get_nowait()
            s.queue.put_nowait(None)
        except Exception:
            pass
