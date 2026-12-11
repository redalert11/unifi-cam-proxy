# Protect settings: what the camera receives, and how the Bridge should honour it

Goal: configure a Bridge camera from UniFi Protect like a real one. Protect is the place where
bitrate, frame rate, image, zones and detections are set; the Bridge applies them to the real
camera, the stream normaliser or Frigate, and tells Protect the truth about what it applied.

Status 2026-11-28, Protect 7.3.74. Sources: every message Protect sent to five test cameras
and a real G4 Dome (about 40,000 messages in the `wss.*.tcp_in.log` files), Protect's camera
objects (bootstrap), Protect's own logs (read-only), and controlled changes on Test Camera.

---

## 1. How settings travel

```
Protect database (camera object)          camera (the Bridge)
  channels[], ispSettings, osdSettings,      ── Change*Settings ──►  apply, store
  recordingSettings, smartDetectSettings,    ◄── reply (applied) ──   reply with what is really applied
  talkbackSettings, ledSettings, ...
```

- **On every connect** Protect sends the camera a full set: device name/time zone, video
  (all channels), ISP (image), OSD (overlay), audio events, motion (analytics + smart motion),
  smart detection, talk-back, LED/sound, brightness, clarity zones, PTZ auto-track, weather.
  Then it opens the push streams it needs (`ChangeVideoSettings` with `avSerializer`).
