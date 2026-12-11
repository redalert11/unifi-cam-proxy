"""The Sensors page (#/sensors) of Web/static/bridge/ in the new layout (docs/gui-refresh.md): devices with their
entities and what each becomes in Protect, the alarm triggers (Test, Edit, on/off), the Protect connection and the
recent alarm calls. Same API as before (Web/esphome_bridge.py, Web/protect_alarms.py). In a real browser against the
stand-in server of test_gui_modules.py; skipped, and run, like that file (GUI_SHOTS=<folder> saves screenshots).

The page's clock is frozen at NOW, so "connected 55 min" does not become "56 min" when the run is slow."""
import time

import pytest

from test_gui_modules import bridge, browser, expect, look, nav, page  # noqa: F401 (fixtures)

NOW = time.time()


@pytest.fixture(autouse=True)
def frozen_clock(page):
    """Date.now() in the page is NOW; timers (the polls) still run."""
    page.clock.set_fixed_time(NOW)


def entity(name, object_id, kind, dc, value, mapping=None, unmapped=None, unit=""):
    return {"key": abs(hash(object_id)) % 10000, "object_id": object_id, "name": name, "kind": kind, "device_class": dc,
            "unit": unit, "mapping": mapping, "unmapped": unmapped, "value": value, "updated_at": NOW - 30}


DEVICE = {
    "id": "d1", "name": "Virtual sensors", "host": "192.0.2.11", "port": 6053, "state": "connected", "last_error": "",
    "connected_since": NOW - 3300, "info": {"esphome_version": "2026.10.2"}, "mapped": 2, "unmapped": 1,
    "entities": [
        entity("Door", "door", "binary_sensor", "door", False,
               {"reading": "hall", "field": "isOpened", "event": "sensorOpened / sensorClosed", "label": "Door/window contact"}),
        entity("Temperature", "temperature", "sensor", "temperature", 20.2,
               {"reading": "temp", "field": "stats.temperature.value", "event": "sensorExtremeValues", "label": "Temperature"}, unit="°C"),
        entity("Siren", "siren", "switch", "", False, unmapped="switch is an output; a UFP-Sense has none"),
    ],
}
RULE = {"id": "r1", "device_id": "d1", "device_name": "Virtual sensors", "entity": "door", "entity_name": "Door",
        "entity_kind": "binary_sensor", "kind": "binary", "mode": "on", "webhook_id": "bridge-test-door", "cooldown_s": 30,
        "enabled": True, "condition": "becomes active", "unit": ""}


def sensors(bridge, rules=(RULE,), settings=None, history=()):
    """The Sensors module is on and the stand-in Bridge answers the ESPHome and alarm routes."""
    bridge.switch("sensors", True)
    bridge.alarms = {"settings": settings if settings is not None else
                     {"console_url": "https://192.0.2.1", "key_set": True, "verify_tls": False,
                      "webhook_base": "https://192.0.2.1/proxy/protect/integration/v1/alarm-manager/webhook/"},
                     "rules": [dict(r) for r in rules], "history": list(history)}
    get, post = bridge.get, bridge.post

    def answers(path):
        if path == "/api/esphome":
            return 200, {"devices": [DEVICE]}
        if path == "/api/esphome/alarms":
            return 200, bridge.alarms
        return get(path)

    def posts(path, query, body):
        if not path.startswith("/api/esphome/alarms/"):
            return post(path, query, body)
        bridge.posts.append((path, query, body))
        verb = bridge.verbs[-1]
        if path.endswith("/test"):
            entry = {"seq": 1, "time": NOW, "device": "Virtual sensors", "entity": "Door", "rule_id": "r1",
                     "webhook_id": "bridge-test-door", "condition": "becomes active", "value": None, "trigger": "test",
                     "status": "sent", "http": 204, "attempts": 1, "error": ""}
            bridge.alarms["history"].append(entry)
            return 200, entry
        if path.startswith("/api/esphome/alarms/rules/") and verb == "PUT":
            rule = next(r for r in bridge.alarms["rules"] if r["id"] == path.rsplit("/", 1)[1])
            rule.update(body)
            return 200, rule
        if path == "/api/esphome/alarms/rules" and verb == "POST":
            rule = {**RULE, "id": "r2", "entity": body["entity"], "entity_name": "Temperature", "entity_kind": "sensor",
                    "kind": "numeric", **body, "condition": f"at or above {body['threshold']:g} °C"}
            bridge.alarms["rules"].append(rule)
            return 200, rule
        return 404, {"detail": "Not Found"}
    bridge.get, bridge.post = answers, posts


def test_device_card_shows_what_each_entity_becomes(bridge, page):
    sensors(bridge)
    page.goto(f"{bridge.url}#/sensors")
    expect(nav(page, "Sensors")).to_have_attribute("aria-current", "page")
    card = page.get_by_role("region", name="Virtual sensors")
    expect(card.locator(".pill")).to_have_text("Connected")
    expect(card).to_contain_text("192.0.2.11:6053 · ESPHome 2026.10.2 · encrypted · connected 55 min")
    expect(card.locator("thead th")).to_have_text(["Entity", "Now", "As a Protect sensor", "Protect event"])
    rows = card.locator("tbody tr")
    expect(rows.nth(0)).to_have_text("Doorbinary_sensor · doorClosedDoor/window contactsensorOpened / sensorClosed")
    expect(rows.nth(1).locator("td")).to_have_text(["20.20 °C", "Temperature", "sensorExtremeValues"])
    expect(rows.nth(2).locator("td")).to_have_text(["Off", "No Protect sensorswitch is an output; a UFP-Sense has none", "–"])
    look(page, "sensors")


