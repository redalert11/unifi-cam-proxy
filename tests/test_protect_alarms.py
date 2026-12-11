"""ESPHome -> Protect Alarm Manager webhooks: rule evaluation (Unifi/esphome_alarm_rules.py), the sender,
settings and the manager (Web/protect_alarms.py), against a fake Protect integration API on localhost."""
import asyncio
import json
import logging
import os
import stat
import threading
import time

import pytest
from aiohttp import web
from aioesphomeapi import BinarySensorState, Event, SensorState
from fastapi import HTTPException

from Unifi.esphome_alarm_rules import COOLDOWN, FIRE, describe, evaluate, normalise_rule, rule_kind
from Web.esphome_bridge import EsphomeBridge
from Web.protect_alarms import (WEBHOOK_PATH, ProtectAlarms, SettingsStore, WebhookSender, build_router, entity_ref,
                                normalise_console_url, webhook_url)

from test_esphome import KEY, FakeClient, _endpoint, wait_for

API_KEY = "test-api-key-0123456789"  # test-only


# ---------- pure rules ----------
def run(rule, values, start=None, times=None):
    """Feed a value sequence through one rule; returns the decisions (None/FIRE/COOLDOWN)."""
    state, prev, out = {}, start, []
    for i, v in enumerate(values):
        out.append(evaluate(rule, state, prev, v, times[i] if times else i * 100.0))
        prev = v
    return out


def test_binary_modes():
    on = normalise_rule({"webhook_id": "door-open"}, "binary")
    assert on["mode"] == "on" and on["cooldown_s"] == 30.0 and on["enabled"]
    seq = [False, True, True, False, True]
    assert run(on, seq) == [None, FIRE, None, None, FIRE]
    off = normalise_rule({"webhook_id": "door-closed", "mode": "off"}, "binary")
    assert run(off, seq) == [None, None, None, FIRE, None]
    both = normalise_rule({"webhook_id": "door", "mode": "both"}, "binary")
    assert run(both, seq) == [None, FIRE, None, FIRE, FIRE]


def test_binary_first_value_and_missing_state_never_fire():
    rule = normalise_rule({"webhook_id": "x", "mode": "both"}, "binary")
    assert run(rule, [True]) == [None]  # Bridge start with the door already open
    assert run(rule, [None, True, None, False]) == [None, None, None, None]  # unknown -> known is not a change
    assert run(rule, [True], start=False) == [FIRE]  # change seen across a reconnect


def test_event_types():
    any_ev = normalise_rule({"webhook_id": "btn"}, "event")
    assert any_ev["event_types"] == [] and run(any_ev, ["press", "press", "long_press"]) == [FIRE, FIRE, FIRE]
    dbl = normalise_rule({"webhook_id": "btn2", "event_types": "double_press, long_press"}, "event")
    assert dbl["event_types"] == ["double_press", "long_press"]
    assert run(dbl, ["press", "double_press", "long_press", None]) == [None, FIRE, FIRE, None]


def test_numeric_above_with_hysteresis():
    rule = normalise_rule({"webhook_id": "hot", "mode": "above", "threshold": 30, "hysteresis": 1}, "numeric")
    #        start  up     still  dip    rearm  up again
    vals = [21.0, 30.0, 31.0, 29.5, 28.9, 30.2]
    assert run(rule, vals) == [None, FIRE, None, None, None, FIRE]
    # jitter around the threshold without hysteresis would fire on each crossing
    bare = normalise_rule({"webhook_id": "hot", "threshold": 30, "cooldown_s": 0}, "numeric")
    assert run(bare, [29.9, 30.0, 29.9, 30.0]) == [None, FIRE, None, FIRE]
    held = normalise_rule({"webhook_id": "hot", "threshold": 30, "hysteresis": 0.5, "cooldown_s": 0}, "numeric")
    assert run(held, [29.9, 30.0, 29.9, 30.0, 29.4, 30.0]) == [None, FIRE, None, None, None, FIRE]


