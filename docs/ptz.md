# UniFi Protect 7.3.74: PTZ camera protocol spec (for unifi-cam-proxy)

From Protect 7.3.74's behaviour and its public integration API. What the web UI calls or shows could not be
checked, so anything about it is INFERRED.

Function names:
- Motor: `Pan`, `PanTiltReset`, `Preset`, `Patrol`, `Cruise`, `Home`, `ContinuousMove`, `Center`, `RelativePosition`, `Zoom`.
- Query and control: `GetCurrentPosition`, `EventPtzControlWindow`, `EnablePtzControl`, `DisablePtzControl`.

**`Home`, `Pan` and `Cruise` are never sent.** Home is preset slot -1 (see 5).

---

## 1. How Protect decides a camera is PTZ, and which abilities it has

### 1.1 Feature flags from the camera's features object
Protect reads them from the features the camera reports at adoption and in `EventFeatureFlagsUpdated`.
Pan, tilt, zoom and focus are each `{steps, degrees}`, and each range is `{min, max, step}`. Zoom also has `ratio`.

| Camera feature key (sent by camera) | Type | Protect featureFlags field |
|---|---|---|
| `ptz` | bool | `isPtz` (the only PTZ gate; `camera.isPtz` is computed from `featureFlags.isPtz`) |
| `pan` | `{steps:{min,max,step}, degrees:{min,max,step}}` | `pan` |
| `tilt` | same | `tilt` |
| `zoom` | `{ratio, steps:{min,max,step}, degrees:{min,max,step}}` | `zoom` (ratio defaults to 1 if missing) |
| `focus` | `{steps:{...}, degrees:{...}}` | `focus` |
| `opticalZoom` | bool | `canOpticalZoom` |
| `presetTour` | bool | `presetTour` (required for any patrol API) |
| `presetMinDuration` | number | `presetMinDuration` |
| `smartDetect` contains `"PTZTrackingTimeout"` / `"PTZVehicleTracking"` | string[] | `supportPtzTrackingTimeout` / `supportPtzVehicleTracking` |

There is no explicit preset-count or pan/tilt-limit flag. Server-side limits are hard-coded (section 6).

Example features fragment for a G4 PTZ (values INFERRED; only the shape is known):
```json
{"ptz": true, "opticalZoom": true, "presetTour": true,
 "pan":  {"steps": {"min": 0, "max": 6400, "step": 1}, "degrees": {"min": 0, "max": 360, "step": 0.1}},
 "tilt": {"steps": {"min": 0, "max": 1600, "step": 1}, "degrees": {"min": -20, "max": 90, "step": 0.1}},
 "zoom": {"ratio": 22, "steps": {"min": 0, "max": 2400, "step": 1}, "degrees": {"min": 0, "max": 0, "step": 0}},
 "focus":{"steps": {"min": 0, "max": 3000, "step": 1}, "degrees": {"min": 0, "max": 0, "step": 0}}}
```

### 1.2 Where the flags are used on the server
- Every PTZ request is refused (400) for a camera without `isPtz`; patrol requests also need `presetTour`.
- `zoom.steps.max` turns zoom steps into the 0-100 slider value: `zoomPosition = round(position / max * 100)`.
- No server code reads the `pan`/`tilt` ranges. They are only stored and passed on (the UI may use them; INFERRED).

### 1.3 Model/sysid alone does NOT make a camera PTZ
Sysid `0xa564` is the type "UVC G4 PTZ", but the type alone enables nothing PTZ-related: the camera must report
`ptz:true`. Calibrate (`PanTiltReset`) and `EventPtzControlWindow` are for the G5 and G6 PTZ only and are rejected
for the G4 PTZ.

---

## 2. PTZ messages Protect sends to the camera

All go over the `ptz1` socket if one exists, else over avclient (section 3). The reply is the response envelope,
and Protect uses its `payload`. A non-zero `statusCode` in the reply rejects. Most failures are only logged.

Constants: home preset slot -1; relative coordinates -4095..4095; speed 0..1000; centre coordinates 0..1000;
continuous coordinates -1000..1000; zoom 0..11000. `scale` is `"deprecated"` or `"normalized"`. `action` is one of
`direct`, `set`, `config`, `go`, `calibrate`, `stop`.

