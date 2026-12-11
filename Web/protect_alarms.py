"""ESPHome -> UniFi Protect Alarm Manager webhooks (feasibility path C, docs/protect-alarm-webhooks.md).

When an ESPHome entity changes and one of its rules matches (Unifi/esphome_alarm_rules.py), the Bridge
calls Protect's integration API

    POST https://<console>/proxy/protect/integration/v1/alarm-manager/webhook/<Trigger ID>
    X-API-KEY: <integration API key>

and Protect runs every Alarm Manager alarm whose "Webhook" trigger has that Trigger ID (204 = accepted).
No sensor device appears in Protect; the alarms do the notifying, sirens, recordings, ...

- Settings (console URL, API key, TLS check) and rules live in Web/data/protect_alarms.json (on /data
  in Docker), mode 600. The API never returns the key and nothing logs it.
- Sending runs on its own asyncio thread (WebhookSender): timeouts, retries with backoff on network
  errors / 5xx / 429, a bounded queue. The ESPHome loop only enqueues.
- The last sends (time, entity, webhook ID, HTTP status) are kept in memory for the Sensors tab.
- API: GET /api/esphome/alarms, PUT /api/esphome/alarms/settings, POST /api/esphome/alarms/rules,
  PUT|DELETE /api/esphome/alarms/rules/{id}, POST /api/esphome/alarms/rules/{id}/test.
"""
from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import itertools
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Body, HTTPException

from Unifi.esphome_alarm_rules import COOLDOWN, FIRE, describe, evaluate, normalise_rule, rule_kind
from Web.loop_thread import close_loop

log = logging.getLogger("protect_alarms")

ALARMS_FILE = Path(__file__).resolve().parent / "data" / "protect_alarms.json"
# Integration API base on UniFi OS: the address Alarm Manager shows as a webhook trigger's "Trigger Link".
WEBHOOK_PATH = "/proxy/protect/integration/v1/alarm-manager/webhook/"
API_KEY_HEADER = "X-API-KEY"
TIMEOUT_S = 5.0
ATTEMPTS = 3
BACKOFF_S = (1.0, 3.0)
MAX_PENDING = 50
HISTORY = 50
STOPPED = {"ok": False, "http": None, "attempts": 0, "error": "stopped before it was sent", "ms": 0}


# ---------- settings helpers ----------
def normalise_console_url(url: str) -> str:
    """'192.0.2.1' / 'https://unifi.local/' -> 'https://192.0.2.1'. Empty stays empty."""
    url = (url or "").strip()
    if not url:
        return ""
    if "://" not in url:
        url = "https://" + url
    p = urlsplit(url)
    try:
        p.port
    except ValueError:
        raise ValueError("console URL has a bad port") from None
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password or p.query or p.fragment:
        raise ValueError("console URL: enter the console address, e.g. https://192.0.2.1")
    if p.path not in ("", "/"):
        raise ValueError("console URL: enter only the console address (no path), e.g. https://192.0.2.1")
    return f"{p.scheme}://{p.netloc}"


def webhook_url(console_url: str, webhook_id: str) -> str:
    return console_url.rstrip("/") + WEBHOOK_PATH + quote(webhook_id, safe="")


def valid_api_key(key: str) -> bool:
    return bool(key) and 8 <= len(key) <= 512 and key.isprintable() and not any(c.isspace() for c in key)


def _hint(status: int, body: str) -> str:
    """Short, key-free error text for a non-2xx answer."""
    detail = ""
    try:
        data = json.loads(body)
        if isinstance(data, dict):
            detail = str(data.get("error") or data.get("message") or data.get("name") or "")
    except ValueError:
        pass
    detail = detail.strip().splitlines()[0][:160] if detail.strip() else ""
    base = {
        400: "Protect refused the request",
        401: "API key rejected",
        403: "the API key's user may not trigger alarms (needs Protect write access)",
        404: "not found: check the console URL",
        429: "rate limited",
    }.get(status, "server error" if status >= 500 else f"HTTP {status}")
    return f"{base}: {detail}" if detail else base