def test_numeric_below_and_baseline():
    rule = normalise_rule({"webhook_id": "cold", "mode": "below", "threshold": 5, "hysteresis": 2}, "numeric")
    assert run(rule, [4.0, 3.0, 6.0, 7.5, 4.9]) == [None, None, None, None, FIRE]  # first value already below: no fire
    assert run(rule, [4.0], start=10.0) == [FIRE]  # rule saved while the value was 10: baseline from prev
    assert run(rule, [None, "x", float("nan"), True]) == [None, None, None, None]


def test_cooldown():
    rule = normalise_rule({"webhook_id": "m", "cooldown_s": 30}, "binary")
    vals = [False, True, False, True, False, True]
    assert run(rule, vals, times=[0, 1, 5, 10, 20, 40]) == [None, FIRE, None, COOLDOWN, None, FIRE]
    rule["cooldown_s"] = 0
    assert run(rule, vals, times=[0, 1, 2, 3, 4, 5]) == [None, FIRE, None, FIRE, None, FIRE]


def test_disabled_rule():
    rule = normalise_rule({"webhook_id": "m", "enabled": False}, "binary")
    assert run(rule, [False, True]) == [None, None]


@pytest.mark.parametrize("kind,raw,msg", [
    ("binary", {"webhook_id": ""}, "webhook ID"),
    ("binary", {"webhook_id": "a b"}, "webhook ID"),
    ("binary", {"webhook_id": "a/b"}, "webhook ID"),
    ("binary", {"webhook_id": "x" * 129}, "webhook ID"),
    ("binary", {"webhook_id": "ok", "mode": "above"}, "condition"),
    ("binary", {"webhook_id": "ok", "cooldown_s": -1}, "cooldown"),
    ("binary", {"webhook_id": "ok", "cooldown_s": "soon"}, "cooldown"),
    ("numeric", {"webhook_id": "ok"}, "threshold"),
    ("numeric", {"webhook_id": "ok", "threshold": 1, "hysteresis": -1}, "hysteresis"),
    ("numeric", {"webhook_id": "ok", "threshold": True}, "threshold"),
    ("event", {"webhook_id": "ok", "event_types": ["pre ss"]}, "event types"),
    ("switch", {"webhook_id": "ok"}, "binary sensors"),
])
def test_normalise_rejects(kind, raw, msg):
    with pytest.raises(ValueError, match=msg):
        normalise_rule(raw, kind)


def test_rule_kind_and_describe():
    assert [rule_kind(k) for k in ("binary_sensor", "event", "sensor", "switch")] == ["binary", "event", "numeric", None]
    assert describe(normalise_rule({"webhook_id": "a", "threshold": 30, "hysteresis": 1}, "numeric"), "°C") == \
        "at or above 30 °C (re-arms below 29 °C)"
    assert describe(normalise_rule({"webhook_id": "a", "mode": "below", "threshold": 5}, "numeric")) == "at or below 5"
    assert describe(normalise_rule({"webhook_id": "a", "mode": "off"}, "binary")) == "becomes inactive"
    assert describe(normalise_rule({"webhook_id": "a", "event_types": ["press"]}, "event")) == "event press"


def test_console_url_and_webhook_url():
    assert normalise_console_url("192.0.2.1") == "https://192.0.2.1"
    assert normalise_console_url(" https://unifi.local:8443/ ") == "https://unifi.local:8443"
    assert normalise_console_url("") == ""
    for bad in ("ftp://x", "https://", "https://x/proxy/protect", "https://u:p@x", "https://x:99999"):
        with pytest.raises(ValueError):
            normalise_console_url(bad)
    assert webhook_url("https://192.0.2.1", "door open") == \
        "https://192.0.2.1/proxy/protect/integration/v1/alarm-manager/webhook/door%20open"


