# Protect image and stream settings over ONVIF

Roadmap Phase 4, part 1. Settings changed in UniFi Protect (Settings > Image, Settings > Video) are
applied to the real camera behind a Bridge camera over ONVIF. Code: `Unifi/drivers/onvif_settings.py`,
wired in `StreamDriver.apply_isp_settings` / `apply_encoder_settings` and the `ChangeIspSettings` /
`ChangeVideoSettings` handlers (`Unifi/wss_manager.py`). Background: [`protect-settings.md`](protect-settings.md).

Status 2026-11-29: applying is live-tested on Driveway (image works; the Tapo C210 ignores the bitrate).
Reporting each camera's real ranges to Protect, and learning per camera which fields it honours, is
implemented and unit-tested (section "Ranges reported to Protect"); its live test is pending.

## Switch (per camera)

Off by default, until it has been checked on each camera model. In the camera's settings file:

```json
"onvif": {
  "applySettings": true,
  "minIntervalS": 2,
  "channels": {"video1": "profile_1", "video2": "profile_2"}
}
```

| Key | Default | Meaning |
|---|---|---|
| `applySettings` | `false` | apply Protect's image and stream changes to the camera |
| `host`, `port`, `path`, `username`, `password`, `https` | from `ptz.*` | the camera's ONVIF device service; missing keys come from the `ptz` block (Driveway already has its Tapo credentials there). Without a `path`, `/onvif/device_service` and then `/onvif/service` are tried |
| `minIntervalS` | `2` | minimum time between two rounds of Set calls (at least 0.5) |
| `channels` | by size | Protect channel -> ONVIF profile token. Without it, `videoN` maps to the H.264/H.265 profile whose encoder resolution equals `streams.stream<N-1>` |
| `recheckDays` | `7` | a field the camera ignored or rejected is tried again after this many days (sooner when its encoder options change) |

## What is applied

Only fields whose value **changed** since Protect's previous message are applied. Protect sends the
whole set on every connect; replaying it would push Protect's stored values over the camera's own
each time, and switching `applySettings` on would change the camera at once. So turning the switch on
changes nothing until something is changed in Protect.

| Protect (wire field) | ONVIF operation / field | Conversion |
|---|---|---|
| `brightness` 0..100 | Imaging `SetImagingSettings` `Brightness` | `min + v/100 * (max - min)` with `GetOptions` Min/Max; whole numbers for integer ranges (0..100, 0..255), fractions for 0..1 ranges (same curve as Protect's own third-party ONVIF driver) |
| `contrast` 0..100 | `Contrast` | same |
| `saturation` 0..100 | `ColorSaturation` | same |
| `sharpness` 0..100 | `Sharpness` | same |
| `irLedMode`, `irLedLevel`, `icrSwitchMode` | `IrCutFilter` | wire `irLedMode: auto` -> `AUTO`; `manual` + `irLedLevel 0` (IR "Off") -> `ON` (filter in, always day); `manual` + level > 0 (IR "On") -> `OFF` (filter out, always night). Model values `on`/`off`/`auto*`/`custom*` are mapped the same way. Only modes listed in `GetOptions` `IrCutFilterModes` |
| `wdr` 0..3, `hdrMode` | `WideDynamicRange.Mode` / `.Level` | `wdr 0` and `hdrMode` not `superHdr` -> `OFF`; otherwise `ON`, `Level = min + wdr/3 * (max - min)` when the options give a Level range. Only modes listed in `GetOptions` |
| `video.videoN.bitRateVbrMax` (bit/s) | Media `SetVideoEncoderConfiguration` `RateControl.BitrateLimit` (kbit/s) | `round(b / 1000)`, clamped to the options' `BitrateRange`. `null` (Protect's auto bitrate) = leave the camera's value |
| `video.videoN.fps` | `RateControl.FrameRateLimit` | clamped to `FrameRateRange` (Media2: nearest of `FrameRatesSupported`); `null` = unchanged |
| `video.videoN.nMultiplier` (keyframe interval, s) | `H264.GovLength` (Media2: `@GovLength`) | `GovLength = nMultiplier * fps`, clamped to `GovLengthRange`; recomputed when fps changes |
| channel width/height | `Resolution` | **never changed** (see Limits) |

Not applied (stored and echoed as before): hue (no ONVIF field), denoise, exposure/`aeMode`, focus,
zoom, flip/mirror, digital zoom, privacy masks, LED, OSD, CBR/VBR, codec.

## How a change is applied

1. The Protect handler stores the message and replies at once, as before. It only queues the change;
   nothing on the connection loop waits for the camera (the handshake stays instant).