def test_trigger_row_switch_test_and_edit(bridge, page):
    sensors(bridge)
    page.goto(f"{bridge.url}#/sensors")
    card = page.get_by_role("region", name="Alarm triggers")
    expect(card.locator("thead th")).to_have_text(["When", "Protect trigger ID", "Wait between", "On", "Actions"])
    row = card.locator("tbody tr")
    expect(row.locator("th")).to_have_text("Door becomes activeVirtual sensors · Door")
    expect(row.locator("td").nth(0)).to_have_text("bridge-test-door")
    expect(row.locator("td").nth(1)).to_have_text("30 s")
    expect(card).to_contain_text("Protect https://192.0.2.1")
    expect(card).to_contain_text("API key set")
    expect(card).to_contain_text("Certificate check off (self-signed console)")

    switch = page.get_by_role("switch", name="Trigger bridge-test-door on")
    expect(switch).to_be_checked()
    switch.focus()
    page.keyboard.press("Space")
    expect(page.locator("#toast")).to_have_text("Trigger bridge-test-door off")
    expect(switch).not_to_be_checked()
    page.wait_for_timeout(3500)  # a poll passes and keeps the focus
    expect(switch).to_be_focused()
    expect(switch).not_to_be_checked()
    assert bridge.posts[-1] == ("/api/esphome/alarms/rules/r1", {}, {"enabled": False}) and bridge.verbs[-1] == "PUT"

    page.get_by_role("button", name="Test trigger bridge-test-door").click()
    expect(page.locator("#toast")).to_have_text("bridge-test-door: Sent: Protect answered 204")
    calls = page.get_by_role("region", name="Recent alarm calls")
    expect(calls.locator("tbody tr")).to_have_count(1)
    expect(calls.locator("tbody td").nth(1)).to_have_text("test call")
    expect(calls.locator(".pill")).to_have_text("sent · 204")

    page.get_by_role("button", name="Edit trigger bridge-test-door").click()
    editor = page.get_by_role("form", name="Edit trigger · Virtual sensors › Door")
    expect(editor.get_by_label("Protect trigger ID")).to_have_value("bridge-test-door")
    expect(editor.get_by_label("Protect trigger ID")).to_be_focused()
    expect(editor.get_by_label("Fire when")).to_have_value("on")
    editor.get_by_label("Wait between calls (seconds)").fill("60")
    look(page, "sensors-edit")
    editor.get_by_role("button", name="Save").click()
    expect(row.locator("td").nth(1)).to_have_text("1 min")  # durations through fmtWait (DESIGN.md §7)
    expect(editor).to_be_hidden()
    assert bridge.posts[-1][2] == {"webhook_id": "bridge-test-door", "cooldown_s": 60, "enabled": False, "mode": "on"}


def test_add_trigger_picks_the_sensor(bridge, page):
    sensors(bridge, rules=())
    page.goto(f"{bridge.url}#/sensors")
    card = page.get_by_role("region", name="Alarm triggers")
    expect(card).to_contain_text("No triggers yet.")
    card.get_by_role("button", name="Add trigger").click()
    editor = page.get_by_role("form", name="Add alarm trigger")
    sensor = editor.get_by_label("Sensor")
    expect(sensor.locator("option")).to_have_text(["Virtual sensors · Door", "Virtual sensors · Temperature"])  # the siren can't
    sensor.select_option(label="Virtual sensors · Temperature")
    editor.get_by_label("Protect trigger ID").fill("bridge-test-warm")
    editor.get_by_label("Threshold (°C)").fill("30")
    editor.get_by_role("button", name="Save").click()
    expect(card.locator("tbody th")).to_have_text("Temperature at or above 30 °CVirtual sensors · Temperature")
    assert bridge.posts[-1] == ("/api/esphome/alarms/rules", {}, {
        "device_id": "d1", "entity": "temperature", "webhook_id": "bridge-test-warm", "cooldown_s": 30, "enabled": True,
        "mode": "above", "threshold": 30, "hysteresis": 0})


def test_protect_connection_opens_when_not_set(bridge, page):
    sensors(bridge, rules=(), settings={"console_url": "", "key_set": False, "verify_tls": False, "webhook_base": ""})
    page.goto(f"{bridge.url}#/sensors")
    form = page.get_by_role("form", name="Protect connection")
    expect(form).to_be_visible()
    expect(page.get_by_role("region", name="Alarm triggers")).to_contain_text("Protect not set")
    expect(form.get_by_label("Console URL")).to_have_value("")
    look(page, "sensors-connection")
    form.get_by_role("button", name="Close").click()
    expect(form).to_be_hidden()
    page.get_by_role("button", name="Change the Protect connection").click()
    expect(form).to_be_visible()
    expect(form.get_by_label("Console URL")).to_be_focused()
