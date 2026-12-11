# UniFi Bridge: can we present ESPHome sensors to Protect as Protect sensors?

Feasibility study. Protect 7.3.74. Research only: everything below is from how Protect behaves, its
integration API description and configuration, and open-source emulators of other UniFi devices. No console,
camera or container was touched. Each claim is tagged **[confirmed]** (established from Protect itself),
**[inferred]** (deduced but not proven on the wire) or **[unknown]** (needs a capture or hardware).

**Status (2026-11-28):** groundwork built. The Bridge reads ESPHome devices over the native API
(`Web/esphome_bridge.py`), maps each entity as in section 7 (`Unifi/esphome_map.py`) and shows them on
the Sensors tab with the reading object a UFP-Sense would report.

**Status (2026-11-29):** path C built. Entity triggers on the Sensors tab call Protect's Alarm Manager
webhook (`Web/protect_alarms.py`). The API, the setup steps in Protect and the live-test procedure are
in `docs/protect-alarm-webhooks.md`. These are alarms, not sensor devices; path A is still the way to
get real Protect sensors.

## Verdict first

**Feasible with captures, Large effort.** There is a real path. A DIY sensor would be presented to Protect
as a **UFP-Sense** (`modelKey: "sensor"`) behind an **emulated BLE Bridge V2** that we also run. The
bridge side (discovery, adoption, the `ucp4` crypto handshake) is **known well enough to build without
hardware**. The sensor-behind-bridge side (the BLE advert in `discResult` and the `apiEvent` /
`sense/readings` payloads the bridge tunnels) is **mostly** known; the exact on-wire framing of the
tunnelled sensor API is the one piece that wants a capture of a real UP-Sense + bridge to nail down.

The data model is the good news: once a sensor is adopted, Protect consumes a flat JSON object of readings
with keys `tamper, wdet, wdetExt, alrmSmoke, alrmCmonx, glassBreak, pir, hall, accYHi,
temp/tempLo/tempHi, hum/humLo/humHi, als/alsLo/alsHi, button, buttonEvent`. Those map one-to-one onto
ESPHome `binary_sensor`/`sensor` entities. If we can deliver that object, Protect produces open/close,
motion, leak, tamper, temperature/humidity/light, glass-break and button events, with notifications
and Alarm-Manager integration, exactly like a real UP-Sense.

### Effort and value per path

| Path | What Protect sees | Effort | Value | Notes |
|---|---|---|---|---|
| **A. Emulated BLE Bridge V2 + UFP-Sense peer** | Real sensor tiles, all reading types, Alarm Manager | **L** | High | The real deal. The handshake is known; peer framing needs a capture. |
| **B. Emulated LoRa (SuperLink) bridge + LoRa sensor** | Same sensor model, LoRa variant | **L/XL** | High | More crypto (gateway keypairs) and no hardware to crib from. Harder than A. |
| **C. Alarm-Manager webhook** (`POST /v1/alarm-manager/webhook/{id}`) | A triggered alarm, no device | **S** | Medium | Already shipped by Protect; one authenticated POST per event. No sensor appears, but alarms/automations fire. |
| **D. Camera-side motion / smart-detect** (we already do this) | Motion/smart events on a *camera* | **S** | Medium | The Bridge already fakes these over avclient. Good for "something moved", not for contact/leak/temp. |
| **E. Direct UCP4 sensor (UP-AirQuality)** | An air-quality sensor | **M** | Low | The only sensor that adopts *without* a bridge, but it is air-quality-only; no contact/motion/leak. |

Recommended first milestone: **C now, A as the real build.** See §8.

---

## 1. Which device classes can be a sensor bridge?

Protect has three wireless-sensor transport families, decided per sensor by `connectionType`
(`ucp4 | bluetooth | lora | thread`) and resolved at adopt time:

- **BLE** sensors are carried by a **BLE bridge**.
- **LoRa** sensors are carried by a **LoRa (SuperLink) bridge**.
- **UCP4** sensors adopt directly over the devices API, no bridge. Only **UP-AirQuality** uses this today.

Who can be a **BLE / LoRa bridge** **[confirmed]**:

