# Frigate detection (Phase 2)

The Bridge runs Frigate inside its own container and writes Frigate's config from what Protect sent
each camera (`Unifi/frigate_config.py`, applied by `Web/frigate_bridge.py`). Nobody edits Frigate's
config by hand: Protect is the only place to configure.

Test footage: an emulated camera with the video player on (`docs/simulation.md`, "Video player")
feeds Frigate an uploaded clip, so detections can be tried without a real camera.

Camera sections (inputs, objects, zones, motion, ...) are applied live through Frigate's config API.
Global sections (detector, model, ffmpeg, ...) need a Frigate restart, which restarts the whole
container (Docker brings it back).

## Hardware

The owner chooses what Frigate's detection and video decoding run on; **Automatic** is the default
(`Unifi/hardware.py`, `Web/hardware_api.py`).

| Choice | Detection | Decoding (`ffmpeg.hwaccel_args`) | Available when |
|---|---|---|---|
| Intel iGPU | OpenVINO `GPU` | `preset-vaapi` | a `/dev/dri/renderD*` node in the container, and OpenVINO lists `GPU` (decoding: the node) |
| Intel NPU | OpenVINO `NPU` | not possible | a `/dev/accel/accel*` node, and OpenVINO lists `NPU` |
| NVIDIA GPU | Frigate's ONNX detector, `device: CUDA`, YOLOv9 model | `preset-nvidia` | a `/dev/nvidia*` node, a CUDA or TensorRT provider in ONNX Runtime, and the YOLOv9 file (decoding: the node) |
| CPU | OpenVINO `CPU` | none | always |

Automatic picks, in order: iGPU, NPU, NVIDIA, CPU (decoding: iGPU, NVIDIA, CPU). A chosen device that
is gone at the next config sync (a container started without it) falls back to Automatic and the Bridge
logs it. The runtimes are asked in Frigate's own Python (`python3`, or `FRIGATE_PYTHON`), because the
Bridge's venv has neither OpenVINO nor a GPU build of ONNX Runtime; when they cannot be asked, the device
nodes alone decide.

The choice is stored in `Web/data/hardware.json` (`/data/web/hardware.json` in Docker), mode 600:
`{"detection": "auto", "decoding": "auto"}`. No file means Automatic for both.

API: `GET /api/hardware` (devices with `available` and `missing`, the choice and what is in use),
`POST /api/hardware` (`{"detection": ..., "decoding": ...}`, either key; saves, rewrites Frigate's config
and restarts Frigate; 409 when a choice is not available, with what is missing), `POST /api/hardware/test`
(times the model on each available device; the result shows as `detectMs`). `GET /api/frigate/status` has
`hardware` with the devices the last config used.

## Flip and mirror

With flip or mirror on in Protect, Protect sends the zones turned (flip: y as 1000 - y, mirror: x as
1000 - x). Nothing turns the picture, so the Bridge turns the smart-detect zones back before they go to
Frigate and the package check, using the stored `ChangeIspSettings` `flip` / `mirror`. Crossing lines,
loiter zones and privacy masks are used as they arrive: whether Protect turns them is not known
(`docs/settings-honesty.md`, Q5).

## Detector model

The detector is OpenVINO on the Intel iGPU (`device: GPU`). The model is chosen by one file:

| `/config/model_cache/yolov9-s-320.onnx` | Model Frigate runs |
|---|---|
| present (over 1 MB, last modified at least 30 s ago) | YOLOv9-s 320x320 (`model_type: yolo-generic`, `nchw`, `float`, labelmap `/labelmap/coco-80.txt`) |
| missing | Frigate's bundled SSDLite MobileNet v2 (`/openvino-model/ssdlite_mobilenet_v2.xml`) |

`/config` is Frigate's config volume (`unifi-cam-proxy-bridge-frigate`). The 30 s are judged from the
file's modification time, not watched, and a model Frigate already runs (`model.path` in
`/config/config.yml`) is kept without waiting: after a deploy the first sync writes YOLOv9 directly and
nothing restarts.

