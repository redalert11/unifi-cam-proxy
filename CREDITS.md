# Credits

UniFi Bridge is licensed under the GNU Affero General Public License v3.0 or later
(AGPL-3.0-or-later, see [`LICENSE`](LICENSE)). It builds on, or ships with, the work below. Each
part keeps its own licence.

## Code this repository is based on

| Project | Licence | Notes |
| --- | --- | --- |
| [unifi-cam-proxy](https://github.com/keshavdv/unifi-cam-proxy) by Keshav Varma and contributors | MIT | This repository is a fork of it. The original notice is kept in [`LICENSES/MIT-unifi-cam-proxy.txt`](LICENSES/MIT-unifi-cam-proxy.txt). |

## Bundled in the container images

| Component | Licence | Where |
| --- | --- | --- |
| [Frigate](https://github.com/blakeblackshear/frigate) | MIT | Base image of the Bridge image (`docker/bridge/Dockerfile`). Frigate's image brings its own components (ffmpeg, detectors, s6-overlay, ...) under their own licences. |
| [go2rtc](https://github.com/AlexxIT/go2rtc) by Alexey Khit | MIT | Downloaded into the plain image (`Dockerfile`); comes with Frigate in the Bridge image. |
| Debian packages (ffmpeg, openssl, tshark, curl, iputils-ping, tzdata) | Their own licences (tshark is GPL-2.0-or-later, ffmpeg LGPL/GPL) | Installed with `apt-get` in the images; separate programs, not linked into the Bridge. |

## Fonts bundled with the web page

| Font | Licence | Where |
| --- | --- | --- |
| Geist and Geist Mono (c) Vercel | SIL Open Font License 1.1 | `Web/static/fonts/` (woff2, latin subset), notice in `Web/static/fonts/OFL-Geist.txt` |
| IBM Plex Sans and IBM Plex Mono (c) IBM | SIL Open Font License 1.1 | `Web/static/fonts/` (woff2, latin subset), notice in `Web/static/fonts/OFL-IBM-Plex.txt` |

## Python packages (`requirements.txt`)

Installed from PyPI at build time, not copied into this repository.

| Package | Licence |
| --- | --- |
| requests, aiohttp, cryptography | Apache-2.0 (cryptography: Apache-2.0 OR BSD-3-Clause; aiohttp: Apache-2.0 AND MIT) |
| av (PyAV) | BSD-3-Clause; its wheels bundle FFmpeg (LGPL-3.0-or-later) and codec libraries such as x264/x265 (GPL-2.0-or-later) |
| numpy, uvicorn, websockets, flask | BSD-3-Clause (numpy also bundles 0BSD/MIT/Zlib/CC0 parts) |
| fastapi, PyYAML, ffmpeg (the PyPI wrapper) | MIT |
| Pillow | MIT-CMU |
| paramiko | LGPL-2.1 |
| zeroconf | LGPL-2.1-or-later |

Notable transitive dependencies: certifi (MPL-2.0), typing_extensions and aiohappyeyeballs
(PSF-2.0); the rest are MIT, BSD or Apache-2.0. All of these can be used by an AGPL-3.0 program.

## Referenced, not bundled

- **YOLOv9** detector model by WongKinYiu (GPL-3.0): optional; you export it yourself and copy it into the
  running container. It is kept out of this repository and the images (see `docs/frigate.md`).

## Trademarks

"UniFi" and "UniFi Protect" are trademarks of Ubiquiti Inc. This project is not affiliated with or endorsed by
Ubiquiti. Protect's own files are not part of this repository.