- **Replies matter.** Protect stores what the camera *replies*, not what it asked for. Example:
  the `ChangeVideoSettings` reply sets the channel width/height/bitrate Protect shows and uses for
  "Auto" quality (#25, #31, #33).
- **Changes while connected (open question).** Four channel changes made through Protect's API on
  Test Camera (bitrate, fps, keyframe interval, auto bitrate; 2026-11-28 18:11-18:13 UTC) were stored
  by Protect (HTTP 200, bootstrap updated) but **no message reached the camera**. After a
  reconnect the new values arrived (`bitRateVbrMax: 3000000`, `fps: 10`). Whether Protect pushes
  live to real cameras, or reconnects them, is not known yet (test in section 6).

## 2. Everything Protect sends

| Message | Fields (seen) | What it is in Protect | Bridge today | Backend to honour it |
|---|---|---|---|---|
| `ChangeVideoSettings` | per channel `videoN`: see section 3; `audio.bitRate/volume`; `downScaleMode` | Settings > Video (quality, fps, bitrate, keyframe interval), and opening/closing push streams | starts/stops the push per channel; reply reports sizes/fps/bitrate | **camera** (ONVIF encoder) or **normaliser** |
| `ChangeIspSettings` | `brightness contrast saturation hue sharpness denoise`, `wdr hdrMode aeMode`, `flip mirror autoFlipMirror`, IR: `icrSwitchMode icrSensitivity icrCustomValue irLedMode irLedLevel enableExternalIr colorNightVision`, `focusMode focusPosition touchFocusX/Y zoomPosition`, digital zoom `dZoomScale dZoomCenterX/Y dZoomStreamId`, `lensDistortionCorrection enable3dnr aggressiveAntiFlicker smokeCoverMode spotlightDuration masks` | Settings > Image (and privacy masks) | stored + echoed; with `onvif.applySettings` brightness/contrast/saturation/sharpness/IR/WDR go to the camera over ONVIF Imaging ([onvif-settings.md](onvif-settings.md)) | **camera** (ONVIF Imaging) for image/IR/focus; **normaliser** for flip/mirror, digital zoom, privacy masks |
| `ChangeOsdSettings` | per stream `_1.._4`: `enableDate enableLogo enableStreamerStatsLevel tag`; `datetimeFormat overlayLocation` | Overlay: name, date, logo | stored + echoed | **normaliser** (ffmpeg `drawtext`) or camera OSD (ONVIF) |
| `ChangeDeviceSettings` | `name timezone analyticsMode` | camera name, NVR time zone | stored | **Frigate** camera label, normaliser OSD text |
| `ChangeAnalyticsSettings` | `zones.N.coord` (0-1000 polygon), `zones.N.level` (100 - sensitivity), `sendEvents sendPulse pulsePeriodSec lingerEventStart/StopMSec eventMaxDurationMSec suppressIlluminationSurge bgmodel` | motion detection zones + sensitivity | stored + echoed; simulated motion uses it | **Frigate** motion (`motion.mask`, threshold from `level`); event timing in the translator |
| `ChangeSmartMotionSettings` | `enable`, `zones.N.coord/level`, linger/max durations | "smart motion" (newer motion algorithm) | stored + acked | **Frigate** motion, as above |
| `ChangeSmartDetectSettings` | `enableSmartDetect` (person/vehicle/animal/...), `zones.N.{coord, objectTypes, sensitivity}`, `excludeZones loiterZones lines intelligenceZones secondLensZones`, `eventStart/StopMSec`, `recognitionAccuracy.face/licensePlate`, `reVerificationPolicy`, `enableTamperDetection region` | Smart detections: object types and zones | stored + acked; simulated smart events | **Frigate** `objects.track`, `zones` (+ `objects` filter per zone), `min_score` from sensitivity; loiter zones → zones `l<id>_<s>` with `loitering_time`; lines detected by the Bridge from Frigate's tracks ([`frigate.md`](frigate.md)) |
| `ChangeAudioEventsSettings` | `enableAlrm{Smoke,Cmonx,Siren,BabyCry,Speak,Bark,Burglar,CarHorn,GlassBreak}`, `recordEvent*`, `sendPulse` | audio detections | stored + echoed; simulated audio | **Frigate** audio `listen` list |
| `ChangeTalkbackSettings` | `typeIn serverudp`, `typeFmt aac`, `samplingRate 22050`, `channels bitsPerSample quality bindAddr bindPort 7004` | two-way audio | reply carries the camera's own UDP port; audio played into go2rtc's talk-back track ([talkback.md](talkback.md)) | **go2rtc** send track |
| `ChangePTZAutoTrackSettings` | `trackTimeoutSec backToPresetPosition` | PTZ auto-tracking | stored + acked | **Frigate** `onvif.autotracking` |
| `Center ContinuousMove RelativePosition Preset Zoom GetCurrentPosition Enable/DisablePtzControl` | x/y, steps, preset index | PTZ controls | done for ONVIF (#29) | camera (ONVIF PTZ) |
| `ChangeClarityZones` | `autoMode zones` | clarity zones (encoder ROI) | stored + echoed | normaliser ROI later; else echo |
| `ChangeBrightnessSettings` | `autoBrightness brightness` | LCD/LED brightness (doorbells/LED) | stored + acked | echo |
| `ChangeSoundLedSettings`, `ChangeInterfaceSettings`, `AudioAgentChangeTuning`, `SendWeatherUpdate` | LED, speaker volume, doorbell UI, weather | device extras | stored + acked | echo (speaker volume -> talk-back gain in Phase 4) |
| `GetRequest` (`what: snapshot`, `quality`) | snapshot upload URL | thumbnails, event crops | done (uploads a JPEG) | Frigate snapshot later (better crops) |
| `UpdateFaceDBRequest`, `UpdateUsernamePassword`, `EnableLogging`, `StopService (ssh)`, `NetworkStatus`, `AnalyticsTest`, `SmartMotionTest`, `ubnt_avclient_*` | housekeeping | – | acked | echo |

## 3. Video channels in detail

Protect's model (bootstrap `channels[]`, Test Camera):

| channel | name | size | fps | bitrate | idrInterval | autoFps / autoBitrate |
|---|---|---|---|---|---|---|
| 0 → `video1` | High | 1920×1080 | 15 | 4,000,000 | 5 | false / false |
| 1 → `video2` | Medium | 1280×720 | 15 | 2,000,000 | 2 | true / true |
| 2 → `video3` | Low | 640×360 | 15 | 300,000 | 1 | true / true |

Plus `minBitrate 32000`, `maxBitrate 16000000`, `fpsValues`, `minClientAdaptiveBitRate`,
`minMotionAdaptiveBitRate`, `enabled`, RTSP flags.

How they arrive in `ChangeVideoSettings.video.videoN` (verified 2026-11-28):

| Protect field | Message field | Meaning for the encoder |
|---|---|---|
| `bitrate` | `bitRateVbrMax` | VBR ceiling. **`null` when `autoBitrate` is on** (the camera chooses). |
| `fps` | `fps` (`null` = unchanged) | frame rate |
| `idrInterval` | `nMultiplier` | keyframe interval (High 5, Medium 2, Low 1; likely seconds) |
| `autoFps`, `autoBitrate` | same | camera may lower fps/bitrate itself |
| `minClientAdaptiveBitRate` | same | floor when a viewer's bandwidth is low |
| `minMotionAdaptiveBitRate` | same | floor when there is no motion (saves storage) |
| – | `isCbr false`, `dynamicFpsMode 2`, `type h264`, `enabled`, `videoMode default`, `hdrMode off`, `downScaleMode original` | encoder mode flags |
| – | `avSerializer {type extendedFlv, destinations [tcp://NVR:7550], parameters {streamName, withOpus}}` | **start pushing** this channel; `destinations: ["file:///dev/null"]` = stop |

Which channel is used when:
- **Recording:** High (`video1`) and Low (`video3`) are pushed all the time (continuous recording).
- **Live view:** opening it asks for Medium (`video2`); "Auto" quality picks a channel from the
  viewer's bandwidth and each channel's reported **bitrate**. That is why the reply must carry a
  real `bitRateVbrMax`/`fps` per channel (#33): with no bitrate, Auto chose wrongly on phones.
- Protect names High/Medium/Low **once, at adoption**, by width.

What the Bridge does today: reports the source's real sizes; fills bitrate/fps defaults
(4M / 2M / 300k by height) when the source doesn't say. With `onvif.applySettings` on, a changed
bitrate, fps or keyframe interval is applied to the camera's ONVIF encoder and the reply then
reports the camera's real bitrate/fps ([onvif-settings.md](onvif-settings.md)); without it the
stream is whatever the camera sends.

## 4. How to honour them (design)

One rule: **desired state from Protect → backends → reply with what was actually applied.**

1. **Desired state.** Keep the last value of every group per camera (already stored under
   `lastReceived.*`) and expose it in the camera page ("Protect asks for … / applied …").
2. **Backends, in order of preference** (cheapest first):
   - **Camera, natively (ONVIF).** Media2 `SetVideoEncoderConfiguration`: resolution, fps,
     bitrate, GOP (`nMultiplier × fps`), CBR/VBR, H.264/H.265 per profile. Imaging service:
     brightness, contrast, saturation, sharpness, WDR, IR cut mode (day/night/auto), focus.
     No CPU cost, best quality. The Bridge already has ONVIF encoder helpers
     (`/api/onvif/encoder/*`) and ONVIF PTZ.
   - **Normaliser (ffmpeg, GPU when present).** For what the camera can't do: a missing Medium
     or Low size, frame-rate caps, bitrate when the camera has a single fixed profile, keyframe
     interval, flip/mirror, digital zoom crop, OSD text, privacy masks. Transcoding costs CPU or
     GPU, so only channels that need it are transcoded (roadmap Phase 4).
   - **Frigate.** Motion zones/sensitivity, smart-detect object types/zones/sensitivity, audio
     event types, PTZ auto-tracking, camera name. The Bridge writes Frigate's config (it already
     owns `go2rtc.streams` there) and Frigate reloads.
   - **Bridge only.** LED, speaker, doorbell UI, weather, face DB, logging: store and echo.
3. **Truthful replies and features.** Reply with the applied values (e.g. if the camera caps fps
   at 15, reply 15). Only declare feature flags a backend can serve, so Protect hides controls we
   can't honour (e.g. no zoom slider for a fixed lens).
4. **Per-camera capability profile**, filled by the add-camera probe: what the camera can do via
   ONVIF (encoder ranges, imaging options, PTZ, audio), so each setting is routed to the right
   backend automatically.

## 5. Mapping Protect zones to Frigate

Protect zones are polygons in a 0-1000 coordinate space (`coord: [x1,y1,x2,y2,…]`). Frigate uses
pixel or relative coordinates on the detect stream: `x_frigate = x / 1000` (relative). Smart-detect
`sensitivity` (0-100) maps to the object's `min_score`/`threshold`. Exact curves to be tuned with Phase 2.

**Motion sensitivity is turned around on the wire:** `zones.N.level` = 100 - the sensitivity set in
Protect, in `ChangeSmartMotionSettings` and in `ChangeAnalyticsSettings` (seen in live zone probes of two
test cameras). The Bridge takes the
most sensitive zone (the lowest `level`) and writes Frigate's `motion.threshold` = 50 - 0.4 x
sensitivity (a lower threshold is more sensitive): sensitivity 30 / 50 / 75 -> 38 / 30 / 20.
`contour_area` is not written.

**Motion methods and the two motion messages** (Protect 7.3.74):

| The camera declares in its feature `motionDetect` | Protect then sends | Its switch is on when |
|---|---|---|
| `stable` | `ChangeAnalyticsSettings` | motion is on **and** the stable method is chosen (`sendEvents`) |
| `enhanced` | `ChangeSmartMotionSettings` | motion is on **and** the enhanced method is chosen (`enable`) |

`motionDetect` is a list with `stable` and/or `enhanced`; a camera that leaves it out counts as
`["stable"]`. So for a camera that declares both, one switch is off while motion is on. A stored message
of a method the camera no longer declares is stale.

The Bridge therefore looks only at the messages of the declared methods. Motion is on if one of them is
on, or if none of them has been stored yet. The sensitivity comes from the message that is on.

**Motion detection off** thus arrives as `enable: false` and/or `sendEvents: 0` (with `sendPulse: 0`) in
every declared method's message (live probes of `recordingSettings.enableMotionDetection` on two test
cameras show one message each). The Bridge then sends no motion
start, and stops a running motion event at the next config sync (a few seconds). Frigate's own motion
detection stays on, because its object detection builds on it.

## 6. Next steps (proposed)

1. **Settings probe (tooling).** A script that, for each writable field of Protect's
   camera object, changes it on a test camera, captures what arrives (live, or after a reconnect),
   and restores it. Output: a generated version of the tables above with every field's message name,
   value format and timing. Test cameras only; values restored after each step.
2. **Live-change question.** Owner, in the Protect app, changes the bitrate of a real camera; we
   read Protect's `cameras.log` (read-only) to see whether it pushes `ChangeVideoSettings` live or
   reconnects the camera. If Protect pushes live to real cameras, find what makes it skip test
   cameras (feature flags, firmware build, reply format).
3. **Video first:** apply `bitRateVbrMax`, `fps`, `nMultiplier` per channel via ONVIF on Driveway
   (Tapo), reply with the applied values, verify in Protect (channel bitrate, Auto quality).
4. **Image:** ONVIF Imaging for brightness/contrast/IR on Driveway.
5. **Frigate (Phase 2):** zones, object types, audio types from sections 2 and 5, together with
   the event translator.
