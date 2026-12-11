# Web UI

The Bridge GUI is a single page in `bridge/`, served at `/`. How it looks: `DESIGN.md` (§5a for these pages).

- `bridge/index.html`: the rail (the Bridge version under the name, the menu Status, Cameras, Sensors, Modules,
  Logs, and at its foot how the cameras' connection to Protect stands and the Theme control), the view container,
  and the small script that sets light or dark before the first paint.
- `bridge/bridge.css`: styles (Geist light, Paper dark; works at 375 px). The colour tokens are at the top.
- `fonts/`: Geist, Geist Mono, IBM Plex Sans and Mono (woff2, SIL Open Font License), loaded by `fonts/fonts.css`.
- `bridge/bridge.js`: hash routes, no build step:
  - `#/`: Status: overall line, the container's services, one card per camera, the modules and sensors, what needs
    attention and what to do. `#/health` opens it too.
  - `#/cameras`: cameras list (camera table, start/stop, services).
  - `#/camera/<settings file>`: camera detail (snapshot, streams, PTZ, audio, simulation, remove).
  - `#/add`: add-camera wizard (ONVIF/RTSP camera or a simulated test-pattern camera), reached from Cameras.
  - `#/sensors`: ESPHome devices and alarm triggers; in the menu only while the Sensors module is on.
  - `#/modules`: one switch per optional module (`docs/modules.md`).
  - `#/logs`: camera, go2rtc and web logs.

Old links keep working: an unknown route (the removed `#/catalogue` too) opens Status.

API used by the GUI: `/api/cameras*`, `/api/bridge/*` (Web/bridge_api.py, Web/bridge_health.py; the version comes
from Web/version.py), `/api/sim/*?camera=<file>`, `/api/modules*`, `/api/doorbell/ring?camera=<file>`,
`/api/esphome*`, `/api/go2rtc/onvif/*`, `/api/flightcheck/*`, `/api/unifi/settings/generate`,
`/api/unifi/camera-models`, and the log endpoints.

Browser tests: `tests/test_gui_*.py` (Playwright, skipped in CI; `GUI_SHOTS=<folder>` saves screenshots).