Main trigger: `POST /api/cameras/:id/move` with body `{type, payload}`; `type` is center, relative, continuous,
zoom or preset. (openapi also lists `privacyZone`, which Protect rejects with 400.)

| # | functionName | Payload Protect sends | respExp | Reply used | Trigger |
|---|---|---|---|---|---|
| a | `ContinuousMove` | `{x?,y?,z?, notifyCommandStatus:{}, scale:"normalized"}`, each of x,y,z in -1000..1000 | no | – | `/move` type `continuous` (payload x,y,z) |
| a' | `ContinuousMove` (stop) | `{x:0,y:0,z:0,scale:"normalized"}` | no (but send errors are not silenced) | – | automatic 20 s after a continuous move, and when the ptz1 socket drops (then forced over avclient) |
| b | `RelativePosition` | `{panPos?,tiltPos?,panSpeed,tiltSpeed[,scale:"normalized"]}`, pos -4095..4095, speed 0..1000 | no | – | `/move` type `relative` |
| c | `Center` | `{x?,y?,z?}`, x,y 0..1000, z 0..11000 | no | – | `/move` type `center` (click to center; INFERRED) |
| d | `Zoom` | `{action:"direct", position, speed[, scale:"normalized"]}` | no | – | `/move` type `zoom` (zoomPos, zoomSpeed) |
| e | `GetCurrentPosition` | `{inDegree:true, inSteps:true}` | **yes** | `{steps:{pan,tilt,zoom,focus}, degree:{pan,tilt,zoom}}` | `GET /ptz/position`, preset create/update, home, auto-return-home check |
| f | `Preset` set (home) | `{action:"set", item:{name:"HomeView", index:-1, pan, tilt, zoom[, focus]}}` | **yes** | ignored (errors only logged) | `POST /ptz/home`, first connect with no home preset |
| g | `Preset` config | `{action:"config", items:[{index, name, pan, tilt, zoom[, focus]}...]}` | **yes** | whether `payload` is truthy | before every goto; patrol run |
| h | `Preset` go | `{action:"go", index, speed:1000, notifyCommandStatus:{}}` | no | – | `POST /ptz/goto/:slot`, `/ptz/goto?slot=`, `/move` type `preset`, auto return home, automations |
| i | `Patrol` set | `{action:"set", items:[{index:slot, points:{"0":{preset, moveSpeed, dwellTime},...}}]}` | yes | whether `payload` is truthy | `POST /ptz/patrol/start/:slot` |
| j | `Patrol` go | `{action:"go", index, autoResumeMs:10000, repeatCount, notifyCommandStatus:{}}` | yes | a reply must come, else 502 | same |
| k | `Patrol` stop | `{action:"stop"}` | yes | an empty (falsy) reply is an error | `POST /ptz/patrol/stop` |
| l | `PanTiltReset` | `{action:"calibrate"}` (avclient, 60 s timeout) | no | – | `POST /cameras/:id/calibrate` (G5/G6 only) |
| m | `EventPtzControlWindow` | `{type:"privacyZones", open:bool}`, auto-closes after 300 s | no | – | `POST /ptz/eventPtzControlWindow` (G5/G6 only) |
| n | `EnablePtzControl` | `{uri:"wss://<connectionHost>/camera/1.0/ws"}`, always avclient | no | – | `GET /api/cameras/:id/enable-control` |
| o | `DisablePtzControl` | none (no payload), always avclient | no | – | `GET /api/cameras/:id/disable-control`; for every PTZ camera on service shutdown |
| p | `ChangePTZAutoTrackSettings` | `{trackTimeoutSec, backToPresetPosition}`, or `{}` to read defaults | yes | `payload.payload.trackTimeoutSec` (sic) | smart-detect / auto-track settings (already handled in proxy) |

Notes:
- a: after 20 s Protect sends the stop itself. A stop that fails to send is retried up to 5 times, 2 s apart. No stop
  is sent while a patrol is active.
- b: both speeds are required, otherwise nothing is sent.
- c: coordinates out of range are rejected.
- d: Protect saves `ispSettings.zoomPosition = round(position/zoom.steps.max*100)` before sending, so `position` is in
  zoom **steps** unless scale is normalized (INFERRED).
- e: the reply must have `degree{pan,tilt,zoom}` and `steps{pan,tilt,zoom,focus}`, all required. An empty reply is a
  502 ("empty response").