class SettingsStore:
    """console_url, api_key, verify_tls and the rules, in one JSON file with mode 600 (atomic writes)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def load(self) -> Dict[str, Any]:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            log.error("Cannot read %s", self.path)
            return {}

    def save(self, data: Dict[str, Any]) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(data, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            finally:
                if tmp.exists():
                    tmp.unlink()


# ---------- sender ----------
class WebhookSender:
    """POSTs webhooks from its own asyncio thread. `send` is the coroutine (used directly by tests),
    `submit` the thread-safe, non-blocking entry point."""

    def __init__(self, timeout: float = TIMEOUT_S, attempts: int = ATTEMPTS, backoff=BACKOFF_S,
                 max_pending: int = MAX_PENDING):
        self.timeout = float(timeout)
        self.attempts = max(1, int(attempts))
        self.backoff = tuple(backoff) or (1.0,)
        self.max_pending = max_pending
        self._pending = 0
        self._plock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._session = None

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

        self._thread = threading.Thread(target=run, daemon=True, name="protect-alarms")
        self._thread.start()
        ready.wait(5)

    def stop(self) -> None:
        """Drop the queued sends, close the connections and end the thread. start() works again afterwards."""
        loop = self._loop
        if loop is None:
            return

        async def close() -> None:
            sends = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            for task in sends:
                task.cancel()
            await asyncio.gather(*sends, return_exceptions=True)
            if self._session is not None:
                await self._session.close()
                self._session = None

        try:
            asyncio.run_coroutine_threadsafe(close(), loop).result(5)
        except Exception:  # noqa: BLE001
            pass
        self._loop = None
        loop.call_soon_threadsafe(loop.stop)
        if self._thread:
            self._thread.join(5)
            if self._thread.is_alive():
                log.warning("Protect alarm sender thread is still closing")
        self._thread = None
        with self._plock:
            self._pending = 0

    @property
    def pending(self) -> int:
        return self._pending

    # ----- sending -----
    async def _get_session(self):
        import aiohttp  # imported here so a missing package can't break Web.app

        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def send(self, url: str, api_key: str, verify_tls: bool = False) -> Dict[str, Any]:
        """One webhook call with retries. Returns {ok, http, attempts, error, ms}; never raises."""
        import aiohttp

        started = time.monotonic()
        session = await self._get_session()
        status: Optional[int] = None
        error = ""
        attempts = 0
        for attempt in range(self.attempts):
            attempts += 1
            status, error = None, ""
            try:
                async with session.post(url, headers={API_KEY_HEADER: api_key, "Accept": "application/json"},
                                        ssl=None if verify_tls else False, allow_redirects=False,
                                        timeout=aiohttp.ClientTimeout(total=self.timeout)) as resp:
                    status = resp.status
                    body = (await resp.content.read(4096)).decode("utf-8", "replace")
                    if not 200 <= status < 300:
                        error = _hint(status, body)
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                error = f"timed out after {self.timeout:g} s"
            except aiohttp.ClientSSLError:
                error = "TLS certificate not trusted (untick 'verify TLS' for the console's self-signed certificate)"
            except aiohttp.ClientConnectorError as exc:
                errno = getattr(exc.os_error, "errno", None)
                error = f"cannot connect to {exc.host}:{exc.port}" + (f" ({os.strerror(errno)})" if errno else "")
            except aiohttp.ClientError as exc:
                error = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:200] or type(exc).__name__
            except Exception as exc:  # noqa: BLE001 - reported in the history, never raised into the loop
                error = f"{type(exc).__name__}: {exc}"[:200]
            if api_key and api_key in error:
                error = error.replace(api_key, "***")
            if status is not None and 200 <= status < 300:
                break
            retry = status is None or status >= 500 or status == 429
            if not retry or attempt == self.attempts - 1:
                break
            await asyncio.sleep(self.backoff[min(attempt, len(self.backoff) - 1)])
        ok = status is not None and 200 <= status < 300
        return {"ok": ok, "http": status, "attempts": attempts, "error": "" if ok else error,
                "ms": int((time.monotonic() - started) * 1000)}

    def submit(self, url: str, api_key: str, verify_tls: bool, done: Callable[[Dict[str, Any]], None]) -> bool:
        """Queue one send from any thread; `done(result)` runs on the sender thread. False when the
        sender isn't running or too many sends are pending (the caller records it as dropped)."""
        loop = self._loop
        if loop is None or not loop.is_running():
            return False
        with self._plock:
            if self._pending >= self.max_pending:
                return False
            self._pending += 1

        async def job() -> None:
            try:
                result = await self.send(url, api_key, verify_tls)
            except asyncio.CancelledError:  # stop(): record it instead of leaving "sending"
                result = dict(STOPPED)
            finally:
                with self._plock:
                    self._pending -= 1
            try:
                done(result)
            except Exception:  # noqa: BLE001
                log.exception("webhook result handler")

        loop.call_soon_threadsafe(lambda: loop.create_task(job()))
        return True

    def send_blocking(self, url: str, api_key: str, verify_tls: bool) -> Dict[str, Any]:
        """For the GUI's 'Send test' (runs on the sender thread, waits for the result)."""
        loop = self._loop
        if loop is None or not loop.is_running():
            return {"ok": False, "http": None, "attempts": 0, "error": "sender not running", "ms": 0}
        wait = self.attempts * (self.timeout + max(self.backoff)) + 5
        try:
            return asyncio.run_coroutine_threadsafe(self.send(url, api_key, verify_tls), loop).result(wait)
        except concurrent.futures.CancelledError:
            return dict(STOPPED)