**Restarts after a deploy:** the extra restart seen after each deploy (2026-11-29) was not the model.
The image set `PYTHONUNBUFFERED=1` for every s6 service; Frigate's nginx start pipes
`get_nginx_settings.py` into `tempio`, which exits after reading the JSON, so the separately written
newline hit a closed pipe, nginx's start failed ("Service NGINX exited with code 1") and its finish
script stopped the container. The variable is now set for the Bridge process only
(`docker/bridge/run-bridge.sh`).

**Why the model isn't in this repo:** it's a 28 MB generated binary (YOLOv9 by WongKinYiu/yolov9,
GPL-3.0, which AGPL-3.0 code may use). The owner exports it once with Frigate's documented recipe (YOLOv9-s, 320x320, ONNX, COCO 80 classes,
output `[1, 84, 2100]`) and keeps it outside git (`*.onnx` is in `.gitignore`).

**Providing it:** copy under a temporary name, then rename, so the Bridge never sees half a file:

```
docker cp yolov9-s-320.onnx unifi-cam-proxy:/config/model_cache/yolov9-s-320.onnx.tmp
docker exec unifi-cam-proxy mv /config/model_cache/yolov9-s-320.onnx.tmp /config/model_cache/yolov9-s-320.onnx
```

Within a few seconds the Bridge writes the YOLOv9 `model` section and restarts Frigate once (the
container restarts). After the restart the config already matches, so nothing restarts again. Deleting
the file switches back to SSDLite the same way (one restart). `GET /api/frigate/status` (`model`:
`yolov9` or `ssdlite`) says which model the Bridge wrote.

**Labels:** Frigate's `coco-80.txt` folds `bus` and `truck` into `car`. The Bridge overrides those two
entries (`model.labelmap: {5: bus, 7: truck}`) so every label it tracks exists (person, car, truck,
bus, motorcycle, bicycle, dog, cat, bird, horse); Protect gets `vehicle` for all of car, truck and bus.
With SSDLite, `truck` is folded into `car` (Frigate logs that it drops `truck` from the track list).

## Parked vehicles

An object Frigate marks `stationary` ends its Protect event and stays quiet under its Frigate id until
`position_changes` goes up. That is not enough for a parked car close to the camera: seen on 2026-12-09,
Frigate lost it after 1-6 s, before it counted as stationary (50 frames at 5 fps), and found it again at
the same place under a new id, so Protect got a new vehicle event about every 10 s (67 in under an hour).

So the Bridge also remembers the **place** of a still vehicle (`Unifi/frigate_events.py`). Vehicles
only: people and animals are reported as before.

| When | What happens |
|---|---|
| A vehicle is stationary, or ends with `position_changes` 0 (after a stationary spell: with no new one) | its box becomes a known place |
| A `new` vehicle id with `position_changes` 0 whose box is at a known place | the same parked vehicle: no Protect event |
| That id gets a position change, or its box leaves the place | reported at once; the place is forgotten. Also when only its `end` message shows it |
| A vehicle first seen elsewhere drives to a known place | reported as usual: only the `new` message is compared |
| A place is not sighted for 30 minutes | forgotten |

- **Same place:** the boxes' intersection over union is 0.8 or more. The boxes of the parked car above
  stayed over 0.9 from find to find; a second car parked behind it overlapped it by about 0.3. Two cars of one
  width reach 0.8 only when less than a ninth of that width apart.
- **30 minutes:** the finds above were seconds apart, but a lost car may only be found again when
  something moves near it. Forgetting after 30 minutes limits such a car to two events an hour. Longer
  would keep the places of cars that left unnoticed for longer.
- The place keeps the box it was first made with, so a slowly creeping car can't drag it along.
- An id Frigate itself marked stationary stays quiet until a position change, as before; a changed box
  alone doesn't end that (something passing in front can change it).
- At most 32 places per camera, in memory only: after a restart of the container (or a change of the
  detect size) a parked car gives one event again.
- **Limit:** a vehicle first detected only when it already stands at a known place, whose last occupant
  was not seen driving off, is taken for that occupant until it moves.
