# Package detection on the main lens

Status: B1 (the camera declares package support; a simulator sends "packageDetected"; live on Test Camera
2026-12-01, below) and B2 (a detector, `Unifi/package_check.py`). Opt-in per camera, off by default.

## What Protect 7.3.74 does with it

| Camera reports in `features.smartDetect` | Protect sets | Used for |
|---|---|---|
| `package` | `featureFlags.smartDetectTypes` includes `package` | Alarm Manager "Package" trigger |
| `packageMaincam` | `featureFlags.hasPackageZoneSupportForPrimaryLens` | package is offered in the main lens's smart-detect zones and the zone editor (without it, Protect removes package from the zones) |

- No model or sysid check was found for either.
- `features.packageCamera` (`hasPackageCamera`) means a second, package lens (Doorbell Pro). The Bridge never claims it, so `channel=package` snapshots stay refused.

**The message.**
- A package is reported with one `EventSmartDetect` whose `edgeType` is `packageDetected`.
- Protect 6.1.65 reads from it:
  - `clockWall`;
  - `zonesStatus`, for the score;
  - `smartDetectSnapshots[]` (`smartDetectSnapshot`, `smartDetectSnapshotType: "package"`);
  - `smartDetectSnapshotFullFoV`.
- It then creates one `smartDetectZone` event with `smartDetectTypes ["package"]`.
- It skips the event when the camera's recording mode is `never`.
- The 7.x Device Server (DS) keeps this path. Checked live (below):
  - whether it accepts the message from a camera without a package lens;
  - which status value it expects in `zonesStatus`;
  - which snapshot names it asks for.
- The Bridge answers `motionSnapshotPackage` (360×360) and `motionSnapshotPackageFullFoV` (640×360) like the other snapshot names. It now logs every `GetRequest` name it does not answer with an image (`GetRequest what=... not answered with an image`), so a name it doesn't know yet shows up in the camera log.

## Use

- Turn on or off: `POST /api/cameras/<settings file>/package {"enabled": true|false}`. The camera reconnects, so Protect gets the new features. The setting is stored as `package.enabled` in the camera's settings.
- Package zone: in Protect, edit the camera's smart-detect zone and tick Package. Protect sends it in `ChangeSmartDetectSettings` `zones.N.objectTypes`. Frigate ignores the type, since it has no package label.
- Simulate: `POST /api/sim/package?camera=<settings file> {"confidence": 80, "zone": optional}`.
  - The default zone is the first zone Protect set to package, else 1.
  - The reply is 400 when package detection is off for the camera, and 409 when it's not connected.
- Turn off: `{"enabled": false}`. Protect then removes `package` from the camera's zones by itself.

## Live checks (test cameras only)

| # | Check | Pass |
|---|---|---|
| L1 | Turn on | `featureFlags.smartDetectTypes` includes package, `hasPackageZoneSupportForPrimaryLens` true |
| L2 | Package zone | Protect keeps `package` in the zone; `ChangeSmartDetectSettings` carries it |
| L3 | `POST /api/sim/package` | one event with `smartDetectTypes ["package"]` and thumbnails; note the DS log lines and the `GetRequest` names |
| L7 | Turn off | the flags are false again, and package is gone from the zones |

- **Model:** the Bridge presents a G4 Dome, which has no package support in real life. Protect 7.3.74 accepts it. Re-run L1 after a Protect update, in case a later version starts checking the model.

### Live result (B1, Test Camera, 2026-12-01)

- L1, L2 and L3 passed. The DS accepted `packageDetected` from a camera without a package lens and stored a
  `smartDetectZone` event with `smartDetectTypes ["package"]`, lasting 6 s.
- It asked only for `smartDetectZoneSnapshot` and `smartDetectZoneSnapshotFullFoV`, both names the Bridge
  already answered. No `errors.log` lines.
- Two gaps: score 0, because the DS took no score from `zonesStatus`, so B2 also sends a package
  descriptor; and no full-FoV id in the event JSON.

## Detector (B2)

`Unifi/package_check.py`, run by `Web/frigate_bridge.py` for cameras with `package.enabled` and at least one
zone set to package:

1. **Trigger:** a Frigate `person` event ends.
2. **First look:** after 6 s, the detector looks at one High-stream frame (go2rtc `frame.jpeg`).
3. **Candidates:** boxes scoring at least 0.30, of parcel size, whose bottom centre is inside a package
   zone, and that aren't an already-reported parcel.
4. **Second look:** after 15 s more, the detector looks again. The boxes still there (overlap at least
   0.4) are reported. Each sends one `packageDetected` with its own box, score and zone. The frame is
   filed under the message's snapshot names, so Protect gets a crop of the parcel and the full view.
5. **Memory:** reported parcels are remembered. A later look that no longer sees one forgets it; that's
   only logged, since Protect has no removal event.

**Model:** OWLv2 B/16 (`google/owlv2-base-patch16-ensemble`, Apache-2.0), using the public ONNX export
`Xenova/owlv2-base-patch16-ensemble`.
- Prompts: "a cardboard box", "a package", "a parcel", "a paper bag".
- It runs on the CPU with onnxruntime, 8 threads, about 1.4 s per 1080p frame, two frames per check.
- `onnx/model.onnx` (614 MB) and `tokenizer.json` are downloaded once into `PACKAGE_MODEL_DIR`
  (default `/data/models/owlv2-base-patch16-ensemble`). They are never in the image or the repo.
- Without onnxruntime, tokenizers or the model, the check is off, and `GET /api/frigate/status`
  (`packageDetector`) says why.

**Offline probe (2026-11-30):** three real deliveries at a front door (box, small parcel, paper
bag), 22 frames.
- Every frame with the parcel down found it (0.35–0.68).
- Every empty-doormat frame was 0.12 or below.
- A few unstable side boxes were 0.25–0.26, under the threshold.
- The clips are private and are not in the repo.

**Not handled yet:** night/IR frames, a parcel left without a person event (for example while Frigate
misses the courier), and a parcel carried in by someone who stays in view.

**Status:** `GET /api/frigate/status`, `cameras.<file>.package` (`known`, `triggers`, `looks`, `reported`,
`gone`, `errors`, `last`).
