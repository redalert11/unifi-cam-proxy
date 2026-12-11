# Changelog

## Unreleased

- Tested with UniFi Protect 7.4.114.
- Removed the dev container and the old single-camera image.
- README badges for the tested Protect version, the Bridge version, CI and the licence.
- A new contributing guide, issue forms for bugs and feature requests, and a pull request template.

## 0.9.0 (first public release)

- Any RTSP or ONVIF camera shows up in UniFi Protect as a UniFi camera: discovery, adoption, settings, firmware
  shown as up to date.
- Live view on every device, continuous recording and snapshots; audio as AAC and Opus.
- Many cameras in one container on one address, each started, stopped and restarted from the web page.
- Smart detections from Frigate (people, vehicles, animals, packages, and audio such as speech) as Protect smart
  detections with thumbnails; zones, masks and sensitivity come from Protect.
- Detection and decoding hardware chosen on the Status page: Intel iGPU, Intel NPU, NVIDIA GPU or CPU, or Automatic.
- PTZ through ONVIF (arrows, presets, Home), talk-back to the camera's speaker, image and stream settings over
  ONVIF.
- Web page: Status, Cameras with an add-camera wizard (discovery, probe, streams, model), a page per camera, Logs,
  light and dark themes.
- Optional modules: Sensors (ESPHome devices, Protect Alarm Manager triggers) and Doorbell.
- Test cameras: a test pattern, and a video player that plays uploaded clips through a camera to try detections
  without a real scene.
