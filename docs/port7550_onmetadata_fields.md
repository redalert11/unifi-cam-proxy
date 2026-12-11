## Frame 355 · Full 668-byte Bootstrap Payload

**Capture**: a real camera (`real-camera.pcap`, not in this repo)  
**Packet**: frame 355 (`tcp.stream==3`, Cam → Ctrl, 734 B on the wire)  
This single TCP segment contains the entire extFLV bootstrap that Protect expects before it will request the AVC sequence header: FLV header, the `onMetaData` script object, a padding sentinel, plus the first telemetry burst (`onMpma` + `onClockSync`). The raw hex dump is 668 bytes long.

### Byte-layout overview

| Range (hex) | Len (B) | Description | Key bytes | Null-driver source |
| --- | --- | --- | --- | --- |
| `0x0000–0x0002` | 3 | Signature `"FLV"` | `46 4c 56` | `build_flv_header()` |
| `0x0003` | 1 | Version | `01` | `build_flv_header()` |
| `0x0004` | 1 | Flags (audio+video+ext) | `07` | `build_flv_header(has_audio)` |
| `0x0005–0x0008` | 4 | Header length | `00 00 00 09` | `build_flv_header()` |
| `0x0009–0x000c` | 4 | PreviousTagSize0 | `00 00 00 00` | `build_flv_header()` |
| `0x000d–0x0017` | 11 | Tag #1 header (`TagType=0x12`, `DataSize=0x0122`) | `12 00 01 22 …` | `build_onmetadata_tag()` |
| `0x0018–0x0139` | 290 | Tag #1 payload (`onMetaData`) | — | `build_onmetadata_tag()` |
| `0x013a–0x013d` | 4 | PreviousTagSize1 | `00 00 01 2d` | `_build_script_tag()` footer |
| `0x013e–0x014d` | 16 | Alignment sentinel | `00 01 5f 90 … 24 8e 7a` | `_TELEMETRY_PREFIX` constant |
| `0x014e–0x0158` | 11 | Tag #2 header (`DataSize=0x00BA`) | `12 00 00 ba …` | `build_onmpma_tag()` (`_REFERENCE_ONMPMA`) |
| `0x0159–0x0212` | 186 | Tag #2 payload (`onMpma`) | — | `build_onmpma_tag()` (`_REFERENCE_ONMPMA`) |
| `0x0213–0x0216` | 4 | PreviousTagSize2 | `00 00 00 c5` | `build_onmpma_tag()` footer |
| `0x0217–0x0226` | 16 | Alignment sentinel | `00 01 5f 90 … 24 8e 7a` | `_TELEMETRY_PREFIX` constant |
| `0x0227–0x0231` | 11 | Tag #3 header (`DataSize=0x0056`) | `12 00 00 56 …` | `build_onclocksync_tag()` |
| `0x0232–0x0287` | 86 | Tag #3 payload (`onClockSync`) | — | `build_onclocksync_tag()` |
| `0x0288–0x028b` | 4 | PreviousTagSize3 | `00 00 00 61` | `_build_script_tag()` footer |
| `0x028c–0x029b` | 16 | Alignment sentinel | `00 01 5f 90 … 24 8e 7a` | `_TELEMETRY_PREFIX` constant |

> The repeated 16-byte sentinel `00015f90000000000000000000248e7a` also appears after the AVC sequence header and other control tags; Protect’s parser uses it to align FLV data inside the TCP stream.

### Tag #1 — `onMetaData` (DataSize = 0x0122)

Offsets below are measured from the start of the FLV payload byte (`0x00` = tag type `0x12` at offset `0x0018` in the frame). Raw bytes are big-endian doubles/booleans exactly as captured.

| Key | AMF type | Value | Raw bytes (hex) | Offset (hex / dec) | Null-driver / ffmpeg source |
| --- | --- | --- | --- | --- | --- |
| `audioBandwidth` | Number | 64000.0 | `40ef400000000000` | `0x0037` / 55 | `audio_cfg["bitRate"]` (default 64 kbps) |
| `audioChannels` | Number | 1.0 | `3ff0000000000000` | `0x004f` / 79 | `audio_cfg["channels"]` |
| `audioFrequency` | Number | 48000.0 | `40e7700000000000` | `0x0068` / 104 | `audio_cfg["sampleRate"]` (`-ar` in ffmpeg) |
| `channelId` | Number | 0.0 | `0000000000000000` | `0x007c` / 124 | `StreamConfig.channel_id` |
| `extendedFormat` | Boolean | `true` | `01` | `0x0095` / 149 | Hard-coded `True` |
| `hasAudio` | Boolean | `true` | `01` | `0x00a1` / 161 | `audio_cfg["enabled"]` |
| `hasVideo` | Boolean | `true` | `01` | `0x00ad` / 173 | Hard-coded `True` |
| `streamId` | Number | 0.0 | `0000000000000000` | `0x00b9` / 185 | Mirrors `channel_id` |
| `streamName` | String | `ExampleStream004` | `0010…` | `0x00ce` / 206 | `cfg.stream_name` (`ffmpeg` `-f flv` stream key) |
| `videoBandwidth` | Number | 10000000.0 | `416312d000000000` | `0x00f1` / 241 | `cfg.bitrate` / ffmpeg `-b:v` |
| `videoFps` | Number | 24.0 | `4038000000000000` | `0x0104` / 260 | `cfg.fps` / ffmpeg `-r` |
| `videoHeight` | Number | 1512.0 | `4097a00000000000` | `0x011a` / 282 | `cfg.height` / ffmpeg `-s` |
| `videoWidth` | Number | 2688.0 | `40a5000000000000` | `0x012f` / 303 | `cfg.width` / ffmpeg `-s` |