2. A background thread per camera takes the queued changes (merging those that arrived meanwhile),
   at most one round per `minIntervalS`.
3. Discovery (once): `GetServices`, then `GetProfiles` (Media ver10, or Media2 when only Media2 is
   offered) for the video source token and the encoder of each profile.
4. Image: `GetOptions` + `GetImagingSettings`, then one `SetImagingSettings` (`ForcePersistence`) with
   only the elements that differ from the camera, then `GetImagingSettings` again.
5. Video, per channel: `GetVideoEncoderConfiguration` + `GetVideoEncoderConfigurationOptions`, then
   `SetVideoEncoderConfiguration` with the camera's own configuration and only BitrateLimit,
   FrameRateLimit and GovLength replaced (Resolution, Encoding, Quality, Multicast, SessionTimeout are
   sent back as read), then read back.
6. The result is stored in the camera settings under `onvifState` (`isp`, `video.videoN`: `changed`,
   `requested`, `applied`, `skipped`, `accepted`, `learned`, `error`, `ts`). No Set is sent when the
   camera already has the value, or when the camera is known to ignore or reject that field
   (`skipped` then says so).
7. The read-back also teaches what the camera does with each field it was sent
   (`onvifState.encoders.<token>.fields`, see "Ranges reported to Protect").

**Replies to Protect.** Once a channel was applied the reply carries the camera's real `bitRateVbrMax`
(BitrateLimit x 1000) and `fps`, as long as Protect still asks for the value that was applied. Protect
keeps its own bitrate over the reply's, though; what makes it show the camera's value is the range
(next section). Protect 7.3.74 reads only
`mountPosition` from the `ChangeIspSettings` reply, so image values are recorded in `onvifState` and
the log only.

**When Protect sends them.** Image changes reach the camera live (probe 2026-11-28). Channel changes
(bitrate, fps, keyframe interval) are stored by Protect and sent at the next connect (evidence
`at-connect`), so they reach the camera after the Bridge camera reconnects (Bridge GUI restart or
`POST /api/cameras/<file>/restart`).

## Ranges reported to Protect

Goal: Protect's channel controls (Settings > Video: frame rate list, bitrate slider) offer what each
camera can really do. Code: `Unifi/drivers/channel_caps.py` (reply fields), the capability part of
`Unifi/drivers/onvif_settings.py` (probe, learning), called from `on_change_video_settings`.

### Where Protect 7.3.74 takes a channel's limits from

Only from the camera's **`ChangeVideoSettings` reply**, per `video.videoN`:

| Reply field | What Protect does with it |
|---|---|
| `fps` | the channel's frame rate; kept as before when missing |
| `validFpsValues` | the channel's frame-rate list (`fpsValues`) |
| `validBitrateRangeMin` / `validBitrateRangeMax` | the channel's `minBitrate` / `maxBitrate`; kept as before when missing |
| `bitRateVbrMax` | the bitrate, only when Protect has none yet. The bitrate is then **clamped into `[validBitrateRangeMin, validBitrateRangeMax]`**, and so is `minMotionAdaptiveBitRate` |
| `autoFps` / `autoBitrate` | taken when present |
| `validBitrateRangeMargin` | taken when present |
| width / height | taken from the reply |