| Bridge | How Protect knows |
|---|---|
| **Dedicated BLE bridge** `UFP-UAP-B` (v1, platform mt7621) and `BLE-B` (v2, mt7622) | by its SKU |
| **Console / LinkStation with a BLE service port** | the discovery sub-field `BLE_BRIDGE_PORT` sets `ipcPort`; a bridge with `ipcPort > 0` is V2 |
| **LinkStation as LoRa/BLE/Thread bridge** | `featureFlags.hasBleBridge / hasLoraBridge / hasThreadBridge` from its service ports |
| **LoRa bridge (SuperLink)** | the `LORA_BRIDGE_PORT` sub-field |

**Cameras/doorbells are NOT sensor bridges here.** `hasBluetooth` is only a *camera* feature flag
(provisioning Bluetooth); nothing connects a camera's Bluetooth radio to sensor discovery or adoption.
**[confirmed]** that cameras are excluded; a camera cannot stand in for the bridge.

**Bridge V1 vs V2** **[confirmed]**: V2 is `ipcPort > 0`. V1 uses an HTTP discovery API
(`POST /discovery/start`); V2 uses the `ucp4` websocket (`discStart {phys:["coded"]}`). We would emulate
**V2** (cleaner, websocket-based).

**How Protect chooses / switches bridges** **[confirmed]**: every sensor keeps
`wirelessConnectionState.bridgeCandidates[]` and a chosen `wirelessConnectionSettings.chosenBridge`. Each
bridge that hears a sensor in its `discResult` adds a candidate `{id, signalQuality, lastSeen}`; Protect
picks or keeps the bridge with the best `signalQuality` (or the current one while adopted). For a single
emulated bridge this is trivial: we are always the only candidate.

## 2. How a bridge connects and adopts

**Transport is NOT the camera avclient.** A BLE Bridge V2 is adopted over the **`ucp4`** devices
websocket, and the console **dials out to the bridge** (the bridge runs the server):

- `wss://<bridge host>:<ipcPort or 8381>`, subprotocol **`ucp4`**, header `x-mode: 0`, the bridge's
  certificate not verified against a CA; the client certificate is the console's device certificate.
  **[confirmed]**
- Framing is a two-record head/body binary format (`type u8|format u8|compressed u8|reserved u8|
  len u32BE|payload`; format 1=JSON, 3=raw). **[confirmed]**
- **Adoption handshake (a crypto challenge):** after connect the console sends `bridgeInfoGet{}` (the bridge
  returns `{id}`), then `authKeys{key}` with an ephemeral X25519 public key, and the bridge must reply
  `{key}` with **its** X25519 public key. Both sides derive a shared key from that exchange and the two
  devices' identifiers. The console then sends `authSecret{clientID, secret}` and the bridge must reply
  `{secret}`: its own TLS certificate fingerprint, encrypted with the shared key. The console checks it
  against the certificate it sees on the connection, and the bridge is then authorised. **[confirmed]**

No bridge hardware should be needed to answer the handshake, which is why path A is "L" not "XL".
**[inferred]**: that a re-implementation matches byte-for-byte is unproven until tested.

**Discovery / adoption trigger** **[confirmed]**: the bridge must answer UBNT L2 discovery
(UDP/10001, the same responder the Bridge already has for cameras) with a **bridge** sysid/platform
(`UFP-UAP-B`/`BLE-B`) and, for V2, a `CUSTOM_UNIFI_FIELDS` TLV carrying the `BLE_BRIDGE_PORT` sub-field
(sub-type 1, u16). Protect reads that port into `ipcPort`, which makes the device a V2 bridge and, with
`nvr.enableBridgeAutoAdoption`, **auto-adopts** it (at most 16 bridges). No adoption *token* is used for
V2: trust is pinned on the bridge's TLS certificate fingerprint during the handshake. **[confirmed]**