- Crossing lines and loiter zones don't use this.
- `GET /api/frigate/status`, per camera under `detection`: `parkedPlaces` (known now) and `parkedFinds`
  (new ids taken for a parked vehicle).

## Thumbnails

After an `EventSmartDetect` leave, Protect asks the camera for each object's
`smartDetectZoneSnapshot` (360x360) and the event's `smartDetectZoneSnapshotFullFoV` (640x360), by the
file names in the leave payload. For Frigate detections the Bridge answers with the object's best
moment (`Unifi/snapshot_crops.py`):

- When an object's best score goes up, the Bridge grabs Frigate's current detect frame
  (`GET /api/<camera>/latest.jpg`, a few ms, the frame the box belongs to) in a worker thread, at
  most twice a second per object, and keeps it with the box of that moment.
- At leave it files each object's frame under its `smartDetectSnapshot` name (cropped to the
  `framingRect` of that box: 2.15 x the box height, square in pixels on a 16:9 frame) and the first
  object's frame under the FullFoV name (whole frame). Files are kept 5 minutes.
- The camera's GetRequest handler looks the name up and cuts the thumbnail in a worker thread.
  Nothing filed (simulated events, a failed grab, a restart in between): centre crop of the live
  frame, as before.

The detect stream (e.g. `PTZ_sub`, 1280x720) is the source, not the High stream: go2rtc's
`frame.jpeg` waits for the next keyframe (1-2 s on the Tapo), so its frame no longer matches the box.
`GET /api/frigate/status` counts `thumbnails` (`grabbed`, `failed`, `filed`); the Bridge logs
`<camera>: N thumbnail(s) filed` at each leave and the camera log
`Snapshot smartDetectZoneSnapshot ...: crop around the object` for each answer.

## Audio detections

Protect tells each camera which audio types are on (`ChangeAudioEventsSettings`, `enableAlrm<Type>`).
For a Frigate-enabled camera whose source has audio, the Bridge adds Frigate audio detection:

- **Input:** a second ffmpeg input `rtsp://127.0.0.1:8554/<High stream>?audio`, role `audio`. The
  High stream is always read (Protect records it). `?audio` gives the camera's audio only; the
  unfiltered URL also carries the talk-back track, which stalls ffmpeg. "Has audio" comes from
  go2rtc's stream info (a `recvonly` audio media); no reader is opened to find out. Sources without
  audio (the test pattern) get no audio input and no `audio` section.
- **Labels:** `audio.listen` holds the Frigate labels of the enabled types, `audio.enabled` is false
  when none is enabled (the input stays, so a change in Protect only updates the `audio` section live).
  It is also false with the microphone off in Protect (`ChangeVideoSettings` `audio.volume` 0).
  The same volume is the gain on the sound Protect gets (`Unifi/drivers/source_audio.py`); Frigate
  listens to go2rtc directly, so its input is not attenuated.
  `max_not_heard` is 10 s (Frigate's default 30 s would keep each Protect event open 30 s after the sound).

  | Protect type | Frigate labels |
  |---|---|
  | alrmSmoke | smoke_detector, fire_alarm |
  | alrmBurglar | car_alarm, alarm |
  | alrmCmonx | alarm (no CO label; `alarm` goes to Burglar when both are on) |
  | alrmSiren | siren, civil_defense_siren |
  | alrmBabyCry | crying |
  | alrmSpeak | speech |
  | alrmBark | bark, dog |
  | alrmCarHorn | honk, air_horn |
  | alrmGlassBreak | glass, shatter, breaking |

- **Events:** Frigate's websocket sends `<camera>/audio/<label>` ON when a sound is first heard and OFF
  after `max_not_heard` seconds without it (or when audio detection is turned off). The Bridge sends
  `EventSmartAudio` in the simulator's format (`Unifi/sim/audio.py`): enter for a new type (other heard
  types moving), moving every 1 s, and leave for every type of the event when the last sound ends.
  `levels` is Frigate's score (from `audio_detections`). Simulated and real audio events share the
  camera's eventId counter and video stream clock. If Frigate's websocket drops, running events end.