> The AMF object terminates immediately after `videoWidth` (`00 00 09`). There are no extra vendor-specific keys in this tag.

### Tag #2 — `onMpma` telemetry (DataSize = 0x00BA)

Offsets reference the frame start; subtract `0x0159` if you need the position inside the tag payload.

| Key | Type | Value(s) | Offset (hex / dec) | Null-driver source / notes |
| --- | --- | --- | --- | --- |
| `cs` | Object | `cur=10000000.0`, `max=10000000.0`, `min=32000.0` | `0x0168` / 360 | Copied verbatim from `_REFERENCE_ONMPMA` |
| `m` | Object | `cur=3062500.0`, `max=10000000.0`, `min=2000000.0` | `0x0199` / 409 | `_REFERENCE_ONMPMA` |
| `r` | Number | 0.0 | `0x01ca` / 458 | `_REFERENCE_ONMPMA` |
| `sp` | Object | `cur=10000000.0`, `max=10000000.0`, `min=0.0` | `0x01d7` / 471 | `_REFERENCE_ONMPMA` |
| `t` | Number | 3062500.0 | `0x0208` / 520 | `_REFERENCE_ONMPMA` |

Each object entry follows AMF0 encoding (`type=0x03`, key length, number of `cur`/`max`/`min` doubles, object end `00 00 09`).

### Tag #3 — `onClockSync` telemetry (DataSize = 0x0056)

| Key | Type | Value | Offset (hex / dec) | Null-driver source |
| --- | --- | --- | --- | --- |
| `streamClock` | Number | 0.0 | `0x023b` / 571 | `time.monotonic() - _clock_sync_stream_base` |
| `streamClockBase` | Number | 26620.0 | `0x0259` / 601 | `_clock_sync_wall_base` (set at driver init) |
| `wallClock` | Number | 1763352092128.0 | `0x026d` / 621 | `time.time()` at emit time |

These doubles give Protect the camera’s current PTS/RTS base before it requests the AVC sequence header.

### Refresh instructions

Use the same command to grab the hex payload from any future capture:

```bash
tshark -r real-camera.pcap \
  -Y "frame.number==355" -T fields -e data > /tmp/frame355.hex
```

Feed the string into this helper to regenerate the layout and tables (it dumps each script tag’s AMF fields together with their offsets):

```python
import binascii, struct

hex_data = open("/tmp/frame355.hex").read().strip()
data = binascii.unhexlify(hex_data)

def read_object(buf, idx, base_offset):
    fields = []
    while True:
        key_len = int.from_bytes(buf[idx:idx+2], "big"); idx += 2
        if key_len == 0 and buf[idx] == 0x09:
            idx += 1
            break
        key = buf[idx:idx+key_len].decode(); idx += key_len
        t = buf[idx]; idx += 1
        value_offset = base_offset + idx
        if t == 0:  # Number
            raw = buf[idx:idx+8]; idx += 8
            val = struct.unpack(">d", raw)[0]
        elif t == 1:  # Boolean
            val = bool(buf[idx]); idx += 1
        elif t == 2:  # String
            sl = int.from_bytes(buf[idx:idx+2], "big"); idx += 2
            val = buf[idx:idx+sl].decode(); idx += sl
        elif t == 3:  # Object
            child_fields, idx = read_object(buf, idx, base_offset)
            val = {k: v for k, v, _ in child_fields}
        else:
            raise ValueError(f"Unhandled type {t:#x}")
        fields.append((key, val, value_offset))
    return fields, idx

def parse_script_tag(payload, frame_offset):
    idx = 0
    assert payload[idx] == 0x02
    idx += 1
    strlen = int.from_bytes(payload[idx:idx+2], "big"); idx += 2
    name = payload[idx:idx+strlen].decode(); idx += strlen
    assert payload[idx] == 0x03; idx += 1
    fields, _ = read_object(payload, idx, frame_offset)
    print(f"{name} (frame offset 0x{frame_offset:04x})")
    for key, val, offs in fields:
        print(f"  {key:<12} {val}  @ 0x{offs:04x}")
    print()

parse_script_tag(data[0x18:0x18+0x0122], 0x0018)   # onMetaData
parse_script_tag(data[0x0159:0x0213], 0x0159)      # onMpma
parse_script_tag(data[0x0232:0x0288], 0x0232)      # onClockSync
```

Update the tables whenever the capture changes (new firmware, different telemetry values, etc.) so our emulator always mirrors the exact bytes Protect expects. The summary ranges at the top should continue to add up to 668 bytes.
