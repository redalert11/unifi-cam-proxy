# Port 7550 PCAP Message Breakdown (Expected vs Observed)

Capture: `/tmp/port7550_controller_1769397986.pcap` (local capture, camera -> controller)

All camera-to-controller payloads in this capture contain the UPFLV prefix and
the FLV bootstrap (FLV header + `onMetaData` + sentinel + `onMpma` + sentinel +
`onClockSync` + sentinel). Some streams include an AVC sequence header after the
bootstrap; one stream includes additional video tags beyond the sequence header.

## Bootstrap fields

| Field | Expected (from settings/driver) | Observed (pcap) |
| --- | --- | --- |
| UPFLV prefix | `de1916154717de19167550` (11 bytes) | Present on every stream |
| FLV header flags | `0x07` (audio+video+ext) | `0x07` |
| `onMetaData` size | `290` | `290` |
| `onMpma` size | `186` | `186` |
| `onClockSync` size | `86` | `86` |
| Sentinel count | `3` | `3` |
| `audioBandwidth` | `64000` | `64000` |
| `audioChannels` | `1` | `1` |
| `audioFrequency` | `24000` | `24000` |
| `videoFps` | `50` | `50` |
| `videoWidth` | `1920` | `1920` |
| `videoHeight` | `1080` | `1080` |
| `streamId` | `1` (video2 default) | `0`, `1`, `2` (rotates per stream) |
| `channelId` | `1` (video2 default) | `0`, `1`, `2` (rotates per stream) |
| `streamName` | `ExampleStream002` (current settings) | `ExampleStream002`, `ExampleStream001`, `ExampleStream003` |
| AVC sequence header | Present after bootstrap | Present in streams 1-5, missing in stream 0 |
| Video tags | Present after AVC seq header | Present in stream 5 only |

## Per-stream payload sizes

The FLV bootstrap is 668 bytes, so the minimal payload is:

```
11 (UPFLV prefix) + 668 (bootstrap) = 679 bytes
```

Observed payload sizes:

| TCP stream | Expected | Observed |
| --- | --- | --- |
| stream 0 | 679 bytes (bootstrap only) | 679 bytes |
| stream 1 | 679 bytes (bootstrap only) | 782 bytes (679 + 103) |
| stream 2 | 679 bytes (bootstrap only) | 782 bytes (679 + 103) |
| stream 3 | 679 bytes (bootstrap only) | 782 bytes (679 + 103) |
| stream 4 | 679 bytes (bootstrap only) | 782 bytes (679 + 103) |
| stream 5 | 679 bytes (bootstrap only) | 13798 bytes (bootstrap + seq header + video tags) |

The extra 103 bytes match a full FLV video tag that contains the AVC sequence
header. Stream 5 contains additional video tags beyond the sequence header.