# ---------- rules + history ----------
def entity_ref(ent: Dict[str, Any]) -> str:
    """Stable id of an entity within its device: the ESPHome object_id (key hash as fallback)."""
    return ent.get("object_id") or f"key:{ent.get('key')}"


class ProtectAlarms:
    """Rules, settings, per-rule state and the recent sends. Thread-safe; `on_state` is called from the
    ESPHome thread and only evaluates and enqueues."""

    def __init__(self, path: Path = ALARMS_FILE, sender: Optional[WebhookSender] = None,
                 clock: Callable[[], float] = time.time, history: int = HISTORY):
        self.store = SettingsStore(path)
        self.sender = sender or WebhookSender()
        self.clock = clock
        self._lock = threading.RLock()
        data = self.store.load()
        self._settings = {"console_url": str(data.get("console_url") or ""), "api_key": str(data.get("api_key") or ""),
                          "verify_tls": bool(data.get("verify_tls", False))}
        self._rules: List[Dict[str, Any]] = [r for r in data.get("rules") or [] if isinstance(r, dict) and r.get("id")]
        self._state: Dict[str, Dict[str, Any]] = {}
        self._history: collections.deque = collections.deque(maxlen=history)
        self._seq = itertools.count(1)

    def start(self) -> None:
        self.sender.start()

    def stop(self) -> None:
        self.sender.stop()
        with self._lock:
            self._state.clear()  # cooldowns and armed thresholds: a later start() is a fresh one

    def _save(self) -> None:
        self.store.save({**self._settings, "rules": self._rules})

    # ----- settings -----
    def public_settings(self) -> Dict[str, Any]:
        with self._lock:
            s = self._settings
            return {"console_url": s["console_url"], "verify_tls": s["verify_tls"], "key_set": bool(s["api_key"]),
                    "webhook_base": (s["console_url"] + WEBHOOK_PATH) if s["console_url"] else ""}

    def set_settings(self, console_url: Optional[str] = None, api_key: Optional[str] = None,
                     verify_tls: Optional[bool] = None, clear_key: bool = False) -> Dict[str, Any]:
        new = {}
        if console_url is not None:
            new["console_url"] = normalise_console_url(console_url)
        if clear_key:
            new["api_key"] = ""
        elif api_key:  # empty = keep the stored key (the GUI never has it)
            api_key = api_key.strip()
            if not valid_api_key(api_key):
                raise ValueError("API key: paste the key Protect showed when you created it (no spaces)")
            new["api_key"] = api_key
        if verify_tls is not None:
            new["verify_tls"] = bool(verify_tls)
        with self._lock:
            self._settings.update(new)
            self._save()
        return self.public_settings()

    # ----- rules -----
    def rules(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(r, condition=describe(r, r.get("unit", ""))) for r in self._rules]

    def add_rule(self, device: Dict[str, Any], ent: Dict[str, Any], raw: Dict[str, Any]) -> Dict[str, Any]:
        kind = rule_kind(ent.get("kind", ""))
        rule = normalise_rule(raw, kind or "")
        rule.update({"id": secrets.token_hex(4), "device_id": device["id"], "device_name": device.get("name", ""),
                     "entity": entity_ref(ent), "entity_name": ent.get("name", ""), "entity_kind": ent.get("kind", ""),
                     "unit": ent.get("unit", "") or "", "created_at": int(self.clock())})
        with self._lock:
            self._rules.append(rule)
            self._save()
        return dict(rule, condition=describe(rule, rule["unit"]))

    def update_rule(self, rule_id: str, raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self._lock:
            old = next((r for r in self._rules if r["id"] == rule_id), None)
            if old is None:
                return None
            merged = {k: v for k, v in old.items() if k not in ("event_types", "threshold", "hysteresis")}
            merged.update(normalise_rule({**old, **raw}, old["kind"]))
            self._rules[self._rules.index(old)] = merged
            self._state.pop(rule_id, None)  # new condition: start from a fresh baseline
            self._save()
            return dict(merged, condition=describe(merged, merged.get("unit", "")))

    def delete_rule(self, rule_id: str) -> bool:
        with self._lock:
            n = len(self._rules)
            self._rules = [r for r in self._rules if r["id"] != rule_id]
            self._state.pop(rule_id, None)
            if len(self._rules) == n:
                return False
            self._save()
            return True

    def on_device_removed(self, device_id: str) -> None:
        with self._lock:
            gone = [r["id"] for r in self._rules if r.get("device_id") == device_id]
            if gone:
                self._rules = [r for r in self._rules if r["id"] not in gone]
                for rid in gone:
                    self._state.pop(rid, None)
                self._save()

    # ----- evaluation (ESPHome thread) -----
    def on_state(self, device_id: str, device_name: str, ent: Dict[str, Any], prev: Any, now: float) -> None:
        """An entity changed: evaluate its rules and queue the webhooks. Never blocks, never raises."""
        try:
            ref, value = entity_ref(ent), ent.get("value")
            jobs = []
            with self._lock:
                for rule in self._rules:
                    if rule.get("device_id") != device_id or rule.get("entity") != ref:
                        continue
                    decision = evaluate(rule, self._state.setdefault(rule["id"], {}), prev, value, now)
                    if decision is None:
                        continue
                    entry = self._entry(rule, device_name or rule.get("device_name", ""), ent.get("name") or rule.get("entity_name", ""),
                                        value, now, "rule")
                    if decision == COOLDOWN:
                        entry.update(status="cooldown", error=f"fired less than {rule['cooldown_s']:g} s ago")
                    else:
                        jobs.append((rule, entry))
            for rule, entry in jobs:
                self._dispatch(rule, entry)
        except Exception:  # noqa: BLE001 - a rule bug must not take the ESPHome loop down
            log.exception("Protect alarm rules")

    def _entry(self, rule: Dict[str, Any], device: str, entity: str, value: Any, now: float, trigger: str) -> Dict[str, Any]:
        entry = {"seq": next(self._seq), "time": now, "device": device, "entity": entity, "rule_id": rule["id"],
                 "webhook_id": rule["webhook_id"], "condition": describe(rule, rule.get("unit", "")), "value": value,
                 "trigger": trigger, "status": "sending", "http": None, "attempts": 0, "error": "", "ms": None}
        self._history.appendleft(entry)
        return entry

    def _target(self) -> Optional[tuple]:
        s = self._settings
        if not s["console_url"] or not s["api_key"]:
            return None
        return s["console_url"], s["api_key"], s["verify_tls"]

    def _finish(self, entry: Dict[str, Any], result: Dict[str, Any]) -> None:
        with self._lock:
            entry.update(status="sent" if result["ok"] else "failed", http=result["http"], attempts=result["attempts"],
                         error=result["error"], ms=result["ms"])
        log.info("Protect alarm webhook %s (%s %s): %s%s", entry["webhook_id"], entry["entity"], entry["condition"],
                 result["http"] or "no answer", f" ({result['error']})" if result["error"] else "")

    def _dispatch(self, rule: Dict[str, Any], entry: Dict[str, Any]) -> None:
        with self._lock:
            target = self._target()
        if target is None:
            with self._lock:
                entry.update(status="not sent", error="set the Protect console URL and API key first")
            return
        console, key, verify = target
        if not self.sender.submit(webhook_url(console, rule["webhook_id"]), key, verify, lambda r: self._finish(entry, r)):
            with self._lock:
                entry.update(status="dropped", error="sender busy or not running")

    def test_rule(self, rule_id: str) -> Optional[Dict[str, Any]]:
        """Send a rule's webhook now (GUI 'Send test'), ignoring condition and cooldown."""
        with self._lock:
            rule = next((r for r in self._rules if r["id"] == rule_id), None)
            if rule is None:
                return None
            entry = self._entry(rule, rule.get("device_name", ""), rule.get("entity_name", ""), None, self.clock(), "test")
            target = self._target()
            if target is None:
                entry.update(status="not sent", error="set the Protect console URL and API key first")
                return dict(entry)
        console, key, verify = target
        result = self.sender.send_blocking(webhook_url(console, rule["webhook_id"]), key, verify)
        self._finish(entry, result)
        with self._lock:
            return dict(entry)

    def history(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(e) for e in self._history]

    def snapshot(self) -> Dict[str, Any]:
        return {"settings": self.public_settings(), "rules": self.rules(), "history": self.history(),
                "pending": self.sender.pending, "running": bool(self.sender._loop and self.sender._loop.is_running())}


# ---------- API ----------
def build_router(alarms: Optional[ProtectAlarms], esphome=None) -> APIRouter:
    router = APIRouter()

    def need() -> ProtectAlarms:
        if alarms is None:
            raise HTTPException(status_code=503, detail="Protect alarm webhooks are not available")
        return alarms

    @router.get("/api/esphome/alarms")
    def alarms_get():
        if alarms is None:
            return {"settings": {}, "rules": [], "history": [], "error": "Protect alarm webhooks are not available"}
        return alarms.snapshot()

    @router.put("/api/esphome/alarms/settings")
    def alarms_settings(body: Dict[str, Any] = Body(...)):
        a = need()
        try:
            return a.set_settings(console_url=body.get("console_url"), api_key=body.get("api_key") or None,
                                  verify_tls=body.get("verify_tls"), clear_key=bool(body.get("clear_key")))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/api/esphome/alarms/rules")
    def alarms_add(body: Dict[str, Any] = Body(...)):
        a = need()
        if esphome is None:
            raise HTTPException(status_code=503, detail="ESPHome support is not available")
        dev_id, ref = str(body.get("device_id") or ""), str(body.get("entity") or "")
        try:
            dev = esphome.device_snapshot(dev_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="no such ESPHome device")
        ent = next((e for e in dev.get("entities", []) if entity_ref(e) == ref), None)
        if ent is None:
            raise HTTPException(status_code=404, detail="no such entity (is the device connected?)")
        try:
            return a.add_rule(dev, ent, body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.put("/api/esphome/alarms/rules/{rule_id}")
    def alarms_update(rule_id: str, body: Dict[str, Any] = Body(...)):
        try:
            rule = need().update_rule(rule_id, body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if rule is None:
            raise HTTPException(status_code=404, detail="no such rule")
        return rule

    @router.delete("/api/esphome/alarms/rules/{rule_id}")
    def alarms_delete(rule_id: str):
        if not need().delete_rule(rule_id):
            raise HTTPException(status_code=404, detail="no such rule")
        return {"removed": rule_id}

    @router.post("/api/esphome/alarms/rules/{rule_id}/test")
    def alarms_test(rule_id: str):
        entry = need().test_rule(rule_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="no such rule")
        return entry

    return router
