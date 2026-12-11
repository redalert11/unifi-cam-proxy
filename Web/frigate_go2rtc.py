"""go2rtc managed by Frigate (Bridge image built on Frigate's image, docs/roadmap.md Phase 1).

Frigate generates go2rtc's config at go2rtc start from the `go2rtc:` section of its own config
(/usr/local/go2rtc/create_config.py -> /dev/shm/go2rtc.yaml). In this mode the Bridge:
  - keeps the user's stream list in its own go2rtc config file (same GUI as before),
  - merges those streams plus the simulation streams into Frigate's config `go2rtc.streams`
    (everything else in Frigate's config is preserved),
  - restarts Frigate's go2rtc service through s6 so the new streams are loaded,
  - never stops Frigate's go2rtc (Frigate needs it too).

Same interface as Go2RTCManager, so Web/app.py can use either.
"""
from __future__ import annotations

import os
import subprocess
import threading
from collections import deque
from pathlib import Path
from typing import Dict, List, Optional

import yaml

from Web.go2rtc_manager import Go2RTCManager, Go2RTCStatus

FRIGATE_CONFIG = Path(os.environ.get("FRIGATE_CONFIG_FILE", "/config/config.yml"))
S6_GO2RTC_SERVICE = os.environ.get("FRIGATE_GO2RTC_SERVICE", "/run/service/go2rtc")
FRIGATE_GO2RTC_LOG = Path(os.environ.get("FRIGATE_GO2RTC_LOG", "/dev/shm/logs/go2rtc/current"))
# One lock for every writer of Frigate's config file (go2rtc streams here, cameras in Web/frigate_bridge.py).
CONFIG_LOCK = threading.RLock()


def _load_yaml(path: Path) -> Dict:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else None
    except Exception:
        data = None
    return data if isinstance(data, dict) else {}


def merged_streams(user_config: Path, extra_configs: List[Path]) -> Dict:
    """Streams from the user's go2rtc config plus the simulation configs (user wins on clashes)."""
    streams: Dict = {}
    for path in extra_configs:
        streams.update((_load_yaml(path).get("streams") or {}))
    streams.update((_load_yaml(user_config).get("streams") or {}))
    return streams


def _escape_braces(value):
    """Frigate formats go2rtc sources with its own {VARIABLES}; literal braces must be doubled
    (e.g. exec sources' {output} -> {{output}}), or go2rtc fails: "Invalid substitution found"."""
    if isinstance(value, str):
        return value.replace("{", "{{").replace("}", "}}")
    if isinstance(value, list):
        return [_escape_braces(v) for v in value]
    return value


def apply_streams_to_frigate_config(frigate_config: Dict, streams: Dict) -> Dict:
    """Frigate config with go2rtc.streams replaced; every other key kept."""
    cfg = dict(frigate_config or {})
    go2rtc = dict(cfg.get("go2rtc") or {})
    go2rtc["streams"] = {name: _escape_braces(src) for name, src in streams.items()}
    cfg["go2rtc"] = go2rtc
    cfg.setdefault("cameras", {})
    # Frigate refuses to start without an mqtt section. Until the Bridge's event translator
    # (roadmap Phase 2) brings its own broker, run Frigate with MQTT off.
    cfg.setdefault("mqtt", {"enabled": False})
    return cfg


class FrigateGo2RTCManager(Go2RTCManager):
    def __init__(self, frigate_config: Path = FRIGATE_CONFIG, s6_service: str = S6_GO2RTC_SERVICE, **kwargs):
        super().__init__(**kwargs)
        self.frigate_config = Path(frigate_config)
        self.s6_service = s6_service
        self.log_path = FRIGATE_GO2RTC_LOG
        self._sync_lock = CONFIG_LOCK

    # --- Frigate config sync -------------------------------------------------
    def sync_to_frigate(self) -> bool:
        """Write the merged streams into Frigate's config. True if it changed."""
        with self._sync_lock:
            current = _load_yaml(self.frigate_config)
            streams = merged_streams(self.config_path, self.extra_config_paths)
            new = apply_streams_to_frigate_config(current, streams)
            if new == current:
                return False
            self.frigate_config.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.frigate_config.with_suffix(".tmp")
            tmp.write_text(yaml.safe_dump(new, sort_keys=False), encoding="utf-8")
            os.replace(tmp, self.frigate_config)
            return True

    def _restart_frigate_go2rtc(self) -> bool:
        try:
            subprocess.run(["s6-svc", "-r", self.s6_service], check=True, timeout=10, capture_output=True)
            return True
        except Exception:
            return False

    # --- Go2RTCManager interface ---------------------------------------------
    def status(self) -> Go2RTCStatus:
        total, online = self._fetch_stream_counts()
        running = total is not None
        return Go2RTCStatus(
            running=running,
            pid=None,
            started_at=None,
            last_exit=None,
            binary_path="frigate:go2rtc",
            config_path=str(self.config_path),
            config_exists=self.config_path.is_file(),
            streams_total=total,
            streams_online=online,
            log_to_disk=True,
            message="running (Frigate)" if running else "Frigate go2rtc not reachable",
        )

    def start(self) -> Go2RTCStatus:
        if self.sync_to_frigate():
            self._restart_frigate_go2rtc()
        return self.status()

    def reload(self) -> Go2RTCStatus:
        self.sync_to_frigate()
        self._restart_frigate_go2rtc()
        return self.status()

    def stop(self, timeout: float = 5.0) -> Go2RTCStatus:
        # Frigate uses this go2rtc as well; the Bridge never stops it.
        return self.status()

    def write_config(self, content: str):
        super().write_config(content)
        self.sync_to_frigate()

    def is_file_logging_active(self) -> bool:
        return True

    def set_log_to_disk(self, enabled: bool):
        self.log_to_disk = True

    def read_log_tail(self, max_lines: int = 200) -> Optional[list[str]]:
        if max_lines <= 0:
            return []
        if not self.log_path.exists():
            return None
        lines: deque = deque(maxlen=max_lines)
        with self.log_path.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                lines.append(line.rstrip("\n"))
        return list(lines)