Protect only records an audio event while the camera is recording (recording mode not "never").

## Crossing lines and loiter zones

Protect's crossing lines and loiter zones work on Frigate-enabled cameras (`Unifi/frigate_lines.py`).
Frigate detects the objects; the Bridge turns their tracks into Protect's line and loiter events.

### Protect's data model (7.3.74)

| What | Format |
|---|---|
| Line on the camera record | `smartDetectLines[]`: `id`, `name`, `color`, `points` `[[x, y], [x, y]]` (0..1), `direction` `AB` / `BA` / `both`, `objectTypes`, `sensitivity` 0..100, `isTargetCounting`, `plan` (count reset) |
| Line sent to the camera | `ChangeSmartDetectSettings.lines.N`: `coord [x1, y1, x2, y2, xa, ya]` (0..1000), `crosslineDirection` `A2B` / `B2A` / `none`, `objectTypes`, `sensitivity`, `triggerLight`. Seen live: `[200, 500, 800, 550, 550, -75]`, `A2B` |
| Side A | `(xa, ya)` is Protect's "point A": the line's midpoint + `(y2 - y1, -(x2 - x1))`. `AB` = from side A to side B; the 7.3.74 UI draws the A→B arrow towards the other side |
| Loiter zone on the camera record | `smartDetectLoiterZones[]`: `points`, `sensitivity`, `loiterTriggers [{objectType, loiterTriggerTime}]` (ms, 1..300000, default 5000), `mergeId` |
| Loiter zone sent to the camera | `ChangeSmartDetectSettings.loiterZones.N`: `coord`, `sensitivity`, `loiterTriggerTimeMaps {"0": {objectType, loiterTriggerTime}, ...}`, `objectTypes` (the trigger types). Without triggers: `{}` / `[]` |
| Where Protect offers them | Lines: zone type "Crossing line" when `featureFlags.hasLineCrossing`; direction and counters when also `hasLineCrossingCounting`. Both come from the camera's `features.smartDetect` (`lineCrossing`, `lineCrossingCounting`). Loitering: a "Loitering" switch in every smart-detect zone editor (person and vehicle, 10 s by default, 15 s .. 5 min); the UI saves it as a separate loiter zone with the same `mergeId` |
| Event type | Protect takes the type of an `EventSmartDetect` from the first status map it carries: `zonesStatus` → `smartDetectZone`, `linesStatus` → `smartDetectLine`, `loiterZonesStatus` → `smartDetectLoiterZone`; one enter / moving / leave sequence per camera and type |
| Line status | `linesStatus {"<line>": {person/vehicle/animal: {crosslineA2B, crosslineB2A, crosslineA2BAdd, crosslineB2AAdd}, level, status}}`. `crosslineA2B` / `B2A`: the event's crossings (Protect's statistics sum them per event); `*Add`: what Protect adds to its line counter. DS adds the `*Add` values of the `enter` and of the `leave`, not of `moving` (see "Protect's line counter" below) |
| Loiter status | `loiterZonesStatus {"<zone>": {level, status}}` (stored as event metadata `loiterStatus`) |
| Descriptors, tracker map | descriptors list ids in `lines` / `loiterZones` (real G4 payloads always carry both, empty); `trackerIDAttrMap` entries use `line` / `loiter` |
| Thumbnails | snapshot names start `smartdetectsnap_line_` / `smartdetectsnap_loiter_`; Protect asks for `smartDetectLineSnapshot(FullFoV)` / `smartDetectLoiterSnapshot(FullFoV)` |

No real camera with a line or loiter zone has sent Protect an event here, so the event messages are built
from what Protect accepts, not copied from a capture. Protect's line status also has an optional
`direction` field; the Bridge doesn't send it (DS accepts the message and Protect stores
`direction: null`). The counter does not use it, see "Direction" below.

### Protect's line counter (live test 2026-11-29, Protect 7.3.74)

Protect keeps a count per line, object type and direction (`AB` / `BA`), reset by the line's `plan`
(daily, weekly, monthly, none). The camera tells it what to add through the `*Add` values.