**Can our existing emulated camera also be the bridge?** **No, not the same connection.** The camera
emulation speaks avclient (`/camera/1.0/ws`, subprotocol `secure_transfer`) and is a `modelKey:
camera`. A bridge is a separate `modelKey: bridge` device with a different discovery identity, a
different port, the `ucp4` subprotocol and the crypto handshake above. We need a **separate emulated
bridge device** (it can live in the same process and reuse the discovery responder and TLS cert, but
it is a distinct Protect device). **[confirmed]**

## 3. Sensor discovery and adoption *through* the bridge

Flow after the bridge is adopted: **[confirmed]**

1. Console sends `discStart {phys:["coded"]}` to the V2 bridge.
2. Bridge emits `discResult` events. Protect reads `{data, addr, signal}`, goes through `data[].value`,
   and recognises a sensor **only** by a fixed BLE service UUID:
   - `4BE1D028966D4E409074C783889E908C`: a configured `UFP-SENSE`;
   - `D3331F5CB661479082570583AF660553`: a factory-default (unconfigured) `UFP-SENSE`.
   - A custom-data TLV of type 22 says which console the sensor is bound to: the bytes after the marker
     `FF80` are the console id. **[confirmed]**
3. A valid advert yields `{mac, signal, model:"UFP-SENSE", configured, updated, consoleId}`: Protect creates
   a `modelKey: sensor` record, adds a bridge candidate and, if the sensor can be adopted, announces an
   unadopted device. **[confirmed]**

**So the sensor's "type/model" in discovery is not negotiated: every BLE sensor advertises as
`UFP-SENSE`.** We cannot present a distinct "DIY door sensor" model at this layer; we present a
UFP-Sense and let its *readings* determine what events fire. **[confirmed]**