- g, h: going to a preset sends the config and then the go; the config result is ignored.
- i, j: each patrol point is `{preset, moveSpeed, dwellTime}`. A patrol needs 2..64 presets and uses patrol slots 0..4.
- n: the URI is built from the connection host's IP only, so it has no port. The camera presumably adds 7442 (INFERRED).

---

## 3. The `ptz1` channel and the avclient fallback

**It is not a WebRTC/data channel to the camera.** It is a second WebSocket that **the camera opens to the NVR** on
the same path as the camera connection (`/camera/1.0/ws`), with subprotocol `ptz1`. No token or auth check was found
for it. It carries the same JSON envelope and ping/pong, and is identified by the `camera-mac` and `camera-model`
headers; the MAC must be that of a known camera.

Open sequence: a client calls `GET /api/cameras/:id/enable-control`. Protect sends `EnablePtzControl{uri}` over
avclient and waits up to 5 s for the camera to connect `ptz1`. If the camera does not, the REST call returns **500**.

Routing: a command goes over the `ptz1` socket when one is connected for the camera's MAC, else over avclient.
`PanTiltReset`, the forced ContinuousMove stop after a `ptz1` disconnect, and Enable/DisablePtzControl always go
over avclient.

**PTZ over avclient only is supported by design.** Every command works without the ptz1 socket. The only visible cost is that
`GET /enable-control` times out after 5 s and returns 500. Whether the UI blocks the arrows on that 500 cannot be checked
(INFERRED risk). Mitigation options: (a) answer EnablePtzControl by opening a `ptz1` WS to the given URI (port 7442,
headers `camera-mac`, `camera-model`, subprotocol `ptz1`) and keeping it idle while commands keep arriving on it, or
(b) accept the 500 if the UI ignores it. (a) is cheap and recommended.

Inbound events: on `ptz1` Protect reads `functionName`, `status`, `state` and `remainingTimeMS` **at the top level** of
the envelope, not under `payload`. Over avclient it reads them from `payload`. So send PTZ events over **avclient** with
the normal `payload`. If you do send them on ptz1, put the fields at the envelope top level (INFERRED firmware behaviour).

---

## 4. Camera to Protect PTZ events

Only processed for `isPtz` cameras. Invalid shapes are silently dropped.

**EventCommandStatus** payload (all required):
```json
{"status": {"command": "Preset", "status": "moving" | "completed", "position": {"zoom": 1234}}}
```
Protect only accepts the statuses `moving` and `completed`. What it does with the message:
- pushes the zoom slider to clients, and on `completed` persists `ispSettings.zoomPosition` (`round(zoom/zoom.steps.max*100)`);
- `command` `Preset`, `completed` after a goto: grabs a new snapshot for that preset;
- `command` `Patrol`, `completed`: ends the patrol alarm event.
Commands that request it carry `notifyCommandStatus:{}` (ContinuousMove, Preset go, Patrol go).

**EventMotorState** payload:
```json
{"state": {"activity": 0, "position": {"zoom": 1234}}}
```
`activity` 0 (idle; INFERRED meaning) updates the zoom slider. **Every** EventMotorState also arms auto-return-home: if
`camera.ptz.returnHomeAfterInactivityMs` is set (default 30000) and no patrol is active, Protect waits, calls
GetCurrentPosition, compares `steps.pan/tilt/zoom` with the HomeView preset, and if they differ, sends `Preset go
index -1` after the timeout. Without EventMotorState there is no auto-return home.

**AutoTrackRunningStatus** payload: `{"warningType":"controlTimeout","remainingTimeMS":5000}`. It sets
`camera.ptz.recentMoveAutoTrackResumeAtTs = now + remainingTimeMS` (UI countdown). Not needed.

Other PTZ-related events over avclient: `PtMotorFaultStatus {fault:int}` (bit2 means calibration, bit3 means stuck,
saved to `alarms.panTiltMotorFaults`), `NotifyTiltProtectLevel {level}`,
`NotifyTiltLimits {tiltLimitOnFoV, side:"top"|"bottom"}`. All optional.

**None of these events is needed for arrows, presets or Home to work.** Commands are fire-and-forget or request/response. Events only
add zoom-slider sync, preset thumbnails after a goto, patrol-end events and auto-return-home.