**What 6.1.65 did** (before the Device Server took this over): it kept one counter per camera, made from the
camera's `smartDetectLines`. On `enter` and `moving` it showed the stored count + the message's `*Add` live
without storing it; at the end of the event only the `leave`'s `*Add` values went into the count. The
direction came from the line settings, not from the message: `AB` added `crosslineA2BAdd` only, `BA`
`crosslineB2AAdd` only, anything else both. So the first Bridge version sent the event's cumulative counts
as `*Add` in every message.

**What 7.3.74's DS does** (DS log, live test of 2026-11-29 with Frigate crossings on a Bridge camera, one
crossing per event):

```
14:22:56.398Z LineCounter::add_line_crossing_event() ... line=1 type=person direction=AB A2B=0->1 (delta=1) B2A=0->0 (delta=0) total=1   <- Bridge enter
14:22:58.607Z LineCounter::add_line_crossing_event() ... line=1 type=person direction=AB A2B=1->2 (delta=1) B2A=0->0 (delta=0) total=2   <- Bridge leave
```

DS adds the `*Add` values of the `enter` **and** of the `leave`; the `moving` messages between them (also
`*Add` 1) left no `LineCounter` line. Every event did the same (14:23:25 / 14:23:27), so every crossing
was counted twice.

**What the Bridge sends now** (`_line_payload`): `crosslineA2B` / `B2A` stay the event's crossings so far;
`*Add` = the crossings not yet in a counted message:

| Message | `*Add` | Counted by DS |
|---|---|---|
| `enter` | the crossings so far (normally the one that started the event) | yes |
| `moving` | the crossings since the enter, for the live count (stored + `*Add`) | no |
| `moving` where a line first shows up (that line's status `enter`) | 0 for that line | not known |
| `leave` (hold time up, settings change, Frigate gone) | the crossings since the enter (normally 0) | yes |

A line that joins a running event sends 0 in that message because it isn't known whether DS treats a
line's status `enter` inside a `moving` like an enter: with 0 the leave counts its crossings either way.
Live check: cross line 1, then line 2 within 2 s, and look for a `LineCounter` line with `line=2 ...
(delta=0)` at that `moving` (DS logs a call even when the delta is 0).

### Direction: DS's counter keeps the direction it was made with (confirmed)

In the same test (2026-11-29, Protect 7.3.74) the line was changed from `AB` to `both` at about 14:25
(Protect then sends `crosslineDirection: none`), and the Bridge sent a B→A event (`crosslineB2A: 1,
crosslineB2AAdd: 1`). DS did not count it:

```
14:28:23.772Z LineCounter::add_line_crossing_event() ... line=1 type=person direction=AB A2B=8->8 (delta=0) B2A=0->0 (delta=1) total=8
```

The events' stored metadata (read-only `GET` of the camera's `smartDetectLine` events) shows that Protect
had the new setting at that time:

| Event start | `metadata.linesSettings[0]` |
|---|---|
| 14:22:54, 14:23:23 | `direction: "AB"`, the line's first points |
| 14:26:52, 14:28:18 | `direction: "both"`, new points `[[0.25, 0.25], [0.25, 1]]` |
| 14:28:21 (the B→A event above) | `direction: "both"`, `[[0.25, 0.25], [0.25, 1]]` |

So Protect stores the current line settings on each event, but DS's line counter kept the direction
(and the count: `A2B=8->8`, no reset) from when it was created at 14:22:56, while the line was still `AB`.
That matches 6.1.65's design, where the direction is a line setting held by the counter, not a message
field; 6.1.65 updated it on a camera save (which also reset the line's count), and 7.3.74's DS did not.
It is Protect behaviour, not a Bridge bug: the Bridge sends no `direction` (the optional field, stored as
`null`, plays no part).

Workaround (**untested**): delete the line and draw it again with the wanted direction, or restart
Protect, so DS makes a new counter from the current settings.

### Lines: the Bridge detects the crossing

Frigate 0.18 has no line crossing (no `lines` in its config; zones only report presence, with
`inertia`, `loitering_time` and per-label `objects` / `filters`). Options considered:

- **Two thin zones either side of the line**, direction from the order Frigate enters them: needs a
  zone pair per line in Frigate's config, misses fast objects that skip a thin zone between updates,
  and `inertia` (3 frames) delays or swallows the entry.
- **Track the object's point across the segment (chosen).** Frigate already sends each object's box in
  its `events` updates, at least every ~5 % of the frame the object's bottom centre moves (its
  `path_data` rule), plus on zone or state changes. The Bridge keeps, per object and line, the last point
  where the object was clearly on one side; when the next point is clearly on the other side and the
  step between them cuts the drawn segment, that is a crossing, A→B or B→A by the side it left.
  Nothing is added to Frigate's config, any angle works, and lines change live.