- Protect reads these from the reply to every video settings message (the full set it sends at each
  connect), at adoption (the channels are created from the first reply; then the defaults are the last
  value of the fps list, and a minimum motion bitrate that depends on the size and is at most the bitrate
  and the maximum), after a video-mode change, and from a camera's `DeferChangeVideoSettings` event
  (which keeps Protect's bitrate, fps and idrInterval).
- Before sending, Protect clamps the stored bitrate into `minBitrate..maxBitrate`; its API refuses a
  bitrate outside them (`Bitrate … is below minimum …`).
- Protect sends `bitRateVbrMax` only for channel id 0 (High); Medium and Low bitrates never reach a
  camera. `nMultiplier` comes from Protect's `idrInterval`.
- Not from the camera: **`idrInterval`** (the reply is never read for it), and nothing channel-related
  in the hello / `ubnt_avclient_paramAgreement` (`features` only; `videoModeMaxFps` is for video modes),
  `GetSystemStats` or `GetRequest`.

So the Bridge can set the frame-rate list, the current fps and the bitrate range, and through the
range force Protect's bitrate. It cannot show a fixed keyframe interval. `autoFps`/`autoBitrate` are
Protect's own switches (ONVIF has no equivalent) and stay echoed; `validBitrateRangeMargin` is not
sent (no ONVIF equivalent).

### Mapping

| Reply field (Protect channel field) | Camera with `applySettings` (ONVIF) | Camera without |
|---|---|---|
| `validFpsValues` (`fpsValues`) | Media2 `FrameRatesSupported`; Media `FrameRateRange` lo..hi as 1 2 3 4 5 6 8 10 12 15 16 20 24 25 30 50 60 within it, plus lo, hi and the current fps. One value (the current `FrameRateLimit`) when the range is fixed, the camera ignores/rejects fps, or another channel drives the encoder | `[measured fps]` |
| `fps` (`fps`) | the fps Protect asks for in this message, snapped to the list (the background Set makes it true; Protect would otherwise undo a pending change); else the current `FrameRateLimit` | measured fps |
| `maxFps` (not read by Protect) | last of the list | measured fps |
| `validBitrateRangeMin/Max` (`minBitrate`/`maxBitrate`) | `BitrateRange` x 1000. Both = current `BitrateLimit` x 1000 when the range is fixed, the camera ignores/rejects the bitrate, or another channel drives the encoder. No `BitrateRange` published: the generic 32 kbit/s..16 Mbit/s until a Set shows what the camera does | both = measured bitrate when the flight check measured one; else the generic 32 kbit/s..16 Mbit/s |
| `bitRateVbrMax` (`bitrate` when Protect has none) | current `BitrateLimit` x 1000 when fixed; else as before, clamped into the range | measured bitrate, or the default by height (#33) |
| `nMultiplier` / GovLength | `GovLengthRange` fixed -> no Set (Protect cannot be told) | – |

Measured values come from the flight check (`streams.streamN`, `Web/onboarding.py` `stream_entry`):
`avgFps` first, because ffprobe's `r_frame_rate` (`fps`) is a time-base guess (the Front Door's 20 fps
main stream says 100). The generic bitrate range stays where nothing better is known because Protect
needs a maximum: its adoption defaults are capped by `maxBitrate`, and a missing one gives 0.

### Probe and learning (`onvifState`)

- **Probe (Get only).** When Protect sends `ChangeVideoSettings` (every connect, every stream open), at
  most every 10 min (`CAPS_REFRESH_S`): `GetServices`, `GetProfiles`, and per encoder
  `GetVideoEncoderConfiguration(s)` + `GetVideoEncoderConfigurationOptions`. Stored as
  `onvifState.channels.videoN = {encoder, profile, drivenBy}` and `onvifState.encoders.<token> =
  {options, optionsFp, current, fields, ts}` (`token` with odd characters replaced by `_`). Channels
  whose stream comes from a profile another channel drives (Driveway's video3) have `drivenBy` set to
  that channel and report fixed values. The reply uses what is stored; the first connect after
  enabling still reports the measured stream (the probe runs in the background).
- **Learning.** After each Set the read-back decides, per field it carried: changed -> `honoured`;
  accepted but unchanged -> `ignored`; an ONVIF fault on a Set with only that field -> `rejected` (a
  fault on a multi-field Set, or a timeout, teaches nothing). Options with min == max give `fixed`.
  Ignored/rejected fields are not sent again and are reported as fixed at the camera's value.
- **Re-check.** Learned fields are dropped when the encoder's options change (firmware update,
  reconfiguration: compared on every probe) or after `recheckDays` (7). Seven days: a firmware fix
  that keeps the same options is noticed within a week, and the cost is at most one Set + read-back
  per field per week, and only if the user then changes the value in Protect. Removing
  `onvifState.encoders` (camera stopped) forces a fresh start.

### What the test cameras show

| Camera | Channel | fps list / fps | Bitrate range |
|---|---|---|---|
| Tapo C210, `applySettings` on (Driveway) | High (`main`) | `[15]` / 15 | 256..2048 kbit/s; after the first ignored Set: fixed 1228 kbit/s |
| | Medium (`minor`) | `[15]` / 15 | 64..512 kbit/s (Protect never sends Medium's bitrate) |
| | Low (same `minor`, driven by Medium) | `[15]` / 15 | fixed 512 kbit/s |
| General IP3M-956E (Front Door), without ONVIF settings (today) | High 1920x1080 | `[20]` / 20 (Protect showed 100) | generic 32 kbit/s..16 Mbit/s (nothing measured) |
| | Medium 640x480 / Low 480x360 | `[10]` / 10 | generic |
| Front Door with `applySettings` on | High (`000`) | 1..30 / 20 | generic (no `BitrateRange`) until a Set; honoured -> stays, ignored -> fixed at 6144 kbit/s |
| | Medium (`001`) | 1..20 / 10 | same, 1024 kbit/s |
| | Low (go2rtc's own 480x360) | `[10]` / 10 | generic |

Front Door read-only probe 2026-11-29 (Get only): ONVIF on port 80, `/onvif/device_service`, Media
ver10 (no Media2, no PTZ); `MediaProfile000` -> encoder `000` 1920x1080 H.264, 20 fps, 6144 kbit/s,
GovLength 40, options `FrameRateRange 1..30`, `GovLengthRange 1..150`, no `BitrateRange`;
`MediaProfile001` -> `001` 640x480, 10 fps, 1024 kbit/s, GovLength 20, `FrameRateRange 1..20`.

## Guardrails

- The settings client only sends `Get*` operations, `SetImagingSettings` and
  `SetVideoEncoderConfiguration`; anything else (network, users, time, firmware, reboot, PTZ, video
  source) is refused before it leaves the Bridge.
- Resolution is never changed. Protect sends no target size, and it names High/Medium/Low once, at
  adoption, by width; a changed size would break that. A warning is logged if a camera changes its
  resolution after a Set anyway.
- One ONVIF profile is driven by one Protect channel only (the first one that maps to it). On Driveway
  the Tapo's 720p sub-stream feeds both Medium and Low, so `video2` drives it and `video3` is skipped.
  JPEG profiles are never used.
- Rate limit: `minIntervalS` between rounds; changes arriving meanwhile are merged.
- A camera that rejects a Set, or has no Imaging service, is logged and recorded; the reply to Protect
  is never an error because of it.
- Every Set is logged with the values before and after (`ONVIF SetImagingSettings raw_vs1: Brightness
  50 -> 70`, then `... after: Brightness 70`). Credentials are never logged.

## Tapo C210 (Driveway), from read-only probes 2026-11-29

Firmware 1.1.1 Build 241224, ONVIF on :2020, single endpoint `/onvif/service`. Services: device,
Media (ver10) **only, no Media2**, events, analytics, Imaging, PTZ, deviceIO.

| Profile | Encoder token | Size | Bitrate now / range (kbit/s) | fps | GovLength |
|---|---|---|---|---|---|
| `profile_1` (mainStream) | `main` | 2304x1296 H.264 Main | 1228 / 256..2048 | 15 (fixed 15..15) | 25 (fixed 25..25) |
| `profile_2` (minorStream) | `minor` | 1280x720 H.264 Main | 512 / 64..512 | 15 (fixed) | 25 (fixed) |
| `profile_3` (jpegStream) | `jpeg` | 640x360 JPEG | - | 1 | - |

Imaging (video source `raw_vs1`): Brightness, ColorSaturation, Contrast, Sharpness, each 0..100,
all at 50. **No IrCutFilter, no WideDynamicRange, no exposure** in `GetOptions`, so IR/day-night and
WDR from Protect are skipped on this camera (logged as skipped). What the C210 can take over ONVIF:
the four image sliders. The bitrate is in the options, but the live test showed the C210 ignores it
(see "Live test" below); fps and keyframe interval are fixed.

Protect's defaults ask for more than the C210 does: High 4 Mbit/s -> capped to 2048 kbit/s; Medium
2 Mbit/s -> 512 kbit/s.

## Live test (Driveway, with the owner's OK)

Driveway only. Values to restore afterwards: Brightness 50 and
main-stream bitrate 1228 kbit/s.

1. Enable: stop Driveway in the Bridge GUI (or `POST /api/cameras/00005E005302_Settings.json/stop`), add
   `"onvif": {"applySettings": true}` to `00005E005302_Settings.json`, start it again.
2. Image: in Protect, Driveway > Settings > Image, set Brightness to 70. Expected within ~2 s, in the
   camera log: `ONVIF SetImagingSettings raw_vs1: Brightness 50 -> 70` and `... after: Brightness 70`;
   `onvifState.isp.applied = {"brightness": 70}`; the Tapo's picture gets brighter.
3. Bitrate: in Protect, Driveway > Settings > Video, High channel: turn auto bitrate off and set 1.5 Mbit/s.
   Protect sends it at the next connect: restart Driveway from the Bridge GUI. Expected:
   `ONVIF SetVideoEncoderConfiguration main (video1, profile_1): bitrate_kbps 1228 -> 1500`, then
   `after: bitrate_kbps 1500, fps 15, gov_length 25, 2304x1296`; `onvifState.video.video1.applied.bitRateVbrMax = 1500000`;
   Protect's High channel shows 1.5 Mbit/s and live view/recording continue (the Tapo may restart its
   RTSP stream once; go2rtc reconnects).
4. Revert: Brightness back to 50 in Protect; High bitrate back to 1228 kbit/s + restart (auto bitrate
   would leave the camera at 1500); or switch `applySettings` off and set the Tapo back in the Tapo app.

### Result, 2026-11-29 (after #80, Protect 7.3.74)

- **Image: works.** Brightness 50 -> 70 in Protect: `ONVIF SetImagingSettings raw_vs1: Brightness 60 -> 70`
  (the slider passed 60 first; the rounds were 2 s apart, as `minIntervalS` intends), read-back 70, the
  picture got brighter. Back to 50 in Protect: applied live, read-back 50.
- **Bitrate: the Tapo C210 ignores it.** High set to 1.5 Mbit/s (auto off) + Driveway restart: the Bridge
  sent `SetVideoEncoderConfiguration main: bitrate_kbps 1228 -> 1500`, the camera answered without a
  fault, but the read-back (and a fresh `GetVideoEncoderConfiguration` later) still said 1228. The reply
  to Protect reported the camera's real 1228000; Protect keeps showing the value it was given
  (1.5 Mbit/s) in its own channel settings. Live view and recording were unaffected.
- So on the C210 only the image sliders change anything. Other ONVIF cameras may honour the bitrate.
- Driveway keeps `onvif.applySettings: true`.

## Live test: ranges

Read the camera's channels from Protect (read-only: `fps`, `fpsValues`, `bitrate`,
`minBitrate`, `maxBitrate`, `minMotionAdaptiveBitRate`) and the camera log. Restarts are Bridge-camera
restarts (Bridge GUI or `POST /api/cameras/<file>/restart`); Protect sends channel settings at connect.

Before (Protect, 2026-11-29): Driveway High `fps 15`, `fpsValues [1..15]`, `bitrate 4000000`,
`minBitrate 32000`, `maxBitrate 16000000`, `minMotionAdaptiveBitRate 1500000`, `autoBitrate true`;
Medium/Low `bitrate 2000000`, `minMotionAdaptiveBitRate 750000`. Front Door (Bridge) High `fps 100`,
`fpsValues [1..30, 100]`; Medium/Low `fps 10`, `fpsValues [1..10]`, `bitrate 300000`. Tapo main
encoder 1228 kbit/s.

1. **Without ONVIF (Front Door (Bridge), Test Camera).** Restart once. Expected: Front Door High `fps 20`,
   `fpsValues [20]`; Medium/Low `fpsValues [10]`; Test Camera all `fpsValues [15]`; bitrate ranges unchanged
   (32000..16000000).
2. **Driveway, first restart.** The camera log shows `ONVIF settings: encoder capabilities read for
   video1=main, video2=minor, video3=minor (driven by video2)`; `onvifState.encoders.main.options =
   {bitrate_kbps [256, 2048], fps [15, 15], gov_length [25, 25]}`. Protect's channels still show the
   old ranges (the probe finished after the reply).
3. **Second restart.** Protect: High `fpsValues [15]`, `minBitrate 256000`, `maxBitrate 2048000`,
   `bitrate 2048000` (clamped from 4 Mbit/s); Medium `512000` max, `bitrate 512000`; Low `minBitrate =
   maxBitrate = bitrate = 512000`.
4. **Third restart.** Protect now sends High 2048000 (changed): log `SetVideoEncoderConfiguration main:
   bitrate_kbps 1228 -> 2048`, `after: bitrate_kbps 1228`, then `ONVIF encoder main ignored
   bitrate_kbps (asked 2048, camera keeps 1228)`; `onvifState.encoders.main.fields.bitrate_kbps.status
   = ignored`.
5. **Fourth restart.** Protect: High `minBitrate = maxBitrate = bitrate = 1228000`,
   `minMotionAdaptiveBitRate 1228000`; no `SetVideoEncoderConfiguration` in the log (not retried).
   Check that Settings > Video in the Protect UI still opens and saves for Driveway with a one-value
   slider (min == max is new to Protect's UI; the API accepts it).
6. Live view and recording continue throughout (nothing on the stream changes).

Restore / undo: the Tapo itself is unchanged (it ignored every bitrate). To return Protect to the old
values, set `onvif.applySettings` false (or revert this change) and restart: the ranges go back to
32000..16000000 and the fps list to the measured `[15]`; Protect keeps `bitrate 1228000` until it is
set to 4000000 again in Protect (High) and 2000000 (Medium/Low). Front Door's `fps 100` is not worth
restoring (it never was real).

## Not done yet

- A live test of the ranges (procedure below in "Live test: ranges").
- Reading the camera's current image values at connect (today only changes are applied and recorded).
- Denoise, exposure, focus, CBR/VBR and codec; a per-model capability profile from the add-camera probe.
- Telling Protect the keyframe interval: Protect 7.3.74 never reads it from the camera.
