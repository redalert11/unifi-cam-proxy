# Protect 7.3.74 camera protocol: compatibility

> The message-by-message tables below were written against Protect 7.3.74. Protect 7.4.114 is checked too;
> what changed is in [`compatibility/protect-7.4.114.md`](compatibility/protect-7.4.114.md).

Every camera message in Protect 7.3.74 (everything Protect sends a camera or handles from one), and what
the proxy does with it. Generated from the handler registry in `Unifi/wss_manager.py`; details and evidence in
`docs/simulation.md`.

Status: **handled** = explicit handler; **sent** = the proxy sends it; **auto-ack only** = gets a plain ok
(no timeout) but nothing more; **n/a** = for other device types or hardware a G4 Dome lacks;
**not sent** = optional camera events the simulation does not produce yet.

## Protect -> camera (requests and settings)

Summary: 39 n/a, 37 handled, 14 planned (PTZ)

| Message | Status |
|---|---|
| `DisableLogging` | handled (acknowledged, nothing to apply) |
| `GetStreamList` | n/a (AI Port only); auto-ack |
| `SmartMotionTest` | handled (acknowledged, nothing to apply) |
| `StartService` | handled (acknowledged, nothing to apply) |
| `TestAndApplyNetworkSettings` | handled (acknowledged, nothing to apply) |
| `AnalyticsTest` | handled |
| `AudioAgentChangeTuning` | handled |
| `ChangeAnalyticsSettings` | handled |
| `ChangeAudioEventsSettings` | handled |
| `ChangeBrightnessSettings` | handled |
| `ChangeClarityZones` | handled |
| `ChangeDeviceSettings` | handled |
| `ChangeInterfaceSettings` | handled |
| `ChangeIspSettings` | handled |
| `ChangeOsdSettings` | handled |
| `ChangeOverlaySettings` | handled |
| `ChangePTZAutoTrackSettings` | handled |
| `ChangeSmartDetectSettings` | handled |
| `ChangeSmartMotionSettings` | handled |
| `ChangeSoundLedSettings` | handled |
| `ChangeTalkbackSettings` | handled (talk-back, `docs/talkback.md`) |
| `ChangeVideoSettings` | handled |
| `EnableLogging` | handled |
| `GetIRZoneSettings` | handled |
| `GetIlluminance` | handled |
| `GetOverlaySettings` | handled |
| `GetRequest` | handled |
| `NetworkStatus` | handled |
| `Reboot` | handled |
| `ResetIspSettings` | handled |
| `ResetToDefaults` | handled |
| `SendWeatherUpdate` | handled |
| `SetIRZonePct` | handled |
| `StopService` | handled |
| `TurnOnOptimizeIR` | handled |
| `UpdateFaceDBRequest` | handled |
| `UpdateFirmwareRequest` | handled |
| `UpdateUsernamePassword` | handled |
| `AccessResponse` | n/a (other device types); auto-ack |
| `Adopt` | n/a (other device types); auto-ack |
| `CallStatusChanged` | n/a (other device types); auto-ack |
| `CancelOperation` | n/a (other device types); auto-ack |
| `ChangeAccessControlPlane` | n/a (other device types); auto-ack |
| `ChangeAccessSettings` | n/a (other device types); auto-ack |
| `ChangeFingerprintSettings` | n/a (other device types); auto-ack |
| `ChangeLcmGuiSettings` | n/a (other device types); auto-ack |
| `ChangeNaclKeyPair` | n/a (other device types); auto-ack |
| `ChangeNvrSettings` | n/a (other device types); auto-ack |
| `CustomAnimOperation` | n/a (other device types); auto-ack |
| `CustomSoundsOperation` | n/a (other device types); auto-ack |
| `DeleteFingerprint` | n/a (other device types); auto-ack |
| `DoorAccessGetHubMac` | n/a (other device types); auto-ack |
| `EventAudioStatus` | n/a (other device types); auto-ack |
| `GetACVoltage` | n/a (other device types); auto-ack |
| `GetAccessSettings` | n/a (other device types); auto-ack |
| `GetDatabaseCapacity` | n/a (other device types); auto-ack |
| `GetEnrolledFingerprints` | n/a (other device types); auto-ack |
| `GetFingerprintSettings` | n/a (other device types); auto-ack |
| `M43StatusLV` | n/a (other device types); auto-ack |
| `ManualPoIRequest` | n/a (other device types); auto-ack |
| `NfcReadingMode` | n/a (other device types); auto-ack |
| `PlayBuzzer` | n/a (other device types); auto-ack |
| `PlayState` | n/a (other device types); auto-ack |
| `PutRequest` | n/a (other device types); auto-ack |
| `RenameFingerprint` | n/a (other device types); auto-ack |
| `ResetAIPortStreams` | n/a (other device types); auto-ack |
| `ScanAP` | n/a (other device types); auto-ack |
| `SetChimeDuration` | n/a (other device types); auto-ack |
| `StitchDistance` | n/a (other device types); auto-ack |
| `TryAdopt` | n/a (other device types); auto-ack |
| `TurnOnColorNightVision` | n/a (other device types); auto-ack |
| `TurnOnFlashlightBriefly` | n/a (other device types); auto-ack |
| `ubnt_avclient_features` | n/a (other device types); auto-ack |
| `GetEdgeRecordingFiles` | n/a for G4 Dome (no SD slot); auto-ack |
| `InitSDRequest` | n/a for G4 Dome (no SD slot); auto-ack |
| `ListSDRequest` | n/a for G4 Dome (no SD slot); auto-ack |
| `Center` | planned (PTZ, Tapo) |
| `ContinuousMove` | planned (PTZ, Tapo) |
| `Cruise` | planned (PTZ, Tapo) |
| `DisablePtzControl` | planned (PTZ, Tapo) |
| `EnablePtzControl` | planned (PTZ, Tapo) |
| `EventPtzControlWindow` | planned (PTZ, Tapo) |
| `GetCurrentPosition` | planned (PTZ, Tapo) |
| `Home` | planned (PTZ, Tapo) |
| `Pan` | planned (PTZ, Tapo) |
| `PanTiltReset` | planned (PTZ, Tapo) |
| `Patrol` | planned (PTZ, Tapo) |
| `Preset` | planned (PTZ, Tapo) |
| `RelativePosition` | planned (PTZ, Tapo) |
| `Zoom` | planned (PTZ, Tapo) |