Details (`Unifi/frigate_lines.py`):

- **Point:** the bottom centre of the box, the point Frigate tests zones with. A line closer to the
  frame's edge than half an object's width (or right on the bottom row) can't be crossed sideways (down).
- **Geometry in detect pixels:** Protect's 0..1000 coordinates times the camera's detect width / height
  (16:9, 4:3 or any other size). Side tests survive the per-axis scaling, and distances (the dead band)
  are real pixels.
- **Debounce:** a dead band either side of the line, 5 % of the box height (2 px .. 1 % of the shorter
  frame side): inside it the side isn't decided, so a box jittering on the line counts nothing. At most one
  crossing per object and line in 1.5 s, so wobbling back and forth over it counts once.
- **Filters:** Protect's direction (`A2B`, `B2A`, both), the line's object types, and its sensitivity
  (the object's top score must reach the zone curve: 0 → 0.85, 50 → 0.70, 100 → 0.55). Only Frigate's
  true positives count.
- **Event:** the first crossing sends a line `enter`; more crossings while it runs send `moving` (a line
  crossed for the first time in the event has status `enter`); `moving` every 0.4 s; `leave` 2 s after the
  last crossing, with each object's frame at its crossing as the thumbnail. `crosslineA2B` / `B2A` are the
  event's counts; `*Add` carries each crossing once into Protect's counter (enter and leave, see above).

### Loiter zones: Frigate's `loitering_time`

Each loiter zone with triggers becomes a Frigate zone `l<id>_<seconds>` per distinct trigger time, with
`loitering_time` (Protect's ms rounded to whole seconds, at least 1) and `objects` = the labels of the
trigger types (only tracked labels: Frigate refuses others). Frigate puts that zone in an object's
`current_zones` only after it has spent that long in it (counted in detect frames, not reset when it steps
out). The Bridge sends a loiter `enter` when the first object loiters (status per Protect zone id),
`moving` every 0.4 s, and `leave` when no object loiters any more: it left the zone, its track ended, or
one episode reached 5 minutes (the object must leave the zone before it can loiter there again, so a parked
car doesn't hold an event open). The thumbnail is the frame when loitering started. A loiter zone
without triggers does nothing (Protect's UI only makes loiter zones with triggers). Smart-detect zone
events keep using only the `z<id>` zones.

### What changes in Protect and Frigate

- Frigate-enabled cameras declare `lineCrossing` and `lineCrossingCounting`, so Protect shows the
  "Crossing line" zone type with direction and counters (after the camera reconnects). Loitering was
  already offered in smart-detect zones.
- Lines change nothing in Frigate: the Bridge reads them at its next 5 s sync and ends a running line
  event when they change. Loiter zones are Frigate zones, updated live (`zones` topic), no restart.
- `GET /api/frigate/status` shows `linesLoiter` per camera (`lines`, `loiterZones`, running events,
  `crossings`, `sent`). The Bridge logs each message, e.g.
  `ucp_<mac>: EventSmartDetect enter (line 1 person A2B=1 B2A=0 add=1/0) eventId=...` (`add` = the
  `*Add` values) and
  `... enter (loiter zone 2) ...`.
- Line and loiter events take their eventIds from the camera's counter like zone events, and their
  tracker IDs from one counter per camera shared with zone events, so no two events reuse one.
