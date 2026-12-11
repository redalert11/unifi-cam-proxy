# Roadmap: UniFi Bridge

**Goal:** plug in any camera and have UniFi Protect treat it as a first-class UniFi camera, with
the AI features older cameras never had, supplied by Frigate. Everything runs from **one container
with a web GUI** that adds, configures, starts and stops cameras.

Status as of 2026-11-29. Protect version under test: 7.3.74. Test cameras: Test Camera (test
pattern) and Driveway (a real Tapo C210), both served by the one Bridge container.

---

## 1. Target architecture

```
 any camera ─► go2rtc (Frigate's) ─┬─► Frigate (GPU / iGPU / Coral) ── websocket ─────┐
 RTSP / ONVIF / Tapo / old cams    │                                                  ▼
                                   └─► Bridge ───────────────────────────────────► UniFi Protect
                                        • GUI: add / configure / start / stop        live view, recording,
                                        • N virtual UniFi cameras on ONE IP       PTZ, smart detections,
                                        • stream normaliser (Protect stream profile) audio, talk-back
                                        • event translator (Frigate → Protect)
                    one container image: FROM ghcr.io/blakeblackshear/frigate:<version>
```

### Decisions

| Decision | Choice | Why |
|---|---|---|
| Packaging | **One image built on Frigate's image**; the Bridge runs as an extra s6 service | Frigate already ships go2rtc, ffmpeg with hardware acceleration, detector runtimes and an init system. Adding the Bridge to Frigate is far smaller than adding Frigate to the Bridge. |
| Where Frigate runs | **Bundled by default, but configurable:** `frigate.url` can point at an existing external Frigate | Single install now; no rework if someone already runs Frigate. |
| Stream hub | **One go2rtc** (Frigate's): cameras connect once; Frigate, Bridge and normaliser all read from it | Fewer camera sessions. Some cameras (e.g. Tapo) allow only a few. |
| Cameras per container | **Many, on ONE IP** (owner decision 2026-11-28). One adoption slot (discovery 10001 + HTTPS 443) for one not-yet-adopted camera at a time; adopted cameras run their controller connection and video only | Protect identifies cameras by Camera-Mac and adoption token, not by IP (the original proxy already ran several cameras per IP). Verified: three test cameras connected from one IP. No NET_ADMIN. |
| Detection | **Frigate**, not our own models. First hardware: the **Intel iGPU** (OpenVINO), YOLOv9-s 320 when its model file is provided, else Frigate's bundled SSDLite (#53, #64) | Don't reinvent object, audio, face or plate detection. GPU, iGPU or Coral is Frigate's job. diy-port tried its own detector and ended up porting Frigate's motion gate, crops, score gating and tracker. |
| Frigate events | **Frigate's websocket**, no MQTT broker (#55) | It carries the same topics as MQTT (objects, motion, audio): one program less. |
| Configuration (owner decision 2026-11-28) | **Protect is the only place you configure anything.** The Bridge writes Frigate's config from Protect's settings; nobody opens Frigate. | Zones, masks, object and audio types, sensitivity and recording come from Protect. The detector hardware/model, which Protect has no setting for, is a one-time setting (the model file). Frigate's own recording stays off: Protect records. |
| Camera path (owner decision 2026-11-28) | **The Bridge fakes a UniFi camera.** Don't adopt the camera in Protect as a third-party ONVIF camera with an AI Port (diy-port). | Protect 7.3.74 has no talk-back for third-party cameras (no back-channel code; it only reads RTSP audio), and it drops audio detections for cameras paired to an AI Port. The Tapo C210's ONVIF has microphone audio but no audio output; its speaker works through go2rtc's `tapo://` source. |
| One entry per camera (owner, 2026-11-29) | A camera is in Protect **once, through the Bridge**. The owner removed the direct (third-party) Tapo C210 from Protect. | The Tapo has few stream sessions; a second consumer made it drop streams. |
| Core and modules (owner decision 2026-12-08) | **The camera is the core; doorbell and sensors are optional modules** in the same container, each with its own switch, off by default | The camera stays simple and safe. The doorbell needs the camera's own connection anyway, and it is one thing to deploy. `docs/modules.md`. |
| Sensors | **ESPHome** devices, read by the Bridge over ESPHome's native API (no MQTT, no Home Assistant). First path into Protect: **Alarm Manager webhooks** (#76). | Protect reaches sensors only through a bridge device (BLE `devices.bridge` or `loraBridge`); emulating one needs captures and a test console (`docs/sensors-feasibility.md`). Webhooks work today but fire alarms, not sensor devices. |
| Hardware variants | Follow Frigate's images: `stable` (CPU / Coral / OpenVINO iGPU), `-tensorrt` (NVIDIA), `-rocm` (AMD) | CI rebuilds our image for each Frigate release we pin. |
| Licence | **AGPL-3.0-or-later** (#69, #70). The upstream MIT notice is kept in `LICENSES/`; Frigate (MIT) and other components are listed in `CREDITS.md`. | Share code both ways with other AGPL projects such as diy-port. |

---

## 2. Where we are

Against Protect 7.3.74 with Test Camera (test pattern) and Driveway (Tapo C210). **Verified** = seen working in
the real Protect; **implemented** = built and tested offline, not yet checked live.

| Area | State | PRs |
|---|---|---|
| Adoption, settings, feature flags, firmware "up to date" | verified | #5–#15 |
| Video to Protect (7550 extended FLV, clock sync); recording of cameras with real audio | verified (block order fixed 2026-11-29) | #12, #62 |
| Live view on every device, re-open, two devices at once, phone "Auto" quality | verified | #23, #26, #30–#33 |
| Audio: real source audio as AAC + Opus; silent Opus when the source has none | verified | #26, #28, #63 |
| PTZ via ONVIF (Center/arrows, presets, Home) | verified (continuous move not yet exercised by the UI) | #29 |
| One container, many cameras on one IP; start/stop each; stop really stops | verified | #35, #37–#40, #59 |
| Simulated events: motion, smart detections, audio detections, day/night | verified (manual, Simulation panel) | #6–#19 |
| **Frigate person detections → Protect** (YOLOv9-s on the iGPU, thumbnails) | verified 2026-11-28 on Driveway | #53, #55, #56, #58, #64 |
| **Frigate audio detections → Protect** (speech → `alrmSpeak`) | verified 2026-11-29 on Driveway | #65–#68 |
| Frigate vehicle/animal, zones, privacy masks, motion sensitivity, motion events | implemented | #55 |
| **Talk-back** (Protect talk button → camera speaker via go2rtc) | implemented; go2rtc path verified with a test tone, press-to-talk from Protect not yet tested | #61, #73 |
| Onboarding wizard (discovery, ONVIF probe, streams, model, Frigate) | implemented; one-click adoption not built | #75 |
| Health tab (Protect, streams, recording, Frigate per camera) | implemented | #71 |
| ESPHome devices in the Bridge (Sensors tab) | implemented; tested against a virtual ESPHome device | #72 |
| ESPHome → Protect Alarm Manager webhooks | implemented; live test with Protect pending | #76 |
| BLE Bridge adoption (to show real sensors) | research only | #54, #74 |

Topic docs: [`frigate.md`](frigate.md), [`talkback.md`](talkback.md),
[`protect-alarm-webhooks.md`](protect-alarm-webhooks.md), [`sensors-feasibility.md`](sensors-feasibility.md),
[`simulation.md`](simulation.md), [`ptz.md`](ptz.md), [`compatibility.md`](compatibility.md).

**Lessons that become rules for every camera** (enforced in code; the reasons are in each PR):
- 1 s keyframes are preferred, and `onMpma` + `onClockSync` go right before every keyframe.
- On port 7550 each 16-byte block goes right **after** the tag it describes (#62). The other order breaks recording as soon as a camera has real AAC audio.
- High/Medium/Low have distinct sizes, and every channel reports bitrate/fps (`bitRateVbrMax`, `fps`, …). Protect's "Auto" quality needs them.
- An Opus track must always be present, even when it's silent.
- When Protect sends `ChangeVideoSettings` for a channel, reconnect that channel. Never restart channels Protect didn't name.
- Protect names High/Medium/Low **once, at adoption**, by sorting widths. Adopt with distinct sizes.
- Answer Protect's handshake at once; never wait for streams (Protect gives `paramAgreement` 5 s) (#59).
- Every connection's readers and encoders end with the connection (#59, #63).
- go2rtc readers ask for `?video`, `?audio` or `?video&audio`, never the full offer: it includes a two-way-audio camera's talk-back track, which stalls ffmpeg (#56, #61). Only talk-back opens that track.
- A smart-detect event must end: an object that stops moving ends the Protect event (#58).
- Camera changes go to Frigate live; only global changes (detector, model) restart Frigate, and that restarts the whole container (#56).

---

## 3. Phases

Each phase ends with something usable and is verified against the real Protect, the way the test cameras are today.

### Phase 1: One container, many cameras — **done**
- **Base image:** `FROM frigate`, with the Bridge as an s6 service, and the Bridge's go2rtc management pointed at Frigate's go2rtc.
- **One IP:** all cameras share the container's IP; one adoption slot (discovery + 443) at a time; adopted cameras are connection-only.
- **Camera manager:** each camera is an independent runtime (discovery, adoption API, websocket, uploads, forwarders), started and stopped individually.
- **GUI:** camera list with status (Protect connection, viewers, bitrate, errors); add / edit / start / stop / remove.
- **Status:** cut over 2026-11-28 (#37–#40): Test Camera and Driveway run from one container on one IP. Stop closes the
  Protect connection (#35) and now also every reader and encoder of the camera (#59, #63). The Health tab (#71)
  shows per camera whether Protect, the streams, recording and Frigate are healthy.

### Phase 2: Frigate bridge (the "upgrade") — **done for objects and audio; partly for zones**
- **Event wiring:** the Bridge reads Frigate's websocket (objects, motion, audio). No MQTT broker.
- **Translation** onto the event code that already works with Protect:

  | Frigate | Protect | State |
  |---|---|---|
  | object `new` / `update` / `end` + box | `EventSmartDetect` enter / moving / leave (coords 0–1000, tracker IDs, zones) | verified (person) |
  | motion on/off | `EventSmartMotion` start / stop | implemented |
  | audio events (speech, bark, glass, alarms) | `EventSmartAudio` | verified (speech) |
  | snapshot / crop | smart-detect zone and full-view uploads | verified (centre crops); around the object box from the best-moment frame: implemented |

- **Frigate config from Protect:** the Bridge writes it through Frigate's config API; nobody edits YAML or opens Frigate.

  | Set in Protect | Written to Frigate | State |
  |---|---|---|
  | camera added / adopted | camera with go2rtc streams (High records, Medium detects at 5 fps) | verified |
  | smart detections on/off, object types | `objects.track` | verified (person); vehicle, animal implemented |
  | smart-detect zones (object types, sensitivity) | zones `z<id>` with object lists; score thresholds per label | implemented |
  | motion sensitivity | `motion.threshold` | implemented |
  | motion zones | motion mask (frame minus the zones) | open |
  | privacy masks | motion and object masks | implemented |
  | exclude zones | object masks | open |
  | lines, loiter zones | lines: nothing (the Bridge detects crossings from Frigate's tracks); loiter zones: zones `l<id>_<s>` with `loitering_time`; Protect line / loiter events | implemented, live check pending |
  | audio detection types | Frigate audio labels; cameras with a mic declare the 9 types | verified (speech) |
  | mic volume (Protect has no audio sensitivity) | audio `min_volume`: 100 → 25 | implemented |
  | recording | nothing: Protect records | — |

  Formats are confirmed by a live zone probe (Protect 0..1000 `coord` → Frigate 0..1).
- **Done when:** a person walking past an old IP camera shows in Protect as a person detection with a thumbnail,
  using a Coral or iGPU. **Met 2026-11-28** (Driveway, iGPU). How it works: [`frigate.md`](frigate.md).
- **Left:** motion zones as masks, exclude zones, PTZ auto-tracking, Protect name → Frigate
  name, packages (needs a Frigate+ model). Crops around the object box: implemented 2026-11-29, live check pending.

### Phase 3: Onboarding wizard — **partly done**
- **Discovery:** ONVIF WS-Discovery plus manual RTSP; credentials; probe (profiles, PTZ, zoom, audio in/out, imaging, events).
- **Emulated model** chosen from the camera's abilities, plus Frigate. AI-series models unlock Protect's AI features.
- **Auto-fill:** streams (High/Medium/Low) and the normaliser plan.
- **One-click adopt** through Protect's API, as used for Driveway. Keep the initial Home position for PTZ cameras.
- **Done when:** a new camera goes from discovery to adopted in Protect without touching a file.
- **Status (#75):** the GUI's "Add camera" wizard (`Web/onboarding.py`, `Web/onboarding_api.py`) does
  discovery (WS-Discovery from the container, marking cameras the Bridge already uses), a read-only ONVIF probe
  (device info, profiles with size/codec/fps/bitrate/keyframe, PTZ node and position, imaging, microphone, audio
  output, event topics) or ffprobe of hand-typed RTSP URLs, and the plan: High/Medium/Low by size (JPEG profiles
  skipped; go2rtc streams that already read the camera are reused, so no extra camera session), a missing Low made
  by re-encoding the smallest stream (go2rtc `exec:ffmpeg`, 1 s keyframes), G4 PTZ when ONVIF PTZ answers else G4
  Dome, the ONVIF PTZ backend, Frigate on, and an optional `tapo://` source for Tapo cameras (carries the speaker).
  It writes the streams and the settings file and starts the camera in the adoption slot; the user clicks Adopt in
  Protect. Not done: one-click adopt (the Bridge has no Protect credentials yet), keeping the PTZ Home position,
  the normaliser beyond the missing Low. Checked live read-only (discovery and probe of the Tapo) and in a sandbox;
  not yet used to add a camera to the live Protect.

### Phase 4: Normaliser and pass-through — **talk-back and ONVIF image/stream settings implemented; the rest open**
- **Normaliser:** re-encode only what doesn't fit Protect's stream profile (long keyframe interval, missing Low/Medium sizes, B-frames, odd audio). Hardware encode via VAAPI/QSV (iGPU) or NVENC (NVIDIA). So far only the wizard's missing-Low stream exists.
- **Imaging and stream settings:** Protect brightness / contrast / saturation / sharpness / IR mode / WDR and per-channel bitrate / fps / keyframe interval → ONVIF Imaging and Media encoders, in the background, changed values only, per-camera switch `onvif.applySettings` (default off). Implemented; live test on Driveway's Tapo C210 pending (it takes the four image sliders and the bitrate; no IR cut or WDR over ONVIF, fps and GOP fixed). [`onvif-settings.md`](onvif-settings.md).
- **Channel ranges in Protect:** each channel's real frame-rate list and bitrate range go to Protect in the `ChangeVideoSettings` reply (the only place Protect 7.3.74 takes them from): from the camera's ONVIF encoder options, with fields the camera ignores or rejects learned per camera and reported as fixed; without ONVIF settings the measured stream as fixed values. PTZ defaults camera-neutral (port 80, path and profile discovered). Implemented and unit-tested; live test pending. [`onvif-settings.md`](onvif-settings.md#ranges-reported-to-protect).
- **Talk-back (#73):** Protect sends the talker's audio to the camera over UDP (AAC 22050 Hz, `serverudp`, or RTP/Opus); the Bridge listens on one port per camera (7004, 7005, …), declares `speaker` when the source has a talk-back track, and plays the audio through go2rtc's "stream to camera". For the Tapo C210 that is go2rtc's `tapo://` source (PCMA/8000 send track; its ONVIF has no audio output). The go2rtc path is verified with a test tone (the owner heard it); press-to-talk from Protect is waiting for the owner's test. ONVIF back-channel only for cameras that support it (Profile T). Details: [`talkback.md`](talkback.md).
- **PTZ:** optical zoom, patrols, `EventMotorState` (Protect's auto-return to Home), and the `ptz1` socket (removes the 5 s `enable-control` timeout). Not started.
- **Camera's own events:** forwarded as a fallback or complement to Frigate. Not started.

### Phase 5: Moonshots
- **"SD card" emulation:** Frigate recordings exposed as camera-local storage, so Protect can backfill gaps when the NVR was offline.
- **Doorbell emulation:** now the `doorbell` module (`docs/modules.md`).
- **Compatibility tracker:** each new Protect version is run against the test cameras and the protocol checks (captures, `docs/compatibility.md`) before it reaches real cameras (see section 3a).
- **Distribution:** Docker image per hardware variant, templates for common NAS systems, a Home Assistant add-on.

### Next: core and modules (agreed 2026-12-08)
1. Fix the map: tag each mapping row as core, doorbell or sensors, correct the outdated rows, score each part.
2. Module switches; ESPHome and the alarm triggers move behind `sensors`.
3. Ring test on a test camera: **passed 2026-12-09**, Protect 7.3.74 takes the ring (`docs/modules.md`). The button source is undecided and comes later.
4. Prove the built core features live: zones, privacy masks, loitering, motion, sound alarms. Stream settings need a real camera that obeys them (owner's go).
5. Settings Protect offers but the camera never applies: make each one work, or stop offering it.
6. Sensors: check the number and event triggers live. Real Protect sensors stay parked.
7. Choose from the core features that are possible but not built (PTZ patrol, auto-tracking and others).
8. A settings page per camera in the Bridge's web page (owner, 2026-12-09), live for each camera:
   - every setting Protect has for the camera, with Protect's value, read-only: what Protect sets can't be overridden
     in the Bridge;
   - a switch per setting: on, the Bridge offers it to Protect and acts on it; off, Protect hides it (or, where it
     can't hide it, the Bridge ignores it). Settings the camera can't do have the switch off and locked, with the reason;
   - what really happens: done on the camera, done by the Bridge, Protect's own, saved only, hidden, or can't here;
   - applying changes reconnects the camera to Protect; a change that writes to a real camera says so first.
   After steps 4-7, so the page shows their final state.

### Sensors (ESPHome, alongside the phases)
- **Feasibility (#54):** real Protect sensors need an emulated BLE Bridge V2 with the sensor behind it (path A,
  large); Alarm Manager webhooks are the quick path (path C). [`sensors-feasibility.md`](sensors-feasibility.md).
- **ESPHome in the Bridge (#72):** the Bridge reads ESPHome devices over the native API and shows them in the
  Sensors tab with the Protect sensor field each entity would map to. Tested against a virtual ESPHome device.
- **Alarm Manager webhooks (#76):** an ESPHome change (door, motion, leak, button, a temperature threshold, …)
  calls a Protect alarm's webhook; Protect's alarm then notifies, records, sounds sirens. These are alarms, not
  sensor devices. Implemented; the live test needs the owner's integration API key and an alarm in Protect.
  [`protect-alarm-webhooks.md`](protect-alarm-webhooks.md).
- **BLE Bridge adoption (#74, research M1):** discovery and the `ucp4` adoption handshake are understood and
  checked offline. Next steps need a capture from a real UP-Sense and bridge, and a test console.

---

## 3a. Verification (runs alongside every phase)

Each new Protect release is compared and probed on test cameras before it reaches real cameras (the Phase 5
compatibility tracker, brought forward). The results that matter are in the topic docs and
[`compatibility/`](compatibility/). Rules learned 2026-11-28: test cameras only; stop at the first refusal
(403) and on a message flood; restore every change and check side effects; no Bridge deploys while a probe runs.
Not part of CI (needs a live Protect).

---

## 4. Risks

| Risk | Mitigation |
|---|---|
| A Protect update changes the protocol | Compare and probe per release (section 3a), test cameras as canaries, protocol notes per version (`docs/`) |
| Re-encoding cost | Normalise only what fails the stream profile; hardware encoders |
| Image size and Frigate release cadence | Pin a Frigate version; CI rebuilds and runs the test suite per release |
| Camera session limits (e.g. Tapo) | One go2rtc hub; every consumer reads from it; readers never open the talk-back track; one Protect entry per camera |
| A Frigate restart restarts the whole container (all cameras reconnect) | Camera changes go live through Frigate's config API; only detector/model changes restart. Still one extra restart per deploy (open) |
| Alarm webhooks and one-click adoption need Protect credentials in the Bridge | Webhook key stored write-only (mode 600, never returned or logged); one-click adoption not built until the owner decides |

## 5. Open questions and open items

**Owner tests**
- Talk-back: press the talk button for Driveway in Protect and listen at the Tapo (#73).
- Alarm webhooks: create an integration API key and an Alarm Manager alarm with a webhook trigger, then fire it from the Sensors tab (#76, `docs/protect-alarm-webhooks.md`).

**Known issues (follow-ups)**
- One extra container restart per deploy: fixed 2026-11-29, waiting for the next deploy to confirm. The cause was
  not Frigate's model choice but `PYTHONUNBUFFERED=1` in the image, which made Frigate's nginx start fail once
  (`docs/frigate.md`, "Restarts after a deploy").
- A burst of Opus packets at stream start: fixed 2026-11-29 (the stream timeline starts at the first frame, not at
  the codec headers), waiting for a live check.

**Not started**
- Real sensor emulation (BLE Bridge, path A): needs a capture from a real UP-Sense and bridge, and a test console the owner doesn't have yet.

**Questions**
- How many cameras should one container handle? It sizes the normaliser and detector budget. (Hardware: the Intel iGPU came first.)
- Should emulated models default to AI-series when Frigate is enabled, to unlock LPR and face? The wizard offers them but defaults to G4 Dome / G4 PTZ.
- Should the Bridge hold Protect credentials (one-click adoption, keeping the PTZ Home position)?
