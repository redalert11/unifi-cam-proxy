# How the Bridge talks to Protect

The Bridge replays the handshake a real UniFi camera does with UniFi Protect. Every step is replicated:

| Step | Direction           | Port   | Protocol               | Purpose                           |
| ---- | ------------------- | ------ | ---------------------- | --------------------------------- |
| 1    | Controller → Camera | 10001  | UDP                    | Discovery                         |
| 2    | Controller → Camera | 443    | HTTPS                  | Adoption command (manage)         |
| 3    | Camera → Controller | 7442   | WSS                    | Authenticated WebSocket handshake |
| 4    | Controller → Camera | 7442   | WSS                    | Sends settings + adoption details |
| 5    | Camera → Controller | 7550   | TCP/TLS (extended FLV) | Video/audio/metadata uplink       |

These are the protocol notes from the rewrite of the original project. The topic docs are more current where they
differ: [`simulation.md`](simulation.md) ("Video to Protect": the Protect 7.x tag layout),
[`compatibility.md`](compatibility.md) (every message and what the Bridge does with it),
[`wss_manager.md`](wss_manager.md) (the connection on 7442 and 7550).

## Discovery and adoption

The rewrite mirrors the real UniFi Protect handshake in five stages. Each camera runs its own set of services (`Unifi/services/runtime.py`).

| Stage | Triggered By                  | Transport / Port | Entry Point                             | Purpose |
|-------|------------------------------|------------------|-----------------------------------------|---------|
| 1. Discovery        | Protect broadcasts every few seconds | UDP / 10001       | `DiscoveryResponder.start()` (`Unifi/discovery_responder.py`) | Reply with camera identity TLVs so the controller can list the device as “Ready to Adopt.” |
| 2. Adoption request | User clicks **Adopt** in Protect     | HTTPS / 443       | `VerboseAPIServer.start()` (`Unifi/api_server.py`) | Receive `/api/1.2/manage`, persist credentials, and hand off controller token to the WSS manager. |
| 3. AVClient handshake | Camera thread receives token event | WSS / 7442        | `WssManager.start()` (`Unifi/wss_manager.py`) | Perform TLS WebSocket login, negotiate features, and fetch configs. |
| 4. Command/event bus | Camera initiates after handshake       | TCP/TLS / 7550        | `WssManager` secondary socket (`Unifi/wss_manager.py`) | Bidirectional uPFLV transport: metadata/video/audio travel up, control frames down. |
| 5. Streaming         | Controller requests live view         | TCP/TLS / 7550        | Camera drivers (`Unifi/drivers/*`)      | Encode extendedFlv (video/audio + Script tags) once instructed over the 7550 channel. |

### 1. Discovery (UDP 10001)
- Initiated by Protect; every broadcast contains `0x01 0x00 0x0000`.
- `DiscoveryResponder` listens on a raw socket and replies immediately with a TLV payload describing MAC, firmware, feature bits, and optional extras (see `Unifi/discovery_responder.py` for exact layout).
- Adoption state is stored in the camera's settings file (`<name>_Settings.json` in `/data/camera_data`), so later starts skip discovery once `canAdopt` is false. Only one camera that is not adopted yet answers discovery at a time (the adoption slot).

### 2. Adoption API (HTTPS 443)
- When the operator clicks **Adopt**, Protect performs `POST /api/1.2/manage` against the camera.
- `VerboseAPIServer` terminates TLS (a self-signed certificate made on first start, never stored in the repository), verifies credentials, and stores the management payload. The payload includes the `token`, controller hostnames, and user-provided username/password.
- A `threading.Event` (`token_event`) notifies the rest of the program that the controller token is ready.

### 3. AVClient and settings handshake (WSS 7442)
- `WssManager` waits on `token_event`, then opens a secure WebSocket to the controller host delivered in the adoption payload.
- During this stage the manager:
  - Sends the “hello” document defined in `HELLO_FEATURES`.
  - Receives baseline settings (video, ISP, motion, etc.).
  - Applies those payloads to the camera, or emulates them where the source camera cannot (`docs/settings-honesty.md`).
- Token refreshes or reconnects reuse the same flow; the manager loops until `stop_event` is set.

### 4. Command and video transport (port 7550)
- After the AVClient handshake, the **camera** opens a second secure socket to the controller on port 7550.
- The protocol matches Protect’s uPFLV channel:
  - **Camera → Controller:** FLV header, AMF metadata (`onMetaData`, `onClockSync`), video tags (AVC sequence headers + H.264 NALUs), and optional AAC audio.
  - **Controller → Camera:** lightweight binary frames prefixed with `DE 19 16 75 50` carrying stream start/stop commands, heartbeats, and clock-sync values.
- No RTSP/HTTP is involved; everything is raw TCP/WebSocket framing around standard FLV tags.
- Loss of controller heartbeats should cause the camera to tear down the session and stop streaming.
- Protect 7.x: no uP prefix by default, and a 16-byte clock block right **after** every tag. The current layout is in [`simulation.md`](simulation.md) ("Video to Protect").

