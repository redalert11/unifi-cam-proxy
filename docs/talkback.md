# Talk-back

Pressing the talk button for a Bridge camera in Protect 7.3.74 plays the speaker's voice on the real
camera's speaker. Code: `Unifi/drivers/talkback.py`; tests: `tests/test_talkback.py`.

**Status 2026-11-29:** implemented (#73). The go2rtc "stream to camera" path is verified: a test tone played
on the Tapo C210 (Driveway) and the owner heard it. Press-to-talk from Protect is waiting for the owner's test.

## How Protect does it

What Protect 7.3.74 does:

- **Settings.** `talkbackSettings` defaults: `typeFmt aac`, `typeIn serverudp`, `bindAddr 0.0.0.0`,
  `bindPort 7004`. The camera's talk-back address is `rtp://<camera host>:<bindPort>`.
- **`ChangeTalkbackSettings`.** Protect sends it at every connect and whenever a talk request needs the
  other format. It sends either the UDP/AAC set (`typeFmt aac`, `typeIn serverudp`, 22050 Hz, 16 bit,
  mono, `bindPort 7004`) or, after a request with `source=ucore`, the RTP/Opus set (`typeFmt opus`,
  `typeIn serverudp-rtp`, an Opus `samplingRate` that depends on the camera). Protect then **stores the
  camera's reply payload as the camera's talkbackSettings**, so the port in the reply is the port Protect
  sends audio to.
- **Starting to talk** (`GET /tcp/talkback?camera=<id>[&source=ucore]`), two paths:
  - `source=ucore` (UniFi Core WebRTC media stream): the response gives
    `audioRemoteTrackUrl: rtp://<camera host>:<bindPort>`, and UniFi OS sends the talker's audio there
    as **RTP/Opus**.
  - otherwise "WebRTC data channel + TCP bridge": the response gives `directUdpUri:
    udp://<camera host>:<bindPort>` and a TCP bridge `init.talkback` command. The TCP bridge sends
    **every chunk it receives from the browser as one UDP datagram** to the camera's host and
    `bindPort` (AAC 22050 Hz mono, the camera's `typeFmt`).
- **No start or stop message.** The camera never hears "session started/ended": audio arriving on the
  port is the session, and it ends when the datagrams stop (the TCP bridge closes its socket).
- **Talk button.** `featureFlags.hasSpeaker` comes from the camera's `features.speaker` (from the hello
  and from `EventFeatureFlagsUpdated`, which Protect saves straight away). Without it the talk-back
  routes answer "Device does not have a speaker".
- The integration API's `POST /v1/cameras/{id}/talkback-session` returns the same
  `{url: rtp://<host>:<bindPort>, codec, samplingRate, bitsPerSample}`.

## What the Bridge does

1. **Speaker feature.** On connect the Bridge asks go2rtc for the camera's High stream
   (`GET /api/streams?src=<stream0.go2rtcChannel>`). If its source has a talk-back track
   (`audio, sendonly, PCMA/8000` for the Tapo's `tapo://`), it saves `talkback.sendCodec` in the
   camera's settings and declares `features.speaker: true` (hello and `EventFeatureFlagsUpdated`);
   with no such track, `speaker: false`. The probe runs in the background; the handshake never waits.
2. **One UDP port per camera.** Several Bridge cameras share one IP, so each listens on its own port
   (7004, 7005, ...; kept in `talkback.bindPort`) and answers `ChangeTalkbackSettings` with that
   `bindPort`. Protect then sends that camera's audio to that port.
3. **Session.** The first datagram starts a session:
   - the format comes from the data: ADTS AAC passes through as a byte stream, raw AAC frames get an
     ADTS header (rate and channels from `ChangeTalkbackSettings`), RTP/Opus is muxed into Ogg;
   - the Bridge serves that stream once on `http://127.0.0.1:<ephemeral>/talkback/<MAC>.aac|ogg`;
   - and asks go2rtc to play it into the camera ("stream to camera"):
     `POST /api/streams?dst=<stream>&src=ffmpeg:<url>%23audio=pcma%23input=file`. go2rtc's ffmpeg
     transcodes to the talk-back codec (PCMA/8000, read from the stream's medias) and go2rtc opens the
     source's talk-back channel. `#input=file` (`ffmpeg -re -i`) instead of go2rtc's http template:
     its `-fflags nobuffer` turned 3 s of ADTS AAC into 0.74 s of output with ffmpeg 8.0.
4. **End.** No datagram for 3 s (`talkback.idleTimeoutSec`), 10 minutes, or the Protect connection
   closing ends the session: the HTTP stream closes (ffmpeg exits, go2rtc drops the producer and closes
   the talk-back channel), and `POST /api/streams?dst=<stream>&src=` stops anything still playing into
   the stream (it stops only the "stream to camera" producers, not the camera's own source).
   Datagrams from another sender during a session are ignored. If go2rtc refuses, the rest of that
   push-to-talk is dropped and the next one tries again.

Only talk-back opens the source's sendonly track, and only while audio arrives. Readers use
`?video&audio` (`Unifi/drivers/source_audio.py`).

Settings (per camera, all optional): `talkback.enabled` (false: no receiver, `speaker: false`),
`talkback.stream` (go2rtc stream with the speaker, default the High stream), `talkback.idleTimeoutSec`.

## Logs

The camera's log (`TALKBACK:` lines):

```
TALKBACK: listening on udp 7005 for stream PTZ
TALKBACK: stream PTZ talk-back track: PCMA/8000
TALKBACK: Protect format serverudp aac 22050 Hz -> udp 7005
TALKBACK: audio from 192.0.2.1:51234 (adts, first bytes fff1...): starting talk-back
TALKBACK: playing into go2rtc stream PTZ as PCMA/8000
TALKBACK: go2rtc's ffmpeg is reading the audio (adts -> PCMA/8000 on PTZ)
TALKBACK: talk-back ended (idle): adts, 6.2 s, 270 datagrams, 48100 bytes
```

Not verified on a real Protect session yet: which of the two paths the Protect web UI and apps use,
and the exact bytes in each datagram (the "first bytes" in the log show it).