## Camera -> Protect (events)

Summary: 23 n/a, 9 not sent, 8 sent, 3 planned (PTZ), 1 not needed

| Message | Status |
|---|---|
| `EventAIPortStatus` | n/a (other device types) |
| `EventAccess` | n/a (other device types) |
| `EventAccessSettingsChanged` | n/a (other device types) |
| `EventBatteryLowTemp` | n/a (other device types) |
| `EventBatteryOverheatedStopDischarging` | n/a (other device types) |
| `EventBatteryVoltageLow` | n/a (other device types) |
| `EventDoorAccessHubMac` | n/a (other device types) |
| `EventEnclosureAttached` | n/a (other device types) |
| `EventEnrollFingerprintStatus` | n/a (other device types) |
| `EventIdentifyUserStatus` | n/a (other device types) |
| `EventLowMemoryState` | n/a (other device types) |
| `EventNfcCardScan` | n/a (other device types) |
| `EventTeleportState` | n/a (other device types) |
| `MCUEventMessage` | n/a (other device types) |
| `ManualPoIResponseMessage` | n/a (other device types) |
| `NotifyLensProtectLevel` | n/a (other device types) |
| `NotifyTiltLimits` | n/a (other device types) |
| `NotifyTiltProtectLevel` | n/a (other device types) |
| `PtMotorFaultStatus` | n/a (other device types) |
| `EventSDCardInserted` | n/a for G4 Dome (no SD slot) |
| `EventSDCardMounted` | n/a for G4 Dome (no SD slot) |
| `EventSDCardRemoved` | n/a for G4 Dome (no SD slot) |
| `EventSDCardUnmounted` | n/a for G4 Dome (no SD slot) |
| `DeferChangeVideoSettings` | not sent |
| `EventAnalytics` | not needed: old motion message, Protect 7.x DS ignores it (`EventSmartMotion` is sent) |
| `EventIspSettingsChanged` | not sent |
| `EventPinReset` | not sent |
| `EventPoorNetwork` | not sent |
| `EventResetIspSettings` | not sent |
| `EventSmartDetectSettingsRequest` | not sent |
| `EventStreamChanged` | not sent |
| `EventTransferRequestStatus` | not sent |
| `EventUpdateFirmwareFailure` | not sent |
| `AutoTrackRunningStatus` | planned (PTZ, Tapo) |
| `EventCommandStatus` | planned (PTZ, Tapo) |
| `EventMotorState` | planned (PTZ, Tapo) |
| `EventFeatureFlagsUpdated` | sent |
| `EventIspSceneStatus` | sent |
| `EventSmartAudio` | sent |
| `EventSmartDetect` | sent |
| `EventSmartMotion` | sent |
| `EventUpdateFirmwareStatus` | sent |
| `ubnt_avclient_hello` | sent |
| `ubnt_avclient_timeSync` | sent |