### 5. Streaming pipeline
- Protect expects extendedFlv over the same 7550 socket, so there is no RTSP relay.
- `StreamDriver` reads each channel (High, Medium, Low) from go2rtc and repackages the H.264 and audio into extendedFlv; nothing is re-encoded unless a stream is missing (`docs/simulation.md`, `docs/source-health.md`).
- See "UniFi camera FLV and extendedFlv stream format" below for the exact tag layout Protect expects.

### Program tree
```
Web/main.py                         # FastAPI web app on port 8000 (Web/app.py)
└─ Web/camera_manager.py            # one runtime per camera settings file
   └─ Unifi/services/runtime.py     # ServiceRuntime: the camera's services
      ├─ CameraSettings()           # loads/saves <name>_Settings.json
      ├─ DiscoveryService           # UDP 10001 responder (adoption slot only)
      ├─ ApiService                 # HTTPS 443 /api/1.2/manage
      ├─ UploadService              # upload shim for Protect firmware updates
      └─ WssService                 # Unifi/wss_manager.py: token wait, 7442 and 7550
         ├─ StreamDriver            # Unifi/drivers/stream_driver.py: go2rtc stream → extended FLV
         └─ settings handlers       # apply or emulate what Protect sends
```

### Network surfaces

| Port  | Protocol | Direction           | Purpose                                                          |
|-------|----------|---------------------|------------------------------------------------------------------|
| 10001 | UDP      | Controller → Camera | Discovery broadcast + TLV response                               |
| 443   | HTTPS    | Controller → Camera | `/api/1.2/manage` adoption endpoint                              |
| 7442  | WSS      | Camera → Controller | Primary AVClient handshake (token auth + settings delivery)      |
| 7550  | TCP/TLS  | Camera ↔ Controller | uPFLV stream channel (camera-initiated: metadata/video/audio up, control/SPS down)|

To inspect local sockets during development:
```
ss -tnp | grep 'replace_with_your_camera_IP'
```

> **Note:** UniFi OS often binds these listeners on `tcp6`. When `/proc/sys/net/ipv6/bindv6only` is `0`, IPv4 cameras can still connect via IPv4-mapped addresses (`::ffff:192.0.2.10`). Otherwise expose dedicated IPv4 listeners.

## UniFi camera FLV and extendedFlv stream format

This section explains the structure of UniFi Protect's camera video stream format. Protect wraps standard FLV tags in a tiny “uP” header before handing control to the FLV parser, so cameras must prefix every connection with the UniFi signature.

---

### UniFi uP header and FLV header

| Bytes     | Field        | Description                                      |
| --------- | ------------ | ------------------------------------------------ |
| 0x00-0x09 | `DE 19 16 15 47 17 DE 19 16 75 50` | UniFi “uPFLV” magic prefix (controller validates this before parsing FLV) |
| 0x0A-0x0C | `46 4C 56`   | Literal “FLV”                                    |
| 0x0D      | Version      | `0x01`                                           |
| 0x0E      | Flags        | `0x07` = has audio + video + data               |
| 0x0F-0x12 | Header Size  | `0x00000009`                                     |
| 0x13-0x16 | PrevTagSize0 | `0x00000000`                                     |


---

### Script tags observed on real streams

Immediately after the FLV header the camera emits a series of `0x12` script tags that describe the stream and keep the controller synchronized.

#### `onMetaData`
Encodes basic stream descriptors in AMF:

| Field             | Example from capture                 | Notes                                    |
|-------------------|--------------------------------------|------------------------------------------|
| `audioBandwidth`  | `0x40EF400000000000` (~119000.0)     | Nominal AAC bitrate in bps                |
| `audioChannels`   | `0x3FF0000000000000` (2)             | Mono/Stereo indicator                     |
| `audioFrequency`  | `0x40E7700000000000` (48 kHz)        | Sample rate                               |
| `channelId`       | `0x4000000000000000` (2)             | Protect’s logical channel index           |
| `extendedFormat`  | `true`                               | Marks the stream as uP extendedFlv        |
| `hasAudio/hasVideo` | `true`                           | Flags consumed by the controller UI       |
| `streamId`        | `0x4000000000000000` (2)             | Mirrors `channelId`                       |
| `streamName`      | `E0nB5LcAqWiOYjDL`                   | Randomly assigned per session             |
| `videoBandwidth`  | `0x413E848000000000` (~499200.0)     | Target H.264 bitrate                      |
| `videoFps`        | `0x4038000000000000` (24 fps)        | Frame rate                                |
| `videoHeight`     | `0x4086800000000000` (1040)          | Height in pixels (device-dependent)       |
| `videoWidth`      | `0x4094000000000000` (1280)          | Width in pixels                           |

#### `onMpma`
Protect’s per-module stats channel. Each key (`cs`, `m`, `r`, `sp`, `t`) contains `cur`, `max`, `min` doubles describing current/max/min bitrates for capture, motion, recording, streaming, and talkback.

#### `onClockSync`
Provides timing info so Protect can align frames:

| Field            | Description                          |
|------------------|--------------------------------------|
| `streamClock`    | Running presentation timestamp       |
| `streamClockBase`| Offset used to create absolute times |
| `wallClock`      | Unix time (double) generated by camera |

