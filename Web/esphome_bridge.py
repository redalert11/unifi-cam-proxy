"""ESPHome devices for the Bridge's Sensors tab (groundwork for Protect sensors).

The Bridge connects to ESPHome devices over ESPHome's native API (aioesphomeapi; no MQTT, no Home
Assistant: docs/roadmap.md), keeps the latest state of every entity and maps it onto the Protect
sensor reading it stands for (Unifi/esphome_map.py, docs/sensors-feasibility.md section 7). State
changes go to listeners: Web/protect_alarms.py turns them into Protect Alarm Manager webhooks.

- Devices (host, port, encryption key) live in Web/data/esphome_devices.json (on /data in Docker),
  written with mode 600. The API never returns a key.
- One asyncio thread runs a connect / subscribe / reconnect loop per device.
- API: GET /api/esphome, POST /api/esphome/devices (connects once to validate), DELETE
  /api/esphome/devices/{id}.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException

from Unifi.esphome_map import (entity_kind, map_entity, readings, state_value, unmapped_reason, valid_host,
                               valid_key)
from Web.loop_thread import close_loop

log = logging.getLogger("esphome_bridge")

DEFAULT_PORT = 6053
CONNECT_TIMEOUT = 10.0
BACKOFF = (2.0, 5.0, 10.0, 30.0, 60.0)
BUTTON_FRESH_S = 5.0
DEVICES_FILE = Path(__file__).resolve().parent / "data" / "esphome_devices.json"

_ERRORS = {
    "InvalidEncryptionKeyAPIError": "wrong encryption key",
    "EncryptionErrorAPIError": "wrong encryption key",
    "RequiresEncryptionAPIError": "the device expects an encryption key",
    "EncryptionPlaintextAPIError": "the device has no API encryption; set `api: encryption: key:` on it",
    "InvalidAuthAPIError": "the device refused the login",
    "TimeoutAPIError": "timed out",
    "ResolveAPIError": "host name not found",
    "ResolveTimeoutAPIError": "host name not found",
}


def describe_error(exc: BaseException) -> str:
    """Short, key-free text for the GUI."""
    for cls in type(exc).__mro__:
        if cls.__name__ in _ERRORS:
            return _ERRORS[cls.__name__]
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "timed out"
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    errno = re.search(r"\[Errno (\d+)\]", str(exc))
    if errno:  # aioesphomeapi wraps socket errors (SocketAPIError: ... [Errno 113] ...)
        return os.strerror(int(errno.group(1)))
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    return f"{type(exc).__name__}: {text}"[:200] if text else type(exc).__name__


# ---------- storage ----------
class DeviceStore:
    """The configured devices, with their keys. File mode 600; atomic writes."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def load(self) -> List[Dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            log.exception("Cannot read %s", self.path)
            return []
        return [d for d in data.get("devices", []) if isinstance(d, dict) and d.get("id")]

    def save(self, devices: List[Dict[str, Any]]) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump({"devices": devices}, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            finally:
                if tmp.exists():
                    tmp.unlink()


# ---------- live state ----------
class DeviceLive:
    """What the Bridge knows about one device right now (guarded by the bridge lock)."""

    def __init__(self) -> None:
        self.state = "connecting"
        self.last_error = ""
        self.connected_since: Optional[float] = None
        self.info: Dict[str, Any] = {}
        self.entities: Dict[int, Dict[str, Any]] = {}

    def set_entities(self, infos: List[Any]) -> None:
        old = self.entities
        self.entities = {}
        for info in infos:
            kind = entity_kind(info)
            dc = getattr(info, "device_class", "") or ""
            mapping = map_entity(kind, dc, getattr(info, "event_types", ()) or ())
            prev = old.get(info.key, {})
            self.entities[info.key] = {
                "key": info.key,
                "object_id": getattr(info, "object_id", ""),
                "name": getattr(info, "name", "") or getattr(info, "object_id", ""),
                "kind": kind,
                "device_class": dc,
                "unit": getattr(info, "unit_of_measurement", "") or "",
                "decimals": getattr(info, "accuracy_decimals", None) if kind == "sensor" else None,
                "mapping": mapping,
                "unmapped": None if mapping else unmapped_reason(kind, dc),
                "value": prev.get("value"),
                "updated_at": prev.get("updated_at"),
            }

    def apply_state(self, st: Any, now: float) -> bool:
        ent = self.entities.get(getattr(st, "key", None))
        if ent is None:
            return False
        value = state_value(ent["kind"], st)
        if isinstance(value, float) and ent.get("decimals") is not None:
            value = round(value, max(0, int(ent["decimals"])))  # float32 noise: 21.12000274 -> 21.12
        ent["value"] = value
        ent["updated_at"] = now
        return True

    def snapshot(self, now: float) -> Dict[str, Any]:
        ents = []
        for e in sorted(self.entities.values(), key=lambda e: (e["mapping"] is None, e["name"].lower())):
            e = dict(e)
            e["fresh"] = e["kind"] != "event" or (e["updated_at"] is not None and now - e["updated_at"] <= BUTTON_FRESH_S)
            ents.append(e)
        return {
            "state": self.state,
            "last_error": self.last_error,
            "connected_since": self.connected_since,
            "info": dict(self.info),
            "entities": ents,
            "readings": readings(ents),
            "mapped": sum(1 for e in ents if e["mapping"]),
            "unmapped": sum(1 for e in ents if not e["mapping"]),
        }


def _default_client(dev: Dict[str, Any]):
    from aioesphomeapi import APIClient  # imported here so a missing package can't break Web.app

    return APIClient(dev["host"], int(dev.get("port") or DEFAULT_PORT), None, noise_psk=dev["key"],
                     client_info="UniFi Bridge")


def _device_info(info: Any) -> Dict[str, Any]:
    return {k: getattr(info, k, "") for k in ("name", "friendly_name", "mac_address", "model", "manufacturer",
                                               "esphome_version", "project_name", "project_version")}


class EsphomeBridge:
    """Connects to every configured ESPHome device from one background asyncio thread."""

    def __init__(self, path: Path = DEVICES_FILE, client_factory: Callable[[Dict[str, Any]], Any] = _default_client,
                 connect_timeout: float = CONNECT_TIMEOUT, backoff=BACKOFF, clock: Callable[[], float] = time.time):
        self.store = DeviceStore(path)
        self.client_factory = client_factory
        self.connect_timeout = connect_timeout
        self.backoff = tuple(backoff)
        self.clock = clock
        self._lock = threading.RLock()
        self._devices: Dict[str, Dict[str, Any]] = {d["id"]: d for d in self.store.load()}
        self._live: Dict[str, DeviceLive] = {i: DeviceLive() for i in self._devices}
        self._tasks: Dict[str, asyncio.Task] = {}
        self._probes: set = set()  # add-device checks in flight on the ESPHome loop
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._state_listeners: List[Callable[..., None]] = []
        self._remove_listeners: List[Callable[[str], None]] = []

    def add_listener(self, on_state: Optional[Callable[..., None]] = None,
                     on_remove: Optional[Callable[[str], None]] = None) -> None:
        """`on_state(device_id, device_name, entity, prev_value, now)` after every state update (on the
        ESPHome thread: must not block); `on_remove(device_id)` when a device is removed."""
        if on_state:
            self._state_listeners.append(on_state)
        if on_remove:
            self._remove_listeners.append(on_remove)

    def _notify_state(self, dev: Dict[str, Any], ent: Dict[str, Any], prev: Any, now: float) -> None:
        for fn in list(self._state_listeners):
            try:
                fn(dev.get("id", ""), dev.get("name") or dev.get("host", ""), ent, prev, now)
            except Exception:  # noqa: BLE001 - a listener must not break the device loop
                log.exception("ESPHome state listener")

    # ----- lifecycle -----
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        ready = threading.Event()

        def run() -> None:
            loop = self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.call_soon(ready.set)
            loop.run_forever()
            close_loop(loop)

        self._thread = threading.Thread(target=run, daemon=True, name="esphome")
        self._thread.start()
        ready.wait(5)
        with self._lock:
            ids = list(self._devices)
        for dev_id in ids:
            self._call_soon(self._spawn, dev_id)

    def stop(self) -> None:
        """Disconnect every device and end the thread. start() works again afterwards."""
        loop = self._loop
        if loop is None:
            return

        async def cancel_all() -> None:
            tasks = list(self._tasks.values()) + list(self._probes)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        try:
            asyncio.run_coroutine_threadsafe(cancel_all(), loop).result(10)
        except Exception:
            log.exception("ESPHome stop")
        self._loop = None
        loop.call_soon_threadsafe(loop.stop)
        if self._thread:
            self._thread.join(5)
            if self._thread.is_alive():
                log.warning("ESPHome thread is still closing")
        self._thread = None
        self._tasks.clear()
        with self._lock:  # a later start() is a fresh one: no old values, so nothing fires from them
            self._live = {dev_id: DeviceLive() for dev_id in self._devices}

    def _call_soon(self, fn, *args) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(fn, *args)

    def _spawn(self, dev_id: str) -> None:
        if dev_id not in self._tasks:
            self._tasks[dev_id] = asyncio.get_running_loop().create_task(self._run(dev_id))

    def _cancel(self, dev_id: str) -> None:
        task = self._tasks.pop(dev_id, None)
        if task:
            task.cancel()

    # ----- per-device loop -----
    async def _run(self, dev_id: str) -> None:
        attempt = 0
        try:
            while True:
                with self._lock:
                    dev = dict(self._devices.get(dev_id) or {})
                    live = self._live.get(dev_id)
                if not dev or live is None:
                    return
                with self._lock:
                    live.state = "connecting"
                try:
                    if await self.session(dev, live):
                        attempt = 0
                    with self._lock:
                        live.state, live.last_error, live.connected_since = "disconnected", "connection closed", None
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - shown in the GUI, then retried
                    with self._lock:
                        live.state, live.last_error, live.connected_since = "error", describe_error(exc), None
                    log.info("ESPHome %s (%s): %s", dev.get("name") or dev_id, dev.get("host"), describe_error(exc))
                await asyncio.sleep(self.backoff[min(attempt, len(self.backoff) - 1)])
                attempt += 1
        finally:
            self._tasks.pop(dev_id, None)

    async def session(self, dev: Dict[str, Any], live: DeviceLive) -> bool:
        """One connection: connect, read the entities, follow state changes until the link drops.
        Returns True once it was connected (so the backoff restarts)."""
        client = self.client_factory(dev)
        stopped = asyncio.Event()

        async def on_stop(expected_disconnect: bool) -> None:
            stopped.set()

        try:
            await asyncio.wait_for(client.connect(on_stop=on_stop, login=True), self.connect_timeout)
            info = await asyncio.wait_for(client.device_info(), self.connect_timeout)
            entities, _services = await asyncio.wait_for(client.list_entities_services(), self.connect_timeout)
            with self._lock:
                live.info = _device_info(info)
                live.set_entities(entities)
                live.state, live.last_error, live.connected_since = "connected", "", self.clock()

            def on_state(st: Any) -> None:
                now = self.clock()
                with self._lock:
                    ent = live.entities.get(getattr(st, "key", None))
                    prev = ent.get("value") if ent else None
                    changed = live.apply_state(st, now)
                    ent = dict(ent) if changed and ent is not None else None
                if ent is not None and self._state_listeners:
                    self._notify_state(dev, ent, prev, now)

            client.subscribe_states(on_state)
            await stopped.wait()
            return True
        finally:
            try:
                await asyncio.wait_for(client.disconnect(), 3)
            except Exception:  # noqa: BLE001 - already gone
                pass

    async def probe(self, dev: Dict[str, Any]) -> Dict[str, Any]:
        """Connect once and read the device (used to validate an added device)."""
        client = self.client_factory(dev)
        task = asyncio.current_task()
        self._probes.add(task)
        try:
            await asyncio.wait_for(client.connect(login=True), self.connect_timeout)
            info = await asyncio.wait_for(client.device_info(), self.connect_timeout)
            entities, _ = await asyncio.wait_for(client.list_entities_services(), self.connect_timeout)
            return {"info": _device_info(info), "entities": len(entities)}
        finally:
            try:
                await asyncio.wait_for(client.disconnect(), 3)
            except Exception:  # noqa: BLE001
                pass
            self._probes.discard(task)

    def _run_coro(self, coro, timeout: float):
        if self._loop is not None and self._loop.is_running():
            return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)
        return asyncio.run(coro)

    # ----- API -----
    def add_device(self, host: str, key: str, port: int = DEFAULT_PORT, name: str = "") -> Dict[str, Any]:
        host, key, name = (host or "").strip(), (key or "").strip(), (name or "").strip()
        try:
            port = int(port or DEFAULT_PORT)
        except (TypeError, ValueError):
            raise ValueError("port must be a number")
        if not valid_host(host):
            raise ValueError("host must be an IP address or host name")
        if not 1 <= port <= 65535:
            raise ValueError("port must be 1-65535")
        if not valid_key(key):
            raise ValueError("encryption key must be the device's base64 API key (32 bytes)")
        with self._lock:
            if any(d["host"] == host and int(d.get("port", DEFAULT_PORT)) == port for d in self._devices.values()):
                raise ValueError(f"{host}:{port} is already added")
        dev = {"id": secrets.token_hex(4), "host": host, "port": port, "key": key, "name": name,
               "added_at": int(self.clock())}
        try:
            probed = self._run_coro(self.probe(dev), self.connect_timeout * 3 + 5)
        except concurrent.futures.CancelledError:
            raise ConnectionError(f"cannot connect to {host}:{port}: ESPHome was stopped") from None
        except Exception as exc:  # noqa: BLE001
            raise ConnectionError(f"cannot connect to {host}:{port}: {describe_error(exc)}") from None
        if not dev["name"]:
            dev["name"] = probed["info"].get("friendly_name") or probed["info"].get("name") or host
        with self._lock:
            self._devices[dev["id"]] = dev
            self._live[dev["id"]] = DeviceLive()
            self.store.save(list(self._devices.values()))
        self._call_soon(self._spawn, dev["id"])
        return self.device_snapshot(dev["id"])

    def remove_device(self, dev_id: str) -> bool:
        with self._lock:
            if dev_id not in self._devices:
                return False
            del self._devices[dev_id]
            self._live.pop(dev_id, None)
            self.store.save(list(self._devices.values()))
        self._call_soon(self._cancel, dev_id)
        for fn in list(self._remove_listeners):
            try:
                fn(dev_id)
            except Exception:  # noqa: BLE001
                log.exception("ESPHome remove listener")
        return True

    def device_snapshot(self, dev_id: str) -> Dict[str, Any]:
        with self._lock:
            dev = self._devices[dev_id]
            live = self._live.get(dev_id) or DeviceLive()
            return {"id": dev_id, "name": dev.get("name") or dev["host"], "host": dev["host"],
                    "port": int(dev.get("port", DEFAULT_PORT)), "encrypted": bool(dev.get("key")),
                    **live.snapshot(self.clock())}

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            ids = list(self._devices)
        return {"running": bool(self._loop and self._loop.is_running()),
                "devices": [self.device_snapshot(i) for i in ids]}


def build_router(bridge: Optional[EsphomeBridge]) -> APIRouter:
    router = APIRouter()

    def need() -> EsphomeBridge:
        if bridge is None:
            raise HTTPException(status_code=503, detail="ESPHome support is not available")
        return bridge

    @router.get("/api/esphome")
    def esphome_list():
        if bridge is None:
            return {"running": False, "devices": [], "error": "ESPHome support is not available"}
        return bridge.snapshot()

    @router.post("/api/esphome/devices")
    def esphome_add(body: Dict[str, Any] = Body(...)):
        b = need()
        try:
            return b.add_device(body.get("host", ""), body.get("key", ""), body.get("port") or DEFAULT_PORT,
                                body.get("name", ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except ConnectionError as exc:
            raise HTTPException(status_code=502, detail=str(exc))

    @router.delete("/api/esphome/devices/{dev_id}")
    def esphome_remove(dev_id: str):
        if not need().remove_device(dev_id):
            raise HTTPException(status_code=404, detail="no such device")
        return {"removed": dev_id}

    return router
