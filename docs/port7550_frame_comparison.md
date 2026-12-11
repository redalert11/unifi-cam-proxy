## Port 7550 · Stream‑Bootstrap Comparison

This table compares the first few control/video frames emitted by a real camera (capture `real-camera.pcap`, not in this repo) with our most recent null‑driver capture (`debug/pcap_all.pcap`, Stream 3).

| Step | Real camera | Null driver (latest capture) | Notes |
| --- | --- | --- | --- |
| TCP SYN | frame 306 · 1.418862 s · 74 B | frame 105 · 0.000000 s · 74 B | Handshake still clean. |
| TCP SYN‑ACK | frame 307 · 1.419034 s · 74 B | frame 106 · 0.000374 s · 74 B | – |
| TCP ACK | frame 308 · 1.419210 s · 66 B | frame 107 · 0.000461 s · 66 B | – |
| `onMetaData` + telemetry | frame 355 · 1.542675 s · 734 B (668 B payload) | frame 52 · 0.495 s · 668 B | ✅ Bootstrap now matches byte-for-byte: FLV header + `onMetaData` + sentinel + `onMpma` + sentinel + `onClockSync`. Controller ACK is frame 53. |
| ACK `onMetaData` | frame 356 · 1.542862 s · 66 B | frame 53 · 0.497 s · 66 B | – |
| AVC sequence header | frame 357 · 1.543020 s · 147 B (81 B payload) | frame 54 · 0.500 s · 81 B | We now send the precomputed AVC DecoderConfigurationRecord immediately after the bootstrap, matching the real camera. |
| ACK `avc_seq_hdr` | frame 358 · 1.543054 s · 66 B | frame 55 · 0.500 s · 66 B | – |
| Controller `control_head` | frame 359 · 1.545804 s · 93 B (`00020003…`) | frame 56/58 · 0.501–0.567 s · 31 B total | Controller still sends the `00020003…` payload in two fragments; we ACK each chunk (frames 57 and 59) just like the reference stream handled the combined packet. |
| Telemetry replay | frame 355 · second burst after control head | frame 60 · 0.568 s · 350 B | After the control head/tail exchange we replay the telemetry sequence (`onMpma`+`onClockSync`) in a single packet, mirroring the real camera’s second burst. |
| ACK telemetry | frame 356/359 follow-up | frame 61 · 0.626 s · 0 B | Controller ACKs the replayed telemetry. |
| Idle keepalive | frame 360+ (control tail) | frame 62–63 · 0.672–0.713 s · tiny ACKs | Protect’s small 4- and 0-byte packets line up with the reference connection’s keepalive. |
| Keyframe chunk 1 | frame 361 · 1.546255 s · 1514 B (MTU) | not observed | Controller still closes before accepting primed IDR slices. |
| Stream close | controller keeps connection open | frame 75 · 0.889 s · FIN from camera | Protect now keeps the socket open long enough for us to send telemetry and the sequence header; the camera initiates the close during the large video burst. |

### Local controller‑bound bin capture (`debug/port7550_controller_bytes.bin`)

This file is outbound‑only bytes (no TCP handshake or controller replies). Observed structure:

- UPFLV prefix present (`de1916154717de19167550`), followed by FLV header (`flags=0x07`).
- `onMetaData` script tag (`DataSize=290`, `timestamp=0`), followed by sentinel `00015f90...248e7a`.
- `onMpma` script tag (`DataSize=186`, `timestamp=0`), followed by sentinel.
- `onClockSync` script tag (`DataSize=86`, `timestamp=0`), followed by sentinel.
- First video tag immediately after the third sentinel (`TagType=0x09`, `DataSize=72`, `timestamp=0`), consistent with an AVC sequence header.
- No `control_head`, ACKs, or telemetry replay in this capture (controller‑originated traffic is not present).

### Controller pcap capture (`/tmp/port7550_controller.pcap`)

Observed from a local tcp capture to `192.0.2.1:7550`:

- 6 short TCP conversations, each ~11 frames (~5 inbound, ~6 outbound).
- Outbound bytes per session: ~1095–1182 bytes (bootstrap + telemetry only).
- No sustained video frames in any session (connections close before a video burst).
- `streamName` rotates between sessions (examples):
  - `ExampleStream001`
  - `ExampleStream002`
  - `ExampleStream003`

This confirms the controller issues new stream names across sessions and that our current captures are not carrying the AVC sequence header or subsequent video tags.

### How to refresh this table later

1. **Capture a new test run** using `python debug/run_main_with_capture.py` so that `debug/pcap_all.pcap` contains the latest null-driver traffic.
2. **Grab a reference stream** from a real camera's PCAP (`real-camera.pcap` below; captures are not kept in this repo).
3. **Collect timing/size data** with `tshark`. Typical commands:
   ```bash
   tshark -r real-camera.pcap \
     -Y "tcp.stream==3 && frame.number>=300 && frame.number<=370" \
     -T fields -e frame.number -e frame.time_relative -e ip.src -e ip.dst -e tcp.len -e frame.len

   tshark -r debug/pcap_all.pcap \
     -Y "tcp.port==7550 && tcp.stream==2 && frame.number<=40" \
     -T fields -e frame.number -e frame.time_relative -e ip.src -e ip.dst -e tcp.len -e frame.len
   ```
   Adjust `tcp.stream` and frame ranges as needed; the report in `debug/port7550_report.md` lists the stream/frame IDs to target.
4. **Verify payload lengths** for key FLV tags (metadata, telemetry, `avc_seq_hdr`, keyframes) using `-T fields -e data` or `-V` dumps to confirm we haven’t trimmed/altered bytes compared to the real camera's capture.
5. **Update the table** above with the new frame numbers, timestamps, and lengths so we can quickly spot regressions in ordering, pacing, or missing payloads.

Recording these commands here should make it obvious how to regenerate the comparison without re‑deriving the filters from scratch.