---

### Video and audio tag format

The capture shows the first `0x09` (video) tag immediately after `onClockSync`. Its payload begins with the AVC video packet header:

```
09                ; Tag type = video
00 00 0061        ; Data size (0x61 bytes following)
00 01 5f90        ; Timestamp + extension
00 00 00          ; Stream ID
17                ; FrameType=1 (keyframe), CodecID=7 (AVC)
00                ; AVCPacketType=0 (sequence header)
00 00 00          ; Composition time
ff e1 00 1d ...   ; avcC blob (SPS/PPS) and first IDR NALU
```

Subsequent video tags will set `AVCPacketType=1` and contain raw H.264 NALUs. Audio tags follow the standard FLV AAC framing (`0x08` tag, AACPacketType + payload). They are not present in the first 1024 bytes above but show up later in the same session when the camera enables talkback/microphone.

---

### Motion and event tags

Motion and smart-detect metadata are also delivered via `0x12` script tags. They were not present in the first kilobyte of the sample capture, but production cameras interleave messages such as:

```json
["event", {"motion": true, "zone": "default"}]
```

between video/audio frames whenever activity is detected.

---

### Tag summary

| Tag Type | Purpose           | Format     | Notes                              |
| -------- | ----------------- | ---------- | ---------------------------------- |
| `0x12`   | Metadata / Events | AMF0       | `onMetaData`, `onMpma`, `onClockSync`, motion events |
| `0x08`   | Audio             | AAC        | Appears once microphone/talkback is active          |
| `0x09`   | Video             | H.264/AVC  | Keyframes (`AVCPacketType=0`) and delta frames (`=1`) |

---

### Stream notes

- Real sessions start with the UniFi header + FLV header, `onMetaData`, `onMpma`, and `onClockSync` before any video frames.
- Video tags use AVC NALUs exactly as FLV expects; Protect does not wrap them in any extra framing beyond the initial uP prefix.
- Audio tags are optional and appear only when the driver advertises `hasAudio`.
- Controllers can toggle audio dynamically (`suppressAudio` setting) and expect cameras to stop emitting `0x08` tags immediately.

#### Sample hex stream breakdown (real camera → controller)

The capture below shows the first 0x200 bytes of an actual Protect session. The UniFi prefix is present (`DE 19 16 15 … 75 50`), followed by the FLV header and `onMetaData`, `onMpma`, `onClockSync`, and AVC sequence headers.

```hex
de 19 16 15 47 17 de 19 16 75 50 46 4c 56 01 07 00 00 00 09
00 00 00 00 12 00 01 22 00 00 00 00 00 00 00 02 00 0a 6f 6e
4d 65 74 61 44 61 74 61 03 00 0e 61 75 64 69 6f 42 61 6e 64
77 69 64 74 68 00 40 ef 40 00 00 00 00 00 00 0d 61 75 64 69
6f 43 68 61 6e 6e 65 6c 73 00 3f f0 00 00 00 00 00 00 0e 61
75 64 69 6f 46 72 65 71 75 65 6e 63 79 00 40 e7 70 00 00 00
00 00 00 09 63 68 61 6e 6e 65 6c 49 64 00 40 00 00 00 00 00
00 00 00 0e 65 78 74 65 6e 64 65 64 46 6f 72 6d 61 74 01 01
00 08 68 61 73 41 75 64 69 6f 01 01 00 08 68 61 73 56 69 64
65 6f 01 01 00 08 73 74 72 65 61 6d 49 64 00 40 00 00 00 00
00 00 00 00 0a 73 74 72 65 61 6d 4e 61 6d 65 02 00 10 45 30
6e 42 35 4c 63 41 71 57 69 4f 59 6a 44 4c 00 0e 76 69 64 65
6f 42 61 6e 64 77 69 64 74 68 00 41 3e 84 80 00 00 00 00 00
... (metadata continues)
00 00 00 00 00 17 00 00 00 00 01 4d 40 1f ff e1 00 1d 67 4d
40 1f 8d 8d 40 28 02 df f8 0b 70 10 10 14 00 00 0f a0 00 02
ee 02 76 82 21 1a 80 01 00 04 68 ee 38 80 ... (AVC SPS/PPS + keyframe)
```

Key sections:
- **0x0000–0x000A**: UniFi uPFLV prefix (`DE 19 16 15 47 17 DE 19 16 75 50`).
- **0x000B–0x0016**: FLV header (`FLV`, version `0x01`, flags `0x07`, header size `0x00000009`).
- **0x0017–0x00F8**: `onMetaData` AMF blob (audio/video bandwidth, FPS, resolution, stream name `E0nB5LcAqWiOYjDL`).
- **0x0150–0x01B8**: `onMpma` metadata (current/max/min bitrates).
- **0x0220–0x0280**: `onClockSync` metadata (`streamClock`, `wallClock`).
- **0x0290–0x02FF**: AVC sequence header (`avcC`, SPS `67 4D 40 1F …`, PPS `68 EE 38 80`).
- **0x0300+**: Start of keyframe data (H.264 IDR NALUs).
