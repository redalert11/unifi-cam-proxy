import logging
from dataclasses import dataclass
from typing import Optional

from Unifi.camera_data.camera_settings import CameraSettings
from Unifi.drivers.source_watch import SourceWatch
from Unifi.wss_manager import NotConnectedError, WssManager


@dataclass
class WssServiceStatus:
    running: bool
    token_present: bool
    host: Optional[str]


class WssService:
    def __init__(
        self,
        settings: CameraSettings,
        token_event,
        stop_event,
        logger: logging.Logger,
        tcp_in_log: logging.Logger | None = None,
        tcp_out_log: logging.Logger | None = None,
        driver=None,
    ) -> None:
        self.settings = settings
        self.token_event = token_event
        self.stop_event = stop_event
        self.logger = logger
        self.tcp_in_log = tcp_in_log
        self.tcp_out_log = tcp_out_log
        self.driver = driver
        self._manager: Optional[WssManager] = None

    def start(self) -> bool:
        if self._manager and self._manager.is_alive():
            return False
        self.stop_event.clear()
        self._manager = WssManager(
            self.settings,
            self.token_event,
            self.stop_event,
            self.logger,
            tcp_in_log=self.tcp_in_log,
            tcp_out_log=self.tcp_out_log,
            driver=self.driver,
        )
        self._watch_source(self._manager)
        self._manager.start()
        self.logger.info("WSS manager started")
        return True

    def _watch_source(self, manager: WssManager) -> None:
        """Give the connection its check of the camera's video source. Never keeps a camera from
        starting: without the check it connects as if the source were there."""
        try:
            watch = SourceWatch(self.settings, manager.driver, self.logger)
            manager.source = watch
            manager.driver.source_watch = watch
        except Exception as exc:
            self.logger.warning("Source check unavailable: %s", exc)

    def _source(self):
        manager = self._manager
        return getattr(manager, "source", None) if manager is not None and manager.is_alive() else None

    def source_status(self) -> dict:
        """{"online": bool, "since": unix seconds the video stopped, or None}."""
        source = self._source()
        return {"online": True, "since": None} if source is None else source.status()

    def source_waiting(self) -> bool:
        """Not connecting yet: no video from the source since the camera started."""
        source = self._source()
        return bool(source is not None and source.waiting)

    def stop(self, timeout: float = 5.0) -> bool:
        if not self._manager:
            return False
        self.stop_event.set()
        self.token_event.set()  # wake a manager waiting for a token or retrying
        if self._manager.is_alive():
            self._manager.join(timeout=timeout)
        if self._manager.is_alive():
            self.logger.warning("WSS manager still running %.0f s after stop", timeout)
        return True

    def ring(self, function_name: str, payload: dict) -> None:
        """Send a doorbell ring on the live connection (WssManager.ring)."""
        if not self._manager or not self._manager.is_alive():
            raise NotConnectedError("WSS service is not running")
        self._manager.ring(function_name, payload)

    def simulate_motion(self, edge: str, level: Optional[int] = None) -> dict:
        """Send a simulated motion start/stop (EventAnalytics) on the live connection."""
        if not self._manager or not self._manager.is_alive():
            raise NotConnectedError("WSS service is not running")
        return self._manager.simulate_motion(edge, level)

    def simulate_smart_detect(self, object_type: str, seconds: float, confidence: int = 85,
                              re_verify_eligible: bool = False, re_verification_snapshot_path=None) -> dict:
        """Start one simulated smart detection (EventSmartDetect) on the live connection."""
        if not self._manager or not self._manager.is_alive():
            raise NotConnectedError("WSS service is not running")
        return self._manager.simulate_smart_detect(object_type, seconds, confidence, re_verify_eligible=re_verify_eligible,
                                                   re_verification_snapshot_path=re_verification_snapshot_path)

    def simulate_audio(self, audio_type: str, seconds: float, level: int = 80) -> dict:
        """Start one simulated audio detection (EventSmartAudio) on the live connection."""
        if not self._manager or not self._manager.is_alive():
            raise NotConnectedError("WSS service is not running")
        return self._manager.simulate_audio(audio_type, seconds, level)

    def simulate_package(self, confidence: int = 80, zone=None) -> dict:
        """Send one simulated "packageDetected" EventSmartDetect on the live connection."""
        if not self._manager or not self._manager.is_alive():
            raise NotConnectedError("WSS service is not running")
        return self._manager.simulate_package(confidence, zone)

    def simulate_scene(self, scene: str, lux=None) -> dict:
        """Switch the simulated day/night scene (EventIspSceneStatus) on the live connection."""
        if not self._manager or not self._manager.is_alive():
            raise NotConnectedError("WSS service is not running")
        return self._manager.simulate_scene(scene, lux)

    def day_night_status(self) -> dict:
        if not self._manager:
            return {"connected": False}
        return {"connected": self._manager.is_connected(), **self._manager.protocol.day_night.status()}

    def audio_status(self) -> dict:
        if not self._manager:
            return {"connected": False, "active": None, "eventId": 0, "last": None}
        return {"connected": self._manager.is_connected(), **self._manager.audio.status()}

    def smart_status(self) -> dict:
        if not self._manager:
            return {"connected": False, "active": None, "eventId": 0, "last": None}
        return {"connected": self._manager.is_connected(), **self._manager.smart.status()}

    def motion_status(self) -> dict:
        if not self._manager:
            return {"connected": False, "active": False, "eventId": 0, "startedAtMs": None}
        return {"connected": self._manager.is_connected(), **self._manager.motion.status()}

    def status(self) -> WssServiceStatus:
        running = bool(self._manager and self._manager.is_alive())
        token_present = bool(self.settings.get("mgmt.token"))
        host = self.settings.get("mgmt.connectionHost")
        return WssServiceStatus(running=running, token_present=token_present, host=host)