**The tunnel.** Once adopted, the bridge forwards the sensor's own API as `apiEvent` frames. An
`apiEvent` body uses the head/body format; when the header `name` starts with `/api/1.0/`, the rest of the
path says what it is. `conn`/`adopted` carry connection state. The paths Protect handles are: the empty
path (device details), `stats`/`per_stats` (statistics), **`sense/readings` / `sense/hst_readings` /
`sense/per_readings` (readings)**, and `sense/alarm/stats` (ignored). **[confirmed]** The console drives
the sensor with `connOpen`, `apiRequest`, `connParamsSet` (BT mode), `resvCreate` (reserve the sensor's MAC
on the bridge) and others. **[confirmed]** The exact *binary framing and field encoding inside* `apiEvent`
(how the bridge wraps the sensor's `/api/1.0/sense/readings` body) is the part **[unknown]** without a
capture.

## 4. The data path after adoption

This is the best-specified part. For BLE/LoRa sensors Protect takes a flat object of readings, updates
the sensor and produces events. Fields it reads **[confirmed]**:

| Payload key(s) | Becomes | Event |
|---|---|---|
| `tamper` (bool) | `tamperingDetectedAt`; also reported to alarm integrations | tamper |
| `wdet` / `wdetExt` (bool) | `leakDetectedAt` / `externalLeakDetectedAt` | water leak |
| `alrmSmoke`, `alrmCmonx`, `glassBreak` (bool) | `smokeAlarmTriggeredAt`/`coAlarmTriggeredAt`/`glassBreakTriggeredAt`, `alarmTriggeredAt` | sensor alarm |
| `pir` (bool) | `isMotionDetected`, `motionDetectedAt` | motion |
| `hall` (bool, door/window) or `accYHi` (bool, garage) | `isOpened`, `openStatusChangedAt` | opened / closed |
| `temp` + `tempLo`/`tempHi`; `hum`+`humLo`/`humHi`; `als`+`alsLo`/`alsHi` | `stats.temperature/humidity/light` (the value, and safe / low / high / neutral against the thresholds) | extreme values |
| `button` (bool) + `buttonEvent` (`press`/`longPress`/`doublePress`) | `wirelessConnectionState.functionButtonPressedAt` | button pressed |

Open/close logic depends on `mountType` (door and window use `hall`; garage uses `accYHi`) and on
`featureFlags.acceleration` (or the LoRa acceleration property). Battery and signal come from the peer's
`conn`/`stats`/details messages, which also drive the low-battery state. **[confirmed]**

**Settings Protect pushes back to the sensor** (so we must accept and ignore/echo them)
**[confirmed]**: on the BLE path motion, temperature/humidity, LED and mount-type settings, clearing the
tamper flag, locate, reboot and so on. On the LoRa path `PROPERTY_SET` (temperature thresholds,
`wirelessConnectionSettings.updateInterval`) and `SET_LORA_SF_REQUEST` (spreading factor). Thresholds
and sensitivity are evaluated **on the console** against the raw `temp/hum/als` values, so the emulator
only has to report raw readings and accept the threshold pushes.

**Direct UCP4 path is air-quality-only** **[confirmed]**: Protect ignores these sensor events unless the
sensor is a UCP4 UP-AirQuality, and its `readingEvent`/`alertEvent` must be air-quality data (`aqi, tvoc,
pm1p0…pm10p0, voc, nox, co2, temperature, humidity`). So they are **not** a path for a contact/motion
sensor.

**[unknown], needs a real UP-Sense + bridge capture:** the byte framing of the tunnelled `apiEvent`;
the exact advert `data` record layout (TLV types other than 22, how `mac`/`signal` are carried); the
peer `conn`/`adopted`/`stats` payload shapes; the `hst_readings`/`per_readings` (history/periodic)
encodings; and which reading keys a real UP-Sense actually emits per model variant.

## 5. LoRa vs BLE: which is easier?

**BLE (path A) is easier.** **[confirmed]/[inferred]**

- The BLE V2 handshake is known (section 2), and open-source emulators of other UniFi devices show that the
  `ucp4` transport works against a real console.
- LoRa adds a second crypto layer: `ADOPT_REQUEST` carries `gatewayPublicKey` +
  `gatewayFallbackPublicKey` + `networkId`, then `DEVICE_INFO_REQUEST`, `PROPERTY_REQUEST/SET` and
  `SET_LORA_SF_REQUEST`: a LoRaWAN-style join we would have to emulate with **no hardware and no
  open-source crib**, and LoRa properties are numbered ids rather than the clean `sense/readings` JSON.
- Both ultimately feed the same readings, so BLE gets us the identical sensor UX for less work.

Pick **BLE V2**. Keep LoRa as a later option only if a real SuperLink is available to capture.

## 6. Alternatives if full emulation is too hard (ranked)

1. **Alarm-Manager webhook: path C, effort S, do this first.** The integration API exposes
   `POST /v1/alarm-manager/webhook/{id}` ("Send a webhook to the alarm manager to trigger configured
   alarms"; `id` = a user-defined `alarmTriggerId`). **[confirmed from the integration API description.]**
   A door/motion/leak event becomes one authenticated POST; the user wires each `id` to an
   alarm/automation in Alarm Manager. No device appears in Protect, but notifications, sirens and
   automations fire. This is the fastest real value and needs no protocol emulation, just an API
   token.
2. **Camera-side motion / smart-detect: path D, effort S.** The Bridge already emits
   `EventSmartDetect` / `EventSmartMotion` on avclient, and Protect turns them into motion/smart events.
   Good for "a PIR fired → motion on this camera", useless for contact/leak/temperature. Reuses existing
   code.
3. **Integration API `PATCH`/subscribe: effort S, read-mostly.** `/v1/sensors`, `/v1/subscribe/
   events` etc. let an integration *read* sensors and receive the event stream, but there is **no**
   endpoint to *create* a sensor or inject a reading. **[confirmed]** So the integration API cannot
   by itself make a DIY sensor appear; it only complements paths A/C.

## 7. ESPHome → Protect mapping

Target model to emulate: **UFP-Sense** (BLE path). ESPHome native API (`aioesphomeapi`) exposes
`binary_sensor`, `sensor`, `switch`, `button`, `light` entities with device classes; we subscribe to
state changes and translate into the readings object. *(ESPHome/`aioesphomeapi` specifics below
are from general knowledge; assumed, not verified against docs in this offline run.)*

| ESPHome entity (device_class) | Protect reading key | Protect field / event |
|---|---|---|
| `binary_sensor` door/window/garage_door/opening | `hall` (door/window) or `accYHi` (garage) | `isOpened` → opened / closed |
| `binary_sensor` motion/occupancy/presence | `pir` | `motionDetectedAt` → motion |
| `binary_sensor` moisture | `wdet` (`wdetExt` for a 2nd probe) | `leakDetectedAt` → water leak |
| `binary_sensor` tamper | `tamper` | `tamperingDetectedAt` → tamper |
| `binary_sensor` smoke / carbon_monoxide / sound(glass) | `alrmSmoke` / `alrmCmonx` / `glassBreak` | alarm triggers |
| `sensor` temperature | `temp` (+ `tempLo/tempHi` if we flag) | `stats.temperature` → extreme values |
| `sensor` humidity | `hum` | `stats.humidity` |
| `sensor` illuminance | `als` | `stats.light` |
| `sensor`/`binary_sensor` battery | peer `stats`/`conn` battery % | `batteryStatus`, low-battery event |
| `button` / `binary_sensor` (momentary) | `button` + `buttonEvent` | button pressed |
| `switch` / `light` (outputs) | n/a for UFP-Sense | would need Relay/Siren/Light emulation (separate, also blocked today) |

Thresholds (temp/hum/light low/high), motion sensitivity and mount type are **pushed by Protect** and
evaluated on the console; the emulator stores/echoes them and keeps sending raw values. A single
ESP32 with several entities maps to **one** emulated UFP-Sense (one MAC); a board with many sensors
could be several emulated sensors behind the one bridge (a V2 bridge reserves up to 7 clients).

## 8. Verdict, milestones, risks, unknowns

**Feasible with captures.** Nothing here is blocked by Protect's design; the blocker is reproducing
two under-documented wire formats: bridge adoption, which is largely understood, and the tunnelled sensor
API, which needs a capture.

**Minimal first milestone (ship value now, prove the hard path next):**
- **M0 (S):** Alarm-Manager webhook bridge (path C). ESPHome state change → `POST /v1/alarm-manager/
  webhook/{id}`. Delivers notifications/alarms today; no protocol risk.
- **M1 (M, no hardware):** Emulate a BLE **Bridge V2** that completes discovery + the `ucp4` crypto
  handshake, adopted and shown in Protect as a bridge with 0 sensors. This proves the handshake
  re-implementation against a real console. The main risk is the key derivation.
- **M2 (M→L):** Answer `discStart` with a synthetic `discResult` advertising one `UFP-SENSE` so an
  unadopted sensor appears and can be adopted.
- **M3 (L, needs capture):** Tunnel `apiEvent` `sense/readings` so real open/close/motion/leak/temp
  events flow from ESPHome. This is where a capture removes the framing unknowns.

**Risks to the Protect console (why we stay off real kit until M1 is solid):**
- `enableBridgeAutoAdoption` + a bridge discovery packet can make a live console **auto-adopt** our
  emulator; a malformed bridge could create a stuck/duplicate device or spam `discResult`. Do M1/M2
  against a disposable/test console only.
- A bad `discResult` or peer MAC could collide with a real sensor's MAC or create orphan
  bridge candidates. Use clearly-fake, reserved MACs.
- Getting the key derivation wrong just fails adoption (safe), but repeated failed adopts could churn
  device state.

**Unknowns that need a capture or hardware** (one real **UP-Sense + one bridge-capable device**, e.g.
a UFP-UAP-B/BLE-B or a LinkStation with BLE, captured on a lab console):
1. Exact binary framing of the tunnelled `apiEvent` (`/api/1.0/sense/readings` head/body encoding).
2. The `discResult` advert record layout beyond type 22 (how `mac`, `signal`, other TLVs are packed).
3. Peer `conn`/`adopted`/`stats`/`details` payload shapes (battery %, signal, uptime).
4. Which reading keys a real UP-Sense emits, and `hst_readings`/`per_readings` (history/periodic).
5. Confirmation that our handshake reproduction matches a real bridge (M1 proves this without a sensor).
6. LoRa join/property encoding (only if path B is pursued; needs a real SuperLink).

Items 1–4 are exactly what a UP-Sense capture removes; item 5 is removed by M1; item 6 is deferred.