# ---------- fake Protect integration API ----------
class FakeProtect:
    """aiohttp server on 127.0.0.1 standing in for the console's integration API. Trigger IDs pick the
    answer: ok -> 204, invalid -> 400 (Protect's 'Invalid webhook ID'), flaky -> 500 then 204,
    down -> always 503, slow -> no answer for 2 s. A wrong X-API-KEY gets 401; other paths 404."""

    def __init__(self, key=API_KEY):
        self.key = key
        self.requests = []
        self.flaky = 0
        self.loop = asyncio.new_event_loop()
        started = threading.Event()

        async def handler(request):
            wid = request.match_info["id"]
            body = await request.read()
            self.requests.append({"id": wid, "method": request.method, "key": request.headers.get("X-API-KEY"),
                                  "body": body, "t": time.time()})
            if request.headers.get("X-API-KEY") != self.key:
                return web.json_response({"error": "Unauthorized", "name": "UNAUTHORIZED"}, status=401)
            if wid == "invalid":
                return web.json_response({"error": "Invalid webhook ID", "name": "BAD_REQUEST"}, status=400)
            if wid == "flaky":
                self.flaky += 1
                if self.flaky == 1:
                    return web.json_response({"error": "Unexpected API error occurred", "name": "API_ERROR"}, status=500)
            if wid == "down":
                return web.Response(status=503)
            if wid == "slow":
                await asyncio.sleep(2)
            return web.Response(status=204)

        async def setup():
            app = web.Application()
            app.router.add_post(WEBHOOK_PATH + "{id}", handler)
            self.runner = web.AppRunner(app)
            await self.runner.setup()
            site = web.TCPSite(self.runner, "127.0.0.1", 0)
            await site.start()
            self.port = site._server.sockets[0].getsockname()[1]

        def run():
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(setup())
            started.set()
            self.loop.run_forever()
            self.loop.close()

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        started.wait(5)
        self.console = f"http://127.0.0.1:{self.port}"

    def url(self, wid):
        return webhook_url(self.console, wid)

    def close(self):
        asyncio.run_coroutine_threadsafe(self.runner.cleanup(), self.loop).result(5)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


@pytest.fixture
def protect():
    fp = FakeProtect()
    yield fp
    fp.close()


def _send(sender, url, key=API_KEY):
    async def go():
        try:
            return await sender.send(url, key)
        finally:
            await sender._session.close()
    return asyncio.run(go())


# ---------- sender ----------
def test_sender_success_posts_with_key_and_no_body(protect):
    r = _send(WebhookSender(), protect.url("ok"))
    assert r["ok"] and r["http"] == 204 and r["attempts"] == 1 and r["error"] == ""
    req = protect.requests[-1]
    assert req["method"] == "POST" and req["id"] == "ok" and req["key"] == API_KEY and req["body"] == b""


def test_sender_400_401_404_are_not_retried(protect):
    s = WebhookSender(backoff=(0.01,))
    r = _send(s, protect.url("invalid"))
    assert (r["ok"], r["http"], r["attempts"]) == (False, 400, 1) and "Invalid webhook ID" in r["error"]
    r = _send(WebhookSender(backoff=(0.01,)), protect.url("ok"), key="wrong-key-123")
    assert (r["http"], r["attempts"]) == (401, 1) and r["error"] == "API key rejected: Unauthorized"
    r = _send(WebhookSender(backoff=(0.01,)), protect.console + "/proxy/protect/integration/v1/nope")
    assert (r["http"], r["attempts"]) == (404, 1) and r["error"].startswith("not found")
    assert API_KEY not in json.dumps(r)


def test_sender_retries_5xx_then_succeeds(protect):
    r = _send(WebhookSender(backoff=(0.01,)), protect.url("flaky"))
    assert r["ok"] and r["http"] == 204 and r["attempts"] == 2
    r = _send(WebhookSender(attempts=3, backoff=(0.01,)), protect.url("down"))
    assert not r["ok"] and r["http"] == 503 and r["attempts"] == 3 and r["error"] == "server error"


def test_sender_timeout_and_refused(protect):
    t0 = time.monotonic()
    r = _send(WebhookSender(timeout=0.3, attempts=2, backoff=(0.01,)), protect.url("slow"))
    assert not r["ok"] and r["http"] is None and r["attempts"] == 2 and "timed out" in r["error"]
    assert time.monotonic() - t0 < 1.5
    r = _send(WebhookSender(timeout=1, attempts=2, backoff=(0.01,)), "http://127.0.0.1:1" + WEBHOOK_PATH + "x")
    assert not r["ok"] and r["http"] is None and r["attempts"] == 2 and r["error"].startswith("cannot connect to 127.0.0.1:1")