---

## 5. Presets and Home

**Stored on the Protect side**: each preset has a name, the position `{pan,tilt,zoom,focus}`, a slot and a snapshot,
one per camera and slot. Slot -1 is the home preset; the others are 0 and up, and a new preset gets the first free
slot in 0..254. The camera gets preset definitions pushed just in time. It never has to keep state, but must accept them.

- **Create** (`POST /api/cameras/:id/ptz/preset {name}`): Protect calls **GetCurrentPosition**, takes a normal snapshot
  and stores `steps.*` as the position. Nothing preset-specific is sent.
- **Update** (`PATCH /ptz/preset/:slot`): renames or reslots in Protect. With the "update position" flag it calls
  GetCurrentPosition again.
- **Delete** (`DELETE /ptz/preset/:slot`, `DELETE /ptz/preset?slot=` for mobile): Protect's own data only. **No camera message.**
- **Goto** (`POST /ptz/goto/:slot`): `Preset {action:"config", items:[{index:slot,name,pan,tilt,zoom[,focus]}]}` (response expected),
  then `Preset {action:"go", index:slot, speed:1000, notifyCommandStatus:{}}`. The camera must move to the **pan/tilt/zoom steps** it
  was just given for that index.
- **Set Home** (`POST /api/cameras/:id/ptz/home`): creates or updates slot -1 from GetCurrentPosition, then
  `Preset {action:"set", item:{name:"HomeView", index:-1, pan,tilt,zoom[,focus]}}` (response expected).
  `GET /ptz/home` returns the stored preset or 404.
- **Go Home**: goto slot -1, same config+go pair with `index:-1`. There is no `Home` message.
- **On every connect of a PTZ camera**: when no slot -1 exists, Protect creates it (GetCurrentPosition, then Preset set,
  name `HomeView`). It also restarts an active patrol.
- Preset snapshots: `GET /ptz/snapshot/:slot` serves the stored JPEG (taken at create time and after a completed Preset command).

---

## 6. Position units and ranges

- **Stored and preset positions are camera motor steps**: `ptz.pan/tilt/zoom/focus` come from `GetCurrentPosition.steps.*`, and the
  same numbers are sent back verbatim in `Preset config/set` items. Protect never converts them, so any self-consistent integer scale
  works. The camera's `pan/tilt/zoom.steps.{min,max}` should describe that scale. Only `zoom.steps.max` is used server-side.
- `GetCurrentPosition` must also return `degree.{pan,tilt,zoom}` (shown by `/ptz/position`. The UI use is INFERRED).
- ContinuousMove `x,y,z`: normalized velocity, -1000..1000, always `scale:"normalized"`. 0 means stop. Sign convention (x>0 right,
  y>0 up, z>0 tele) is INFERRED.
- RelativePosition `panPos/tiltPos`: -4095..4095. Speeds 0..1000. Without `scale` = "deprecated" scale (INFERRED: steps);
  with `scale:"normalized"` = normalized offset (INFERRED: FOV-relative).
- Center `x,y`: 0..1000 = point in the image (500,500 = centre; INFERRED). `z`: 0..11000.
- Zoom `position`: zoom steps (persisted as `position/zoom.steps.max*100` percent), or normalized when `scale:"normalized"`. `speed` 0..1000.
- Preset go `speed`: always 1000 (max). Patrol `moveSpeed` 0..1000, `dwellTime` seconds, `autoResumeMs` 10000.
- Server-side limits: preset slots -1..254, patrol slots 0..4, 2..64 presets per patrol, patrol name 1..32 chars.
- Feature-flag ranges (`pan/tilt/zoom/focus .steps/.degrees {min,max,step}`, `zoom.ratio`) are reported by the camera and stored
  as-is. Protect does not clamp commands to them.

---

## Minimum to get arrows, Home and presets working in live view

Features (EventFeatureFlagsUpdated payload):
1. `ptz: true` (required; sysid 0xa564 alone is not enough).
2. `pan`, `tilt`, `zoom` (with `ratio`), `focus` capability objects with `steps` and `degrees` `{min,max,step}`. `zoom.steps.max` must be
   > 0 for the zoom slider. `opticalZoom: true` if zoom is offered. (Need for pan/tilt ranges in the UI is INFERRED; send them.)
