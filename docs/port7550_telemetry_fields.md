## Port 7550 Telemetry Tags (`onMpma` + `onClockSync`)

**Capture**: a real camera (`real-camera.pcap`, not in this repo)  
**Packets**: same frame 355 burst described in `debug/port7550_onmetadata_fields.md`

After the FLV header + `onMetaData`, the camera injects two telemetry script tags back-to-back before the controller sends the control head:

| Range (hex) | Len (B) | Description | Key bytes | Null-driver source |
| --- | --- | --- | --- | --- |
| `0x014e–0x0158` | 11 | Tag header (`TagType=0x12`, `DataSize=0x00BA`) | `12 00 00 ba …` | `_REFERENCE_ONMPMA` |
| `0x0159–0x0212` | 186 | `onMpma` payload | — | `_REFERENCE_ONMPMA` |
| `0x0213–0x0216` | 4 | PreviousTagSize (`00 00 00 c5`) | — | `_REFERENCE_ONMPMA` |
| `0x0217–0x0226` | 16 | Sentinel `00015f90…248e7a` | `_TELEMETRY_PREFIX` |
| `0x0227–0x0231` | 11 | Tag header (`TagType=0x12`, `DataSize=0x0056`) | `12 00 00 56 …` | `_build_onclocksync_tag()` |
| `0x0232–0x0287` | 86 | `onClockSync` payload | — | `_build_onclocksync_tag()` |
| `0x0288–0x028b` | 4 | PreviousTagSize (`00 00 00 61`) | — | `_build_script_tag()` footer |

### Tag #2 — `onMpma` (DataSize = 0x00BA)

All values are AMF0 objects/numbers copied verbatim from `_REFERENCE_ONMPMA`, so the null driver currently sends the same telemetry blob for every stream regardless of live bitrate.

| Key | Type | Value(s) | Offset (hex / dec) | Source |
| --- | --- | --- | --- | --- |
| `cs` | Object | `cur=10000000.0`, `max=10000000.0`, `min=32000.0` | `0x0168` / 360 | `_REFERENCE_ONMPMA` |
| `m` | Object | `cur=3062500.0`, `max=10000000.0`, `min=2000000.0` | `0x0199` / 409 | `_REFERENCE_ONMPMA` |
| `r` | Number | 0.0 | `0x01ca` / 458 | `_REFERENCE_ONMPMA` |
| `sp` | Object | `cur=10000000.0`, `max=10000000.0`, `min=0.0` | `0x01d7` / 471 | `_REFERENCE_ONMPMA` |
| `t` | Number | 3062500.0 | `0x0208` / 520 | `_REFERENCE_ONMPMA` |

### Tag #3 — `onClockSync` (DataSize = 0x0056)

This tag *is* dynamic; the driver rebuilds it every time using `_build_onclocksync_tag()`.

| Key | Type | Value | Offset (hex / dec) | Null-driver source |
| --- | --- | --- | --- | --- |
| `streamClock` | Number | IDR elapsed (`time.monotonic() - _clock_sync_stream_base`) | `0x023b` / 571 | `_build_onclocksync_tag()` |
| `streamClockBase` | Number | `_clock_sync_wall_base` | `0x0259` / 601 | set once at driver init |
| `wallClock` | Number | `time.time()` when tag sent | `0x026d` / 621 | `_build_onclocksync_tag()` |

### Refresh instructions

1. Extract the telemetry hex blob from a new PCAP:
   ```bash
   tshark -r <pcap> -Y "frame.number==355" -T fields -e data > /tmp/frame355.hex
   ```
2. Use this helper to print the parsed fields/offsets:
   ```python
   import binascii, struct

   data = binascii.unhexlify(open("/tmp/frame355.hex").read().strip())
   on_mpma = data[0x0159:0x0213]
   on_clock = data[0x0232:0x0288]

   def dump_script(tag_bytes, frame_offset):
       idx = 0
       assert tag_bytes[idx] == 0x02
       idx += 1
       strlen = int.from_bytes(tag_bytes[idx:idx+2], "big"); idx += 2
       name = tag_bytes[idx:idx+strlen].decode(); idx += strlen
       assert tag_bytes[idx] == 0x03; idx += 1
       print(f"{name} (frame offset 0x{frame_offset:04x})")
       while True:
           key_len = int.from_bytes(tag_bytes[idx:idx+2], "big"); idx += 2
           if key_len == 0 and tag_bytes[idx] == 0x09:
               break
           key = tag_bytes[idx:idx+key_len].decode(); idx += key_len
           t = tag_bytes[idx]; idx += 1
           offset = frame_offset + idx
           if t == 0:
               val = struct.unpack(">d", tag_bytes[idx:idx+8])[0]; idx += 8
           elif t == 1:
               val = bool(tag_bytes[idx]); idx += 1
           elif t == 3:
               # nested object with cur/max/min triples
               sub = {}
               while True:
                   klen = int.from_bytes(tag_bytes[idx:idx+2], "big"); idx += 2
                   if klen == 0 and tag_bytes[idx] == 0x09:
                       idx += 1
                       break
                   sub_key = tag_bytes[idx:idx+klen].decode(); idx += klen
                   assert tag_bytes[idx] == 0; idx += 1
                   sub[sub_key] = struct.unpack(">d", tag_bytes[idx:idx+8])[0]; idx += 8
               val = sub
           else:
               raise ValueError(f"Unhandled type {t}")
           print(f"  {key:<3} {val} @0x{offset:04x}")
       print()

   dump_script(on_mpma, 0x0159)
   dump_script(on_clock, 0x0232)
   ```
3. Update the tables above with the new numbers and (if needed) adjust `_REFERENCE_ONMPMA` or `_build_onclocksync_tag()` so the emulator stays byte-for-byte aligned with the real device.