def test_sender_submit_is_non_blocking_and_bounded(protect):
    s = WebhookSender(timeout=3, attempts=1, max_pending=2)
    assert not s.submit(protect.url("ok"), API_KEY, False, lambda r: None)  # not started
    s.start()
    try:
        results = []
        t0 = time.monotonic()
        assert s.submit(protect.url("slow"), API_KEY, False, results.append)
        assert s.submit(protect.url("slow"), API_KEY, False, results.append)
        assert not s.submit(protect.url("slow"), API_KEY, False, results.append)  # queue full
        assert time.monotonic() - t0 < 0.2  # never waits for the network
        wait_for(lambda: len(results) == 2, 5)
        assert all(r["http"] == 204 for r in results) and s.pending == 0
    finally:
        s.stop()


# ---------- settings + manager ----------
DEV = {"id": "dev1", "name": "Virtual sensors"}
DOOR = {"key": 1, "object_id": "door", "name": "Door", "kind": "binary_sensor", "device_class": "door", "unit": ""}
TEMP = {"key": 5, "object_id": "temperature", "name": "Temperature", "kind": "sensor", "unit": "°C"}
BUTTON = {"key": 9, "object_id": "button", "name": "Button", "kind": "event"}


def _alarms(tmp_path, protect=None, **kw):
    a = ProtectAlarms(tmp_path / "data" / "protect_alarms.json",
                      sender=WebhookSender(timeout=1, attempts=2, backoff=(0.01,)), **kw)
    if protect is not None:
        a.set_settings(console_url=protect.console, api_key=API_KEY)
    a.start()
    return a


def _state(a, ent, prev, value, now):
    a.on_state(DEV["id"], DEV["name"], dict(ent, value=value), prev, now)


