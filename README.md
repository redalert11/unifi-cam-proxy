# unifi-cam-proxy: the UniFi Bridge

[![Tested with UniFi Protect 7.4.114](https://img.shields.io/badge/UniFi%20Protect-7.4.114%20tested-0559C9)](docs/compatibility.md)
[![Bridge version 0.9.0](https://img.shields.io/badge/version-0.9.0-informational)](CHANGELOG.md)
[![CI](https://github.com/redalert11/unifi-cam-proxy/actions/workflows/check.yml/badge.svg)](https://github.com/redalert11/unifi-cam-proxy/actions/workflows/check.yml)
[![Licence: AGPL-3.0-or-later](https://img.shields.io/badge/licence-AGPL--3.0--or--later-blue)](LICENSE)

The Bridge makes any RTSP or ONVIF camera show up in UniFi Protect as a UniFi camera. Protect adopts it,
records it, shows it live on every device, and gets smart detections for it, even when the camera itself has
none. One container runs all your cameras, and Protect stays the only place where you configure them.

The Bridge is built on [Frigate](https://github.com/blakeblackshear/frigate)'s container image. Frigate brings
go2rtc (the stream hub every camera connects to once), ffmpeg with hardware acceleration, and the object and
audio detector; the Bridge adds the UniFi cameras and a small web page to add and watch them.

> The Bridge works with UniFi Protect but is **not affiliated with or endorsed by Ubiquiti**. "UniFi" and
> "UniFi Protect" are trademarks of Ubiquiti Inc.

Version 0.9.0, the first public release.

## Contents

1. [What works](#what-works)
2. [Requirements](#requirements)
3. [Quick start](#quick-start)
4. [Adding a camera](#adding-a-camera)
5. [Modules](#modules)
6. [Choosing the hardware](#choosing-the-hardware)
7. [Troubleshooting](#troubleshooting)
8. [How it talks to Protect](#how-it-talks-to-protect)
9. [Documentation](#documentation)
10. [Credits](#credits)
11. [Licence](#licence)
12. [Disclaimer](#disclaimer)

## What works

- **Discovery and adoption** like a real UniFi camera; settings, feature flags, firmware shown as up to date.
- **Live view** on every device (including the phone app's "Auto" quality), continuous recording, snapshots.
- **Audio** from the camera as AAC and Opus; a silent track when the camera has no microphone.
- **Smart detections from Frigate**: people, vehicles, animals and packages as Protect smart detections with
  thumbnails, and audio detections such as speech. Zones, privacy masks and sensitivity come from Protect.
- **PTZ** through ONVIF: arrows, presets, Home ([`docs/ptz.md`](docs/ptz.md)).
- **Talk-back**: Protect's talk button plays on the camera's speaker through go2rtc
  ([`docs/talkback.md`](docs/talkback.md)).
- **Many cameras in one container on one address**; start, stop and restart each one from the web page.
- **Optional modules**: ESPHome sensors and Protect alarm triggers, and doorbell rings (see [Modules](#modules)).

What Protect sends a camera, message by message, and what the Bridge does with it:
[`docs/compatibility.md`](docs/compatibility.md). What a setting in Protect really changes on a camera that is not a
UniFi camera: [`docs/settings-honesty.md`](docs/settings-honesty.md).

**Not yet:** one-click adoption from the web page (you click Adopt in Protect), and real Protect sensor devices.

## Requirements

- **A Linux machine with Docker** (Docker Compose v2). Any x86-64 host that runs Frigate will do.
- **A macvlan network**, so the Bridge has its own address on your LAN. Protect finds cameras by broadcast
  (UDP 10001) and adopts them on port 443, so the Bridge must be on the same network segment as your UniFi
  console, with an address and MAC of its own.
- **UniFi Protect.** The version the Bridge is tested with is `TESTED_PROTECT` in
  [`Web/version.py`](Web/version.py); the web page's footer shows it too. Notes for other versions are in
  [`docs/compatibility/`](docs/compatibility/).
- **Optional: detection hardware.** An Intel iGPU or NPU (`/dev/dri`, `/dev/accel`), or an NVIDIA GPU. Without
  one, Frigate detects on the CPU, which is fine for one or two cameras.
- **Cameras** that give RTSP streams; ONVIF is needed for PTZ, image settings and discovery in the wizard.

## Quick start

1. Clone this repository on the Docker host.
2. Copy the example compose file and edit it:

   ```sh
   cp compose.example.yaml compose.yaml
   ```

   In `compose.yaml` set the address and MAC the Bridge gets on your LAN, your time zone, and the network
   interface of the host (`parent`). The comments in the file say what to change. Uncomment the `/dev/dri` lines
   to give Frigate an Intel iGPU.
3. Build and start it:

   ```sh
   docker compose up -d --build
   ```

   The first build downloads Frigate's image (a few GB).
4. Open the web page at `http://<the Bridge's address>:8000` from **another machine** on your LAN. With macvlan,
   the Docker host itself cannot reach the container; that is how macvlan works, not a fault of the Bridge.

Everything the Bridge stores (camera settings, certificates, streams, web settings) lives in the `data` volume
at `/data`; Frigate's config and database live in the `frigate` volume at `/config`. Both survive rebuilds.

Run **one** Bridge per set of cameras: two containers that announce the same camera confuse Protect.

## Adding a camera

1. In the web page, open **Cameras** and choose **Add camera**.
2. **Find the camera**: pick it from the cameras found on the network (ONVIF discovery), or type its address or
   its RTSP URLs. Enter the camera's user name and password.
3. **Streams**: the Bridge probes the camera and proposes the High, Medium and Low streams Protect needs. If the
   camera has no third stream, the Bridge makes one.
4. **Name and model**: name the camera, and check the UniFi model it will show as (a PTZ model when the camera
   can pan and tilt) and whether Frigate detects on it.
5. **Review** and start it. The camera now waits for adoption.
6. **Adopt in Protect**: the camera appears in UniFi Protect as ready to adopt within a minute. Click **Adopt**.

Only one camera waits for adoption at a time; add the next one when the first is adopted. From then on,
configure the camera in Protect (recording, zones, smart detections, sensitivity, image settings): the Bridge
passes Protect's settings on to the camera and to Frigate. The camera's page in the Bridge shows its streams,
its connection to Protect, a snapshot and its logs.

## Modules

The camera is the core. Two optional modules add more, each with its own switch on the **Modules** page; a module
is off until you switch it on, and a module that is off changes nothing.

- **Sensors**: ESPHome devices, read over ESPHome's native API, and triggers for Protect's Alarm Manager
  ([`docs/protect-alarm-webhooks.md`](docs/protect-alarm-webhooks.md)).
- **Doorbell**: makes a camera a doorbell in Protect and sends the ring.

Details: [`docs/modules.md`](docs/modules.md).

## Choosing the hardware

The **Hardware** card on the Status page shows what Frigate's detection and video decoding run on and lets you
choose: Intel iGPU, Intel NPU, NVIDIA GPU or CPU. **Automatic** (the default) picks the first that is available,
in that order. A device is only offered when the container can see it, so pass it in first:

| Hardware | In `compose.yaml` | Notes |
|---|---|---|
| Intel iGPU | `devices: [/dev/dri/renderD128:/dev/dri/renderD128]` | Detection with OpenVINO and VAAPI decoding. The usual choice. |
| Intel NPU | `devices: [/dev/accel/accel0:/dev/accel/accel0]` | Detection only. |
| NVIDIA GPU | Frigate's TensorRT image (`FRIGATE_IMAGE` build argument, e.g. `ghcr.io/blakeblackshear/frigate:stable-tensorrt`) and the NVIDIA container runtime | Needs a YOLOv9 model file ([`docs/frigate.md`](docs/frigate.md)). |
| CPU | nothing | Always available; slow with many cameras. |

The detector model, and how to provide YOLOv9 for better detections, are in [`docs/frigate.md`](docs/frigate.md).

## Troubleshooting

- **The camera never shows up in Protect.** The Bridge must be on the same LAN segment as the console (macvlan,
  not bridge networking), and no firewall may block UDP 10001 or TCP 443 to the Bridge's address. Only one
  camera waits for adoption at a time: check that no other new camera is still waiting.
- **The web page does not open.** Open it from another machine, not from the Docker host (see Quick start).
- **Adopted, but no video.** Open the camera's page: it says whether the camera answers and which stream is
  missing. Check the camera's RTSP URLs and password. Some cameras allow only a few stream sessions; the Bridge
  reads each stream once through go2rtc, so close other apps that read the camera directly.
- **No smart detections.** Smart detections must be on for the camera in Protect. The Status page shows whether
  Frigate is running and what it detects on; see [`docs/frigate.md`](docs/frigate.md).
- **Everything else**: the **Logs** page shows the Bridge's log, per camera and filtered by level. Include it when
  you report a problem.

## How it talks to Protect

The Bridge replays what a real UniFi camera does: it answers Protect's discovery broadcast (UDP 10001), accepts
the adoption command (HTTPS 443), logs in to Protect over a WebSocket (7442), and sends video, audio and metadata
as Protect's extended FLV (TLS on 7550).

| Port | Protocol | Direction | Purpose |
|---|---|---|---|
| 10001 | UDP | Protect → camera | Discovery broadcast and the camera's reply |
| 443 | HTTPS | Protect → camera | `/api/1.2/manage`: adoption |
| 7442 | WSS | camera → Protect | Login with the adoption token, settings both ways |
| 7550 | TCP/TLS | camera → Protect | Extended FLV: video, audio and metadata up, control down |

The full protocol notes, with the FLV tag layout and a sample stream, are in [`docs/protocol.md`](docs/protocol.md).

## Documentation

| Topic | Doc |
|---|---|
| Protocol: discovery, adoption, 7442, 7550 and the FLV format | [`docs/protocol.md`](docs/protocol.md) |
| What works with which Protect message | [`docs/compatibility.md`](docs/compatibility.md) |
| Frigate: hardware, model, objects, audio, lines and zones | [`docs/frigate.md`](docs/frigate.md) |
| Modules: core, sensors, doorbell | [`docs/modules.md`](docs/modules.md) |
| Talk-back | [`docs/talkback.md`](docs/talkback.md) |
| PTZ | [`docs/ptz.md`](docs/ptz.md) |
| Image and stream settings over ONVIF | [`docs/onvif-settings.md`](docs/onvif-settings.md) |
| What Protect's settings really change | [`docs/settings-honesty.md`](docs/settings-honesty.md), [`docs/protect-settings.md`](docs/protect-settings.md) |
| When a camera stops sending | [`docs/source-health.md`](docs/source-health.md) |
| Package detection | [`docs/package.md`](docs/package.md) |
| ESPHome → Protect alarms | [`docs/protect-alarm-webhooks.md`](docs/protect-alarm-webhooks.md) |
| Test pattern, video player, simulated events | [`docs/simulation.md`](docs/simulation.md) |
| Plan and decisions | [`docs/roadmap.md`](docs/roadmap.md) |
| Changes per release | [`CHANGELOG.md`](CHANGELOG.md) |

Contributing and running the tests: [`CONTRIBUTING.md`](CONTRIBUTING.md). Reporting a security problem:
[`SECURITY.md`](SECURITY.md).

## Credits

The Bridge is a fork of [unifi-cam-proxy](https://github.com/keshavdv/unifi-cam-proxy) by Keshav Varma and its
contributors, who first showed that a camera can talk to Protect as a UniFi camera. It is built on
[Frigate](https://github.com/blakeblackshear/frigate) and [go2rtc](https://github.com/AlexxIT/go2rtc). Every bundled
component and its licence is listed in [`CREDITS.md`](CREDITS.md).

## Licence

The Bridge is licensed under the GNU Affero General Public License v3.0 or later (AGPL-3.0-or-later); the full text
is in [`LICENSE`](LICENSE). The original project's MIT notice (Copyright (c) 2023 Keshav Varma) is kept in
[`LICENSES/`](LICENSES/), and bundled third-party components keep their own licences ([`CREDITS.md`](CREDITS.md)).

In plain terms: if you run a modified Bridge for other people to use over a network, you must offer them the
source code of your modified version under the same licence.

## Disclaimer

This is an independent project. It is not affiliated with, endorsed by or supported by Ubiquiti Inc. It talks to
UniFi Protect the way the cameras do, which Ubiquiti can change in any update; a Protect update can stop it working
until the Bridge is updated. Use it at your own risk, and keep the web page on a network you trust: it has no login
([`SECURITY.md`](SECURITY.md)).
