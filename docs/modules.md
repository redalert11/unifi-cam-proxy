# Modules: what is core, what is optional

The Bridge is a **camera core** plus optional **modules** (owner decision 2026-12-08). Everything runs in the one
container. A module is off until it is switched on, and a module that fails must never affect a camera.

| Part | Covers | Scope |
|---|---|---|
| **Core** | video, recording, snapshots, detections, zones, audio, talk-back, PTZ, image settings, package check | always on |
| **`sensors`** | ESPHome devices and the Alarm Manager triggers. Later: real Protect sensors (`docs/sensors-feasibility.md`, parked) | whole Bridge |
| **`doorbell`** | declares a camera as a doorbell and sends the ring. Later: button sources, chime | per camera |

## Rules

1. `Unifi/` (the core) never imports a module at import time. The only link is the registry's feature hook below.
2. Every call from the core or the web app into a module is guarded: an exception is logged, the module's state
   becomes `error`, and the camera or the page goes on.
3. Switching a module on or off works without restarting the container.
4. A module that is off runs no threads, opens no connections and changes nothing a camera tells Protect.
5. `/data` keeps its layout. A module adds keys, and never moves or renames a file.

## Code

| File | Holds |
|---|---|
| `Modules/registry.py` | `Module` (id, name, description, scope, `default_enabled()`, `start()`, `stop()`, `camera_features(settings, features)`) and `ModuleRegistry` (switches, states, guarded calls) |
| `Modules/sensors.py` | wraps `Web/esphome_bridge.py` and `Web/protect_alarms.py`, which stay where they are |
| `Modules/doorbell.py` | the doorbell feature flag and the ring message |
| `Web/modules_api.py` | the HTTP API below |

The switch is stored in the web settings as `modules.<id>.enabled`.

**`sensors` when nothing is stored yet:** on if ESPHome devices or alarm rules already exist in `Web/data`, else off.
An existing installation must keep working after the update without anyone touching a switch.

## API (the contract between backend and GUI)

`GET /api/modules`

```json
{"modules": [
  {"id": "sensors", "name": "Sensors", "description": "ESPHome devices and alarm triggers",
   "scope": "bridge", "enabled": true, "state": "running", "error": null},
  {"id": "doorbell", "name": "Doorbell", "description": "Lets a camera ring in Protect",
   "scope": "camera", "enabled": false, "state": "off", "error": null}
]}
```

`state` is `off`, `running` or `error`; `error` is one plain sentence or `null`.

| Request | Body | Answer |
|---|---|---|
| `POST /api/modules/{id}` | `{"enabled": bool}` | the module's entry as above; 404 for an unknown id; 400 if `enabled` is not a boolean |
| `POST /api/cameras/{file}/doorbell` | `{"enabled": bool}` | `{"doorbell": {"enabled": bool}, "restarted": bool}`, like `/package`: a running camera reconnects so Protect learns the new feature. 409 if the module is off |
| `POST /api/doorbell/ring?camera={file}` | none | `{"sent": {...payload}}`; 409 if the module is off, the camera's doorbell is off or the camera is not connected |

`GET /api/cameras/{file}/detail` also answers `"doorbell": {"enabled": bool}`, the camera's own switch, whether the
module is on or off. A camera that never had the setting answers `false`.

Switching the `doorbell` module on or off reaches Protect at once: the module reconnects the running cameras whose own
`doorbell.enabled` is on, and no other camera. At Bridge start no camera runs yet, so nothing reconnects then. A
reconnect that fails is logged and does not stop the switch.

While `sensors` is off, `/api/esphome*` and the alarm routes answer 409 `{"detail": "The Sensors module is off"}`.

## Doorbell: what is known about the ring

| Fact | Protect version |
|---|---|
| A camera is a doorbell when its features say `doorbell: true` (Protect's `featureFlags.isDoorbell`) | 6.1.65 and 7.3.74 |
| The camera reports a press with function name `MCUEventMessage` and payload `{"eventType": "EventRingButtonPressed"}`. Nothing else in the payload is used | 6.1.65 |
| Protect then makes one `ring` event, sets `lastRing` and takes the thumbnail itself (a snapshot about 1 s after the press). A second press while a ring is active extends it | 6.1.65 |
| 7.3.74 handles camera messages in its Device Server, which still handles the ring, with a cooldown | 7.3.74 |

**Proven live:** Protect 7.3.74 takes this message (a test camera, 2026-12-09). One press gave one `ring` event that
starts 2 s before the press and lasts 10 s, with a thumbnail, and set `lastRing`. Protect asked the camera for its
picture twice in the first 0.3 s (`GetRequest`, `what: snapshot`, medium quality), and its ring alarm ran.

**Not built:** a real button. The only source is "Ring once" on the camera's page; what presses it for real (ESPHome
button, camera input, other) is undecided and future work (owner, 2026-12-08). Chimes stay blocked: there is no known way
to emulate one.