def test_settings_stored_600_and_key_never_returned(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    a = ProtectAlarms(tmp_path / "data" / "protect_alarms.json")
    s = a.set_settings(console_url="192.0.2.1", api_key=API_KEY)
    assert s == {"console_url": "https://192.0.2.1", "verify_tls": False, "key_set": True,
                 "webhook_base": "https://192.0.2.1" + WEBHOOK_PATH}
    path = tmp_path / "data" / "protect_alarms.json"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert json.loads(path.read_text())["api_key"] == API_KEY
    a.set_settings(console_url="https://192.0.2.1", api_key="")  # empty keeps the key
    assert ProtectAlarms(path).public_settings()["key_set"]
    with pytest.raises(ValueError, match="API key"):
        a.set_settings(api_key="has space in it")
    assert API_KEY not in json.dumps(a.snapshot()) and API_KEY not in caplog.text
    assert not a.set_settings(clear_key=True)["key_set"]
    assert sorted(p.name for p in path.parent.iterdir()) == ["protect_alarms.json"]
    assert SettingsStore(tmp_path / "missing.json").load() == {}


def test_manager_fires_webhooks_with_cooldown(tmp_path, protect, caplog):
    caplog.set_level(logging.INFO)
    a = _alarms(tmp_path, protect)
    try:
        a.add_rule(DEV, DOOR, {"webhook_id": "ok", "mode": "on", "cooldown_s": 30})
        a.add_rule(DEV, TEMP, {"webhook_id": "ok", "mode": "above", "threshold": 30, "hysteresis": 1, "cooldown_s": 0})
        a.add_rule(DEV, BUTTON, {"webhook_id": "invalid", "event_types": ["double_press"], "cooldown_s": 0})
        _state(a, DOOR, None, False, 0)       # first value: nothing
        _state(a, DOOR, False, True, 1)       # opens -> fire
        _state(a, DOOR, True, False, 5)
        _state(a, DOOR, False, True, 10)      # opens again within 30 s -> cooldown
        _state(a, TEMP, 21.0, 30.5, 11)       # crosses 30 -> fire
        _state(a, TEMP, 30.5, 31.0, 12)       # still above -> nothing
        _state(a, BUTTON, None, "press", 13)  # not a chosen type
        _state(a, BUTTON, None, "double_press", 14)  # -> 400 Invalid webhook ID from Protect
        wait_for(lambda: all(e["status"] != "sending" for e in a.history()), 5)
        hist = list(reversed(a.history()))
        assert [(e["entity"], e["status"], e["http"]) for e in hist] == [
            ("Door", "sent", 204), ("Door", "cooldown", None), ("Temperature", "sent", 204), ("Button", "failed", 400)]
        assert hist[3]["error"] == "Protect refused the request: Invalid webhook ID"
        assert hist[2]["condition"] == "at or above 30 °C (re-arms below 29 °C)" and hist[2]["value"] == 30.5
        assert [r["id"] for r in protect.requests] == ["ok", "ok", "invalid"]
        assert API_KEY not in caplog.text and "Protect alarm webhook ok (Door becomes active): 204" in caplog.text
    finally:
        a.stop()


def test_manager_not_configured_and_test_send(tmp_path, protect):
    a = _alarms(tmp_path)
    try:
        rule = a.add_rule(DEV, DOOR, {"webhook_id": "ok"})
        _state(a, DOOR, False, True, 1)
        assert a.history()[0]["status"] == "not sent" and "API key" in a.history()[0]["error"]
        a.set_settings(console_url=protect.console, api_key=API_KEY)
        r = a.test_rule(rule["id"])
        assert r["status"] == "sent" and r["http"] == 204 and r["trigger"] == "test"
        assert a.test_rule("nope") is None
    finally:
        a.stop()


def test_rule_crud_and_device_removal(tmp_path):
    path = tmp_path / "data" / "protect_alarms.json"
    a = ProtectAlarms(path)
    r = a.add_rule(DEV, TEMP, {"webhook_id": "hot", "threshold": 30})
    assert r["entity"] == "temperature" and r["kind"] == "numeric" and r["unit"] == "°C"
    u = a.update_rule(r["id"], {"mode": "below", "threshold": 5, "hysteresis": 1, "enabled": False})
    assert (u["mode"], u["threshold"], u["hysteresis"], u["enabled"], u["webhook_id"]) == ("below", 5.0, 1.0, False, "hot")
    with pytest.raises(ValueError):
        a.update_rule(r["id"], {"threshold": "warm"})
    assert a.update_rule("nope", {}) is None
    assert ProtectAlarms(path).rules()[0]["mode"] == "below"  # persisted
    with pytest.raises(ValueError):
        a.add_rule(DEV, {"key": 10, "object_id": "siren", "name": "Siren", "kind": "switch"}, {"webhook_id": "x"})
    a.add_rule({"id": "dev2", "name": "Other"}, DOOR, {"webhook_id": "d2"})
    a.on_device_removed(DEV["id"])
    assert [x["device_id"] for x in a.rules()] == ["dev2"]
    assert a.delete_rule(a.rules()[0]["id"]) and not a.delete_rule("nope") and a.rules() == []
    assert entity_ref({"key": 7, "object_id": ""}) == "key:7"


# ---------- ESPHome bridge -> alarms (fake native API client) ----------
def test_esphome_states_trigger_webhooks(tmp_path, protect):
    bridge = EsphomeBridge(tmp_path / "data" / "esphome_devices.json", client_factory=lambda dev: FakeClient(dev),
                           backoff=(0.01,))
    a = _alarms(tmp_path, protect)
    bridge.add_listener(a.on_state, a.on_device_removed)
    bridge.start()
    try:
        dev = bridge.add_device("192.0.2.11", KEY)
        wait_for(lambda: bridge.device_snapshot(dev["id"])["state"] == "connected")
        router = build_router(a, bridge)
        add = _endpoint(router, "/api/esphome/alarms/rules", "POST")
        add({"device_id": dev["id"], "entity": "door", "webhook_id": "ok", "mode": "both", "cooldown_s": 0})
        add({"device_id": dev["id"], "entity": "button", "webhook_id": "ok"})
        add({"device_id": dev["id"], "entity": "temperature", "webhook_id": "ok", "threshold": 30, "hysteresis": 1})
        client = FakeClient.instances[-1]
        for st in (BinarySensorState(key=1, state=True), BinarySensorState(key=1, state=False),
                   Event(key=9, event_type="press"), SensorState(key=5, state=30.0), SensorState(key=5, state=30.1)):
            client.push(st)
        wait_for(lambda: len(protect.requests) == 4, 5)
        wait_for(lambda: all(e["status"] == "sent" for e in a.history()))
        assert [e["entity"] for e in reversed(a.history())] == ["Door", "Door", "Button", "Temperature"]
        # a listener bug never breaks the device loop
        bridge.add_listener(lambda *args: 1 / 0)
        client.push(BinarySensorState(key=1, state=True))
        wait_for(lambda: len(protect.requests) == 5, 5)
        assert bridge.device_snapshot(dev["id"])["state"] == "connected"
        bridge.remove_device(dev["id"])
        assert a.rules() == []
    finally:
        bridge.stop()
        a.stop()


# ---------- API ----------
def test_router(tmp_path, protect):
    bridge = EsphomeBridge(tmp_path / "data" / "esphome_devices.json", client_factory=lambda dev: FakeClient(dev),
                           backoff=(0.01,))
    a = _alarms(tmp_path)
    bridge.start()
    try:
        dev = bridge.add_device("192.0.2.11", KEY)
        wait_for(lambda: bridge.device_snapshot(dev["id"])["state"] == "connected")
        router = build_router(a, bridge)
        put = _endpoint(router, "/api/esphome/alarms/settings", "PUT")
        with pytest.raises(HTTPException) as e:
            put({"console_url": "https://x/path"})
        assert e.value.status_code == 400
        assert put({"console_url": protect.console, "api_key": API_KEY})["key_set"]
        add = _endpoint(router, "/api/esphome/alarms/rules", "POST")
        for body, code in (({"device_id": "nope", "entity": "door", "webhook_id": "ok"}, 404),
                           ({"device_id": dev["id"], "entity": "nope", "webhook_id": "ok"}, 404),
                           ({"device_id": dev["id"], "entity": "door", "webhook_id": "a b"}, 400),
                           ({"device_id": dev["id"], "entity": "siren", "webhook_id": "ok"}, 400)):
            with pytest.raises(HTTPException) as e:
                add(body)
            assert e.value.status_code == code
        rule = add({"device_id": dev["id"], "entity": "door", "webhook_id": "ok"})
        assert rule["condition"] == "becomes active" and rule["device_name"] == "Virtual sensors"
        upd = _endpoint(router, "/api/esphome/alarms/rules/{rule_id}", "PUT")
        assert upd(rule["id"], {"mode": "off"})["condition"] == "becomes inactive"
        with pytest.raises(HTTPException) as e:
            upd("nope", {})
        assert e.value.status_code == 404
        test = _endpoint(router, "/api/esphome/alarms/rules/{rule_id}/test", "POST")
        assert test(rule["id"])["http"] == 204
        listing = _endpoint(router, "/api/esphome/alarms", "GET")()
        assert listing["running"] and len(listing["rules"]) == 1 and listing["history"][0]["trigger"] == "test"
        assert API_KEY not in json.dumps(listing)
        delete = _endpoint(router, "/api/esphome/alarms/rules/{rule_id}", "DELETE")
        assert delete(rule["id"]) == {"removed": rule["id"]}
        with pytest.raises(HTTPException) as e:
            delete(rule["id"])
        assert e.value.status_code == 404
    finally:
        bridge.stop()
        a.stop()


def test_router_without_alarms():
    router = build_router(None, None)
    assert _endpoint(router, "/api/esphome/alarms", "GET")()["rules"] == []
    with pytest.raises(HTTPException) as e:
        _endpoint(router, "/api/esphome/alarms/settings", "PUT")({"console_url": "x"})
    assert e.value.status_code == 503
