# Settings that don't reach the camera

Protect offers settings for a Bridge camera that the Bridge only stores and confirms. Each one must either work or no
longer be offered. This page has a recommendation for all 19 of them. The names in the first column (`bridge.zones`,
`onvif.osd`, ...) are labels for this page.

Protect 7.3.74, 2026-12-09. Based on this repo only: nothing was tested live for this page.

**How to read it**

- **[repo]**: a probe, a doc or the code in this repo shows it. **[inferred]**: my conclusion, not shown anywhere.
- **Qn**: an open question, listed [at the end](#open-questions).
- Size: small = one function and its tests; medium = a new operation or a second component; large = a new video path.

| Recommendation | Rows |
|---|---|
| Make it work | 7: `bridge.zones`, `bridge.audio.volume`, `bridge.isp`, `onvif.image.rotate`, `onvif.image.denoise`, `bridge.osd`, `onvif.osd` |
| Stop offering it | 8: `bridge.featureflags`, `onvif.privacy`, `bridge.video.mode`, `onvif.video.codec`, `onvif.image.focus`, `onvif.image.exposure`, `bridge.detect.settings`, `bridge.video.channels` |
| Leave it | 4: `onvif.video.resolution`, `onvif.video.ratecontrol`, `onvif.speaker.volume`, `bridge.ptz.ackonly` |

## The five that help most

What was found on 2026-12-09, and what has been done since.

### 1. Motion sensitivity

Protect's sensitivity worked backwards, and "off" didn't stop motion events. The wire value is turned around:
`zones.N.level` = 100 - Protect's sensitivity, in both `ChangeSmartMotionSettings` (50 -> 50, 30 -> 70, 70 -> 30)
and `ChangeAnalyticsSettings` (75 -> 25, 30 -> 70, 70 -> 30). Motion detection off arrives as
`ChangeSmartMotionSettings.enable: false`, or as `ChangeAnalyticsSettings.sendEvents: 0` and `sendPulse: 0`.
**Done:** the Bridge converts the level, takes the most sensitive zone and sends no motion events while motion
detection is off.

### 2. Microphone

Microphone off didn't mute. Both settings arrive live as one field, `ChangeVideoSettings` `audio.volume`, 0..100;
microphone off is volume 0. **Done:** the volume is applied to the sound Protect gets, and 0 also switches off
Frigate's audio detection (`Unifi/drivers/source_audio.py`).

### 3. Stop offering what can't work

Protect showed controls the Bridge couldn't honour, privacy masks first: a mask only became a Frigate motion and
object mask, so the picture was not masked in live view or recordings. **Done:** the camera's features say "no" to
these controls (`Unifi/feature_limits.py`).

### 4. Image settings

Brightness, contrast, saturation, sharpness, IR mode and WDR reach an ONVIF camera
([onvif-settings.md](onvif-settings.md)), but only with `onvif.applySettings: true` in the camera's settings file,
so it is off for every camera added with the wizard. **Open:**

- the wizard should store an `onvif` block for cameras with an Imaging service, and the GUI should have a switch;
- the first image and stream messages should only be a starting point, so that they don't overwrite the camera's
  own picture settings;
- `ResetIspSettings` and `ResetToDefaults` store the defaults but send nothing to the camera.

### 5. Flip and mirror

`ChangeIspSettings` `flip` (vertical) and `mirror` (horizontal) are sent live, and Protect then sends the zones
again with turned coordinates (flip makes y into 1000 - y, mirror makes x into 1000 - x), while the picture is not
turned. **Done:** the Bridge turns the zones back before they go to Frigate. **Open:** turning the picture over
ONVIF (`VideoSourceConfiguration` `Rotate`, set with `SetVideoSourceConfiguration`; flip + mirror = 180 degrees,
mirror = `@Mirror`, flip alone = 180 degrees + `@Mirror`). Not known for crossing lines, loiter zones and privacy
masks (Q5).

## All 19 settings

A flag that Protect needs before it sends a **message** (a "gate") doesn't show which **controls** the Protect app
hides. So where the third column names a flag without a proof, the link between the flag and the control is not known
(see the answers below).

"ffmpeg on the picture" always has the same cost: the Bridge copies the video today, so any change to the picture means
decoding and encoding each channel that needs it. High and Low run all day for the recording, and Frigate reads Medium
(or High). How much load that is on the owner's machine is not measured.

| Row | 1. What the owner sees | 2. Message and fields | 3. What makes Protect offer it | 4. What could apply it | 5. Recommendation |
|---|---|---|---|---|---|
| `bridge.zones` | Zones for motion, with a sensitivity, and clarity zones (areas that get more detail). Smart-detect zones, lines and loitering already work through Frigate | `ChangeSmartMotionSettings` or `ChangeAnalyticsSettings`: `zones.N.coord`, `zones.N.level`, `enable` / `sendEvents`. `ChangeClarityZones`: `zones.N.coord`, `.quality` [repo] | Motion: gate `motionAlgorithms` [repo]. Clarity: not known (Q1), flag `clarityZones`. Exclude zones: Protect refused them on both test cameras (400) [repo] | Sensitivity: Frigate, at no cost, but it is [was turned around](#1-motion-sensitivity) [repo]. Zone shapes: Frigate motion masks, which can also cost object detections outside the zones [inferred]. Clarity: nothing today | **Make it work.** Sensitivity and the off switch: small, section 1. Zone shapes: medium, later, and test the effect on object detection first. Clarity zones: stop offering, section 3 |
| `bridge.audio.volume` | Microphone on/off and microphone volume | `ChangeVideoSettings`: `audio.volume` 0..100; off = 0 [repo] | `hasMic`; its gate covers audio messages [repo]. That it shows these two controls is [inferred] | ffmpeg on the sound, at almost no cost: the sound is already re-encoded [repo] | **Make it work.** Small to medium, section 2 |
| `bridge.isp` | The image page: brightness, contrast, saturation, sharpness, IR, WDR, hue, digital zoom, lens correction and more, and "reset" | `ChangeIspSettings`, about 35 fields ([protect-settings.md](protect-settings.md)); `ResetIspSettings`, `ResetToDefaults` [repo] | Not known (Q4). The only gate on the message is `mountPositions` [repo]. Flags by name: `canAdjustIspSettings`, `hasWdr`, `hasLdc`, `canMagicZoom`, `hasInfrared`, `hasIcrSensitivity` | ONVIF Imaging for the first six, built but off by default [repo]. Hue, digital zoom, lens correction: ffmpeg on the picture. Spotlight, smoke cover, external IR: nothing | **Make it work** for the six that exist: medium, section 4. Stop offering the rest once Q4 is answered: small |
| `onvif.image.rotate` | Flip, mirror and auto-rotate, for a camera that hangs upside down | `ChangeIspSettings`: `flip`, `mirror`, `autoFlipMirror`; the zones are sent again, turned [repo] | Not known (Q1). Flags `hasVerticalFlip`, `hasHorizontalFlip`; no feature key known | ONVIF `SetVideoSourceConfiguration` `Rotate`, if the camera has it. ffmpeg on the picture, on every channel | **Make it work.** Zones: small. Picture over ONVIF: medium. Section 5 |
| `onvif.image.denoise` | Noise reduction | `ChangeIspSettings`: `denoise` 0..100, `enable3dnr` 0/1 [repo] | Not known (Q4) | ONVIF Imaging `NoiseReduction`, optional. ffmpeg on the picture | **Make it work** over ONVIF for `denoise`, where the camera lists it. Small: same path as sharpness. After section 4 |
| `bridge.osd` | Text on the picture: camera name, date and time, logo, debug information, and the corner | `ChangeOsdSettings`: for each of `_1`..`_4` `tag` (the name, empty = off), `enableDate`, `enableLogo`, `enableStreamerStatsLevel`; `overlayLocation` [repo]. Newer form: `ChangeOverlaySettings` | Basic form: no gate found, not known (Q6). Newer form: `featureFlags.overlay`, whose description says the overlay API is available when it has placeholders [repo] | See `onvif.osd` | **Make it work** together with `onvif.osd`. Don't declare the newer form: nothing would draw it |
| `onvif.osd` | The same setting: name, date and corner | Same as above | Same as above | ONVIF `CreateOSD` / `SetOSD` (Media and Media2) for name and date, if the camera has it. ffmpeg on the picture for the rest. Logo and debug text: not worth that cost | **Make it work** over ONVIF for name, date and corner. Medium: three new operations, and the camera's own text must not be lost. Next after the five |
| `onvif.privacy` | Privacy masks: black areas over, say, a neighbour's window | `ChangeIspSettings`: `masks.N.coord` (0..1000), `masks.N.update`, `masks.color` [repo] | Not known (Q1). Flags `hasPrivacyMask`, `privacyMaskCapability` | ONVIF `CreateMask`: Media2 only, and neither ONVIF camera described in [onvif-settings.md](onvif-settings.md) has Media2 [repo]. ffmpeg on the picture, on every channel, snapshots too. Today: Frigate ignores the area, the recording shows it [repo] | **Stop offering it.** Small (section 3). Real masks through ffmpeg: large, only if the owner wants them and accepts the load |
| `bridge.featureflags` | Nothing itself. It decides which controls appear | `ubnt_avclient_hello` `features`, `EventFeatureFlagsUpdated` [repo] | This is the switch. Known links: [below](#which-feature-turns-on-which-flag) | The Bridge, at no cost | **Stop offering** what no backend serves. Small (section 3). The row says the flags are copied from the emulated model; the code sends what the settings file holds, and the wizard writes five keys [repo] |
| `bridge.video.mode` | Video mode (normal, high frame rate, sport, slow shutter) and HDR | `ChangeVideoSettings`: `video.videoMode` (text), `video.hdrMode` (0/1) [repo] | Not known (Q1). Flags `videoModes`, `videoModeMaxFps`, `hasHdr` | Modes: nothing. HDR: perhaps ONVIF WDR, which Protect's WDR slider already drives | **Stop offering it.** Small (section 3). Refusing in the reply doesn't work: Protect sends the mode again until the reply agrees [repo] |
| `onvif.video.codec` | Choice between H.264 and H.265 | `POST /api/cameras/:id/videoCodec`, topic `cameras.switchCodec`. Then probably `video.videoN.type` [inferred] | Gate `videoCodecs` on `cameras.switchCodec` [repo]. The feature key is Q1 | ONVIF `Encoding`, but the Bridge's 7550 writer only knows H.264 headers [repo] | **Stop offering it:** declare H.264 only. Small (section 3). H.265 support: large |
| `onvif.image.focus` | Focus: automatic, manual with a slider, or tap on the picture | `ChangeIspSettings`: `focusMode`, `focusPosition`, `touchFocusX`, `touchFocusY` [repo] | Tap: `canTouchFocus` = the feature `touchFocus` [repo]. Slider: not known (Q4). PTZ cameras declare a dummy `focus` range 0..100 [repo] | ONVIF Imaging `Focus` and `Move`, only for cameras with a motor lens | **Stop offering it.** Small, section 3 for the tap; the slider needs Q4. Making it work: medium, when the owner has such a camera |
| `onvif.image.exposure` | Exposure: automatic, manual, shutter, or against 50 / 60 Hz flicker | `ChangeIspSettings`: `aeMode` (`auto`, `manual`, `shutter`, `flick50`, `flick60`) [repo] | Not known (Q4) | ONVIF Imaging `Exposure` has only automatic and manual. Flicker: no ONVIF field. ffmpeg can't | **Stop offering it,** if Q4 finds a flag. Small. Without a flag: leave it, because nothing can apply most of its choices |
| `bridge.detect.settings` | Which objects and sounds to detect, tamper detection, PTZ auto-tracking. Objects and sounds already work through Frigate | `ChangeSmartDetectSettings`: `enableSmartDetect`, `enableTamperDetection`. `ChangeAudioEventsSettings`: `enableAlrm*`. `ChangePTZAutoTrackSettings`: `trackTimeoutSec`, `backToPresetPosition` [repo] | Objects, sounds: `smartDetectTypes`, `smartDetectAudioTypes` [repo]. Tracking time: `smartDetect` contains `PTZTrackingTimeout`, which the Bridge's own code never adds [repo]. Tamper (`hasTamperDetection`) and tracking itself: not known (Q1) | Tamper: nothing in Frigate [repo]. Tracking: Frigate `onvif.autotracking`, not built | **Stop offering** tamper and auto-tracking. Small, add to section 3 when Q1 has the keys. Auto-tracking for real: large |
| `bridge.video.channels` | Quality for each stream: bitrate, frame rate, keyframe interval, two "auto" switches, lowest bitrate | `ChangeVideoSettings` `video.videoN`: `bitRateVbrMax`, `fps`, `nMultiplier`, `autoFps`, `autoBitrate`, `minMotionAdaptiveBitRate`; sent at the next connect. Protect never sends the bitrate of Medium and Low [repo] | No flag. The ranges come from the Bridge's reply: `validFpsValues`, `validBitrateRangeMin/Max` [repo] | ONVIF encoder, built, behind the switch of section 4. Without it: frame rate shown as one fixed value; bitrate fixed only if it was measured, else 32 kbit/s to 16 Mbit/s [repo] | **Stop offering** a bitrate nobody can set: measure the running stream and report it as fixed. Small. First check that Protect's page accepts a slider with one value (open in [onvif-settings.md](onvif-settings.md)). Keyframe interval and the "auto" switches can't be hidden this way |
| `onvif.video.resolution` | The size of each stream, and possibly a lower resolution to choose | Sizes: only in the Bridge's reply. Lower resolution: `ChangeVideoSettings` `downScaleMode` [repo] | Sizes: always. Lower resolution: gates `maxScaleDownLevel`, `downScaleLevels` [repo] | ONVIF `Resolution`, never changed on purpose: Protect names High/Medium/Low by width, once, at adoption [repo] | **Leave it:** the sizes shown are the real ones. The lower resolution goes away with section 3 |
| `onvif.video.ratecontrol` | Nothing found: Protect has no setting for constant bitrate | `ChangeVideoSettings` `video.videoN`: `isCbr` (always seen as false), `type` [repo] | Nothing to offer | ONVIF `ConstantBitRate` (Media2) | **Leave it:** there is no control to be honest about. The codec half is `onvif.video.codec` |
| `onvif.speaker.volume` | Speaker volume | `ChangeSoundLedSettings`: `speakerVolume` on both test cameras; the older `volume` field changed nothing [repo] | Probably `canAdjustSpeakerVolume` from the feature `adjustableSpeakerVolume` (Q1). The wizard sends `false` [repo] | ffmpeg on the talk-back sound, at almost no cost: it is already re-encoded. Or ONVIF `OutputLevel` | **Leave it:** the wizard already says "no". If the owner wants it: small, a gain in `Unifi/drivers/talkback.py`, and then declare it |
| `bridge.ptz.ackonly` | Zoom and patrols on a PTZ camera. Enable / disable control is not a setting | `Zoom` `{action, position, speed}`, `Patrol` `{action, ...}`, `EnablePtzControl`, `DisablePtzControl` [repo] | Zoom: `canOpticalZoom` = `opticalZoom`. Patrols: `presetTour`; without it Protect refuses them. The Bridge sends `false` for both [repo] | ONVIF PTZ zoom. Patrols: ONVIF preset tours, or a loop over presets in the Bridge | **Leave it:** already declared as "no". Check once that no zoom slider shows, because a dummy range `zoom.steps.max` 100 is sent (Q4). Real zoom or patrols: medium each |

### Which feature turns on which flag

| Camera feature | Protect flag | Source |
|---|---|---|
| `speaker` | `hasSpeaker` | proven: [talkback.md](talkback.md) |
| `ptz`, `opticalZoom`, `touchFocus`, `presetTour`, `pan`, `tilt`, `zoom`, `focus` | `isPtz`, `canOpticalZoom`, `canTouchFocus`, `presetTour`, and the ranges | proven: [ptz.md](ptz.md) |
| entries in `smartDetect` | object and audio types, `hasLineCrossing`, package support, `supportPtzTrackingTimeout` | proven: [frigate.md](frigate.md), [package.md](package.md), [ptz.md](ptz.md) |
| `doorbell` | `isDoorbell` | proven: [modules.md](modules.md) |
| `privacyMask`, `privacyMasks`, `hdr`, `videoMode`, `videoModeMaxFps`, `videoCodecs`, `clarityZones`, `excludeZone`, `maxScaleDownLevel`, `ldc`, `magicZoom`, `adjustableSpeakerVolume`, `mic`, `motionDetect` | the flag with the similar name | **inferred from the names.** The keys are from an old G4 Dome feature list that the Bridge used to send |
| not known | `hasVerticalFlip`, `hasHorizontalFlip`, `hasTamperDetection`, `canAdjustIspSettings`, `hasWdr` | – |

The probes changed these settings through Protect's API, not in the app. That a setting was accepted there doesn't show
that the app offers it.

## Found on the way

- **Rows that are better than their status.** Parts of `bridge.zones` and `bridge.detect.settings` work through Frigate
  (rows `frigate.zones.*`, `frigate.objects.*`, `frigate.audio.*`).
- **A row that is worse than its status.** `frigate.motion.sensitivity` is `implemented`, but works backwards (section 1).
- **Left out by the area filter.** `bridge.extras` is in the doorbell area, but it also holds the status light, which
  isn't a doorbell setting: `ledSettings.isEnabled`, sent as `ChangeSoundLedSettings.ledFaceEnabled`. It is stored only.
  Likely flag: `hasLedStatus`, old feature key `ledStatus` (Q1). It would fit in section 3.

## Answers from Protect 7.3.74 (2026-12-09)

From Protect's server and web app. Where this differs from the text above, this counts.

**Q1: camera feature -> flag.** "Missing" = what Protect assumes when the camera leaves the key out.

| Feature key | Flag | Missing | Send for "no" |
|---|---|---|---|
| `privacyMask` (boolean) | `hasPrivacyMask` | no | `false` |
| `privacyMasks` (`{maxZones, rectangleOnly}`) | `privacyMaskCapability` | no limit known | leave out |
| `hdr` (boolean) | `hasHdr` | no | `false` |
| `videoMode` (list) | `videoModes` | undefined | `["default"]` |
| `videoCodecs` (list) | `videoCodecs` | undefined | `["h264"]` |
| `clarityZones` (object with `maxZones`) | `clarityZones` | no | `null` |
| `excludeZone` (object with `maxZones`) | `excludeZones` | no | `null` |
| `maxScaleDownLevel` | `maxScaleDownLevel` | no | `null` |
| `downScaleLevels` (list) | `downScaleLevels` | no | `[]` |
| `adjustableSpeakerVolume` (boolean) | `canAdjustSpeakerVolume` | no | `false` |
| `verticalFlip`, `horizontalFlip` (boolean) | `hasVerticalFlip`, `hasHorizontalFlip` | **yes** | `false` |
| `"tamper"` in `smartDetect` | `hasTamperDetection` | no | not in the list |
| `ledStatus` (boolean) | `hasLedStatus` | no | `false` |
| `ldc`, `magicZoom` (boolean) | `hasLdc`, `canMagicZoom` | no | `false` |
| none | `canAdjustIspSettings`, `hasWdr`, `hasIcrSensitivity` | **always yes** | can't be switched off |

**Q2: the web app goes by the flags,** not by the model: the privacy zone type needs `hasPrivacyMask`, clarity zones need
`clarityZones.maxZones`, HDR needs `hasHdr`, the video mode list needs entries in `videoModes`. The phone apps were not read.

**Q4:** exposure and the advanced image page only ask for `canAdjustIspSettings`, which is always on. So exposure can't be
hidden: leave it. The same goes for WDR.

**Q7:** Protect stores the microphone and motion switches and sends them to the camera. Dropping sound or events in Protect
itself was not found.

**The turned sensitivity is confirmed:** Protect sends `level` = 100 - sensitivity for every motion zone.

**State of the test cameras, 2026-12-09:** no privacy mask is drawn on any Bridge camera and every microphone is on. Cameras
added with the wizard already say "no" to privacy masks; only a settings file with a full model feature list says "yes".

Q3, Q5 and Q6 stay open and are part of the live checks.

## Open questions

As asked before the answers above; Q3, Q5 and Q6 are still open.

| # | Question | Needed for |
|---|---|---|
| Q1 | When Protect turns the camera's `features` into `featureFlags`: which key and which "no" value belong to `hasPrivacyMask`, `hasHdr`, `videoModes`, `videoCodecs`, `clarityZones`, `maxScaleDownLevel` / `downScaleLevels`, `canAdjustSpeakerVolume`, `hasVerticalFlip`, `hasHorizontalFlip`, `hasTamperDetection`, `hasLedStatus`? And what does a missing key give? (8 flags stayed on without any readable key: which?) | section 3 |
| Q2 | Does the app hide the control when the flag is off, for privacy masks, HDR, video mode, codec and clarity zones? Or does it go by the camera model? | section 3 |
| Q3 | What happens to privacy masks that are already drawn when `hasPrivacyMask` goes off: kept, deleted, still sent? | section 3, live check |
| Q4 | What shows or hides single controls on the image page: exposure, noise reduction, focus slider, hue, digital zoom, WDR, and the zoom slider of a PTZ camera? Is `canAdjustIspSettings` one switch for the whole page? | `bridge.isp`, `onvif.image.*`, `bridge.ptz.ackonly` |
| Q5 | With flip or mirror on, does Protect also turn crossing lines, loiter zones and privacy masks? And does it expect the boxes in `EventSmartDetect` turned or not? | section 5 |
| Q6 | Does any flag hide the basic overlay settings (name, date, logo)? | `bridge.osd` |
| Q7 | Does Protect itself drop the sound when the microphone is off, or motion events when motion detection is off? Sections 1 and 2 are right either way; this only tells how bad it is today | sections 1 and 2 |
