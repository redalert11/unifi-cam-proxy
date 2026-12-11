# Protect 7.4.114: what changes for the Bridge

Checked 2026-12-09, before the console was updated. The base is Protect 7.3.74 (the version the Bridge was tested
with at the time). Both versions were taken from Ubiquiti's public download server (`fw-update.ui.com`), the
Debian 13 package the console runs. 7.4.114 is on the `release` channel (stable). Ubiquiti's files are not in
this repo.

**Short answer:** safe to update for the Bridge. Nothing found that should stop cameras connecting or the alarm
webhook. Every point marked *live check* should be checked once after the update.

| | Risk | What changes |
|---|---|---|
| Bridge cameras (video, events, settings) | low | Message names unchanged; Protect checks a few values more strictly |
| Pan and tilt | none | Unchanged |
| Detecting flag that sticks | better | Protect now clears it after 10 min when an end never arrives |
| Adding a new Bridge camera | medium | Adoption was reworked (credentials handed over at adoption) |
| Sensors module: alarm webhook | low | Same route; alarms move to Global Automations |

## Bridge

- **Camera messages.** All 40 messages the Bridge handles keep their names. Protect now checks some values before
  using them: `mountPosition` must be `ceiling`, `wall` or `desk`, enclosure state must be a boolean, a hub MAC
  must be a string. The Bridge sends none of these.
- **New message, not for us.** `GetCurrentNaclKeyPair` is only sent to door-access devices that report
  `supportNaclKeyManagedByProtect`. The Bridge doesn't, so Protect never asks.
- **`ChangeSmartMotionSettings`** no longer waits for a reply. The Bridge's reply is simply ignored.
- **Video mode.** When a camera is on "default", Protect now picks the preferred default from the camera's
  `videoModes`. The Bridge reports only `["default"]`, so nothing changes. A new mode `antiFlicker` exists.
- **Talk-back.** Protect now takes a lock per camera, so two people can't talk at once on cameras that share a
  talk-back port. *Live check:* talk-back on a Bridge camera still works.
- **Detecting flag.** In 7.3.74 the stale-event clean-up dropped a lost event but never lowered the detection
  count, so "detecting" (the moving border, and recording in Detections mode) could stay on until Protect restarted.
  7.4.114 waits 10 minutes, then lowers the count too. It doesn't cover the case seen on 2026-12-09, where the end
  arrived for an event Protect had already dropped from its list ("not found, skipping removal").
- **Adoption of a new camera.** The adoption request was reworked: Protect can now hand over device credentials
  during adoption and pin the device's TLS certificate afterwards. Cameras already adopted are not adopted again by
  the update. *Live check:* only when the next camera is added.
- **Ring.** The ring is still handled the same way. The doorbell fix in the notes is for consoles without storage.
- **Not covered:** the Device Server (`ds`), which turns the cameras' event messages into Protect events, is not in
  this package. It ships with UniFi OS. Alarm Security needs UniFi OS 6.1, so if the console also updates UniFi OS,
  the ring, detection and disconnect behaviour should be checked live again.

## Sensors module (ESPHome alarm rules)

- The route the Bridge calls, `POST /v1/alarm-manager/webhook/{id}` on the integration API, is unchanged.
- The notes say every alarm moves to Global Automations, with no way back. The console's log already shows alarms
  running through the external (global) alarm manager (ring test, 2026-12-09), so a console like that should see no
  change. *Live check:* fire the ESPHome rule once and see the alarm run.
- New: arm profiles in the integration API (`/v1/external/arm-profiles`, arm and disarm). Not used by the Bridge.

## What was checked

1. Both packages were downloaded; the 7.3.74 one matches what the console runs.
2. The messages, fields and API routes of the two versions were compared, with particular attention to everything
   the Bridge uses.
3. Every finding above was confirmed in Protect itself, not only in the comparison. In particular, pan and tilt
   first looked removed and are in fact unchanged.
4. Talk-back, live on 2026-12-11: Protect's talk button plays on the camera's speaker.
5. The Alarm Manager webhook from an ESPHome alarm rule, live on 2026-12-11: the rule's call started the alarm
   (HTTP 204, notification received).