3. Optional: `presetTour: true` only if patrols are implemented (otherwise patrol APIs return 400, which is harmless).

Messages, all over avclient (any `responseExpected` request must get a response envelope with `inResponseTo` and a truthy `payload`, e.g. `{}`):
1. `ContinuousMove` (arrows; INFERRED that the UI uses `/move` type continuous): move at `x,y,z`/1000 velocity, stop on `0,0,0`.
   Also stop on your own after about 20 s as a safety, matching Protect.
2. `GetCurrentPosition` reply `{"steps":{"pan","tilt","zoom","focus"},"degree":{"pan","tilt","zoom"}}` (numbers). Required for create
   preset, set home, the home init on every connect, and the return-home check.
3. `Preset` with `action:"config"` (store `items[]` by `index`, reply `{}`), `action:"set"` (store `item`, `index:-1` = home, reply `{}`),
   `action:"go"` (move to the stored steps for `index`; no reply needed).
4. `EnablePtzControl` / `DisablePtzControl`: accept silently. Recommended: on Enable, open the `ptz1` WS to `uri` (port 7442 INFERRED) so
   `/enable-control` does not 500 after 5 s. Then also accept commands on that socket with the same envelope.
5. Recommended, not required: `Zoom {action:"direct",position}`, `RelativePosition`, `Center`.
6. Optional events: `EventCommandStatus {status:{command,status:"moving"|"completed",position:{zoom}}}` after Preset go (gives preset
   thumbnail refresh and zoom sync). `EventMotorState` only if you want Protect's auto-return-home after 30 s inactivity. Note that
   sending it turns that behaviour on with the default `returnHomeAfterInactivityMs=30000`.

---

## 7. What unifi-cam-proxy implements (verified 2026-11-27, Driveway = Tapo C210 over ONVIF)

Code: `Unifi/drivers/ptz_controller.py` (mapping), `Unifi/drivers/onvif_ptz.py` (ONVIF client),
`PtzHandlers` in `Unifi/wss_manager.py`. Enabled per camera by a `ptz` block in the camera settings:

```json
"ptz": {"backend": "onvif", "host": "192.0.2.50", "port": 2020, "path": "/onvif/service", "profile": "profile_1",
        "username": "<ONVIF camera account>", "password": "<...>",
        "contPanSign": 1, "contTiltSign": -1, "relPanSign": -1, "relTiltSign": 1,
        "fovH": 90, "fovV": 52, "panDegrees": 360, "tiltDegrees": 114}
```

`port`, `path` and `profile` are optional (2026-11-29): without them the client uses ONVIF's standard
port 80, takes the PTZ service address from the camera's `GetServices` (device service at
`/onvif/device_service`, then `/onvif/service`) and the first media profile with a PTZ configuration
from `GetProfiles`. Given values are used as they are (the Tapo above needs port 2020 and names its
profile; its `path` is found by `GetServices` when left out).

With a backend set, the hello and `EventFeatureFlagsUpdated` add `ptz:true`, `opticalZoom:false`,
pan/tilt `steps 0..8190` (`4095` = ONVIF 0), degrees pan `0..360`, tilt `±57`, and a dummy zoom/focus
range (`zoom.steps.max` must be > 0).

| Protect sends | Proxy does | Verified with the owner |
|---|---|---|
| `Center {x,y}` (UI arrows and click-to-centre) | ONVIF RelativeMove scaled by FOV | yes, directions calibrated |
| `GetCurrentPosition` | ONVIF GetStatus → steps/degrees | yes (preset save, Home created on connect) |
| `Preset config` + `go` | AbsoluteMove to the stored steps | yes: Home and preset 0 land within 0.0001 |
| `Preset set` (Home) | remembered for `go -1` | yes |
| `ContinuousMove` | ContinuousMove / Stop (+25 s safety stop) | not yet sent by the UI |
| `RelativePosition` | RelativeMove | not yet sent by the UI |
| `Zoom`, `Patrol`, `Enable/DisablePtzControl` | acknowledged | – |

Not implemented: the `ptz1` socket (Protect falls back to avclient; `GET /enable-control` returns 500 after
5 s), PTZ events (`EventMotorState` would enable auto-return to Home), patrols, zoom.
