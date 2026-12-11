"""The Modules page, the Sensors link and the doorbell card (Web/static/bridge/), in a real browser against a
stand-in server that answers as docs/modules.md says. Skipped where Playwright or its Chromium is missing (CI has neither).

    pip install "playwright==1.65.*"
    python -m pytest tests/test_gui_modules.py      # GUI_SHOTS=<folder> also saves screenshots
If Playwright's own Node does not start, set PLAYWRIGHT_NODEJS_PATH to a Node 22.
"""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

STATIC = Path(__file__).resolve().parents[1] / "Web" / "static"
TYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}
CAM = "Test Cam_Settings.json"
SIZES = {"desktop": (1280, 900), "390": (390, 844)}


class Bridge:
    """The contract's state, plus ways to make it fail or wait."""

    def __init__(self):
        self.modules = {
            "sensors": {"id": "sensors", "name": "Sensors", "description": "ESPHome devices and alarm triggers",
                        "scope": "bridge", "enabled": False, "state": "off", "error": None},
            "doorbell": {"id": "doorbell", "name": "Doorbell", "description": "Lets a camera ring in Protect",
                         "scope": "camera", "enabled": False, "state": "off", "error": None},
        }
        self.camera = {"settings": CAM, "name": "Test Cam", "model": "G4 Dome", "running": True, "connected": True,
                       "adopted": True, "channels": [], "ptz": {}, "audio": {}, "frigate": {}, "doorbell": {"enabled": False}}
        self.start_error = {}   # module id -> the sentence it fails with when it is switched on
        self.refuse = {}        # path -> (status, detail) for a POST
        self.posts = []         # (path, query, body)
        self.verbs = []         # the method of each entry in posts (PUT and DELETE go through post() too)
        self.request = threading.local()  # .query: the query of the GET being answered
        self.go = threading.Event()  # cleared: a POST waits
        self.go.set()

    def switch(self, module_id, enabled):
        m = self.modules[module_id]
        error = self.start_error.get(module_id) if enabled else None
        m.update(enabled=enabled, state="error" if error else "running" if enabled else "off", error=error)
        return m

    def get(self, path):
        if path == "/api/modules":
            return 200, {"modules": list(self.modules.values())}
        if path == "/api/cameras":
            return 200, {"cameras": [self.camera], "adoption_slot": None}
        if path == f"/api/cameras/{CAM}/detail":
            return 200, self.camera
        if path.startswith("/api/esphome"):
            if not self.modules["sensors"]["enabled"]:
                return 409, {"detail": "The Sensors module is off"}
            return 200, {"settings": {}, "rules": [], "history": []} if path.endswith("alarms") else {"devices": []}
        if path == "/api/sim/player":
            return 200, {"enabled": False}
        if path == "/api/sim/clips":
            return 200, {"clips": [], "extensions": [".mp4"], "maxBytes": 1000000}
        if path == "/api/bridge/system":
            return 200, {"ip": "bridge.test", "protect": "protect.test", "version": "0.9.0", "testedProtect": "7.3.74"}
        return 404, {"detail": "Not Found"}

    def post(self, path, query, body):
        self.posts.append((path, query, body))
        self.go.wait(10)
        if path in self.refuse:
            return self.refuse[path][0], {"detail": self.refuse[path][1]}
        if path.startswith("/api/modules/"):
            return 200, self.switch(path.rsplit("/", 1)[1], body["enabled"])
        if path == f"/api/cameras/{CAM}/doorbell":
            self.camera["doorbell"] = {"enabled": body["enabled"]}
            return 200, {"doorbell": self.camera["doorbell"], "restarted": self.camera["running"]}
        if path == f"/api/cameras/{CAM}/restart":
            return 200, {"ok": True}
        if path == "/api/doorbell/ring":
            return 200, {"sent": {"eventType": "EventRingButtonPressed"}}
        return 404, {"detail": "Not Found"}


@pytest.fixture
def bridge():
    state = Bridge()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def answer(self, status, body, ctype="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlsplit(self.path)
            path = unquote(url.path)
            state.request.query = parse_qs(url.query)
            file = STATIC / ("bridge/index.html" if path == "/" else path.removeprefix("/static/"))
            if not path.startswith("/api/") and file.is_file():
                self.answer(200, file.read_bytes(), TYPES.get(file.suffix, "application/octet-stream"))
            else:
                status, data = state.get(path)
                self.answer(status, json.dumps(data).encode())

        def do_POST(self):
            url = urlsplit(self.path)
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            state.verbs.append(self.command)
            status, data = state.post(unquote(url.path), parse_qs(url.query), json.loads(raw) if raw else None)
            self.answer(status, json.dumps(data).encode())

        do_PUT = do_POST
        do_DELETE = do_POST

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}/"
    yield state
    state.go.set()
    server.shutdown()
    server.server_close()


@pytest.fixture(scope="module")
def browser():
    try:
        pw = sync_api.sync_playwright().start()
    except Exception as exc:
        pytest.skip(f"Playwright does not start: {exc}")
    try:
        chromium = pw.chromium.launch()
    except Exception as exc:
        pw.stop()
        pytest.skip(f"no Chromium for Playwright: {exc}")
    yield chromium
    chromium.close()
    pw.stop()


@pytest.fixture
def page(browser):
    context = browser.new_context(viewport={"width": 1280, "height": 900})
    tab = context.new_page()
    errors = []
    tab.on("pageerror", lambda exc: errors.append(str(exc)))
    yield tab
    context.close()
    assert errors == []


def camera_url(bridge):
    return f"{bridge.url}#/camera/{CAM.replace(' ', '%20')}"


def row(page, name):
    return page.locator(".modrow").filter(has=page.get_by_role("switch", name=name))


def nav(page, name):
    return page.get_by_role("navigation", name="Main").get_by_role("link", name=name)


def look(page, name):
    """No sideways scrolling at either width; saves screenshots when GUI_SHOTS is set."""
    for label, (width, height) in SIZES.items():
        page.set_viewport_size({"width": width, "height": height})
        assert page.evaluate("document.documentElement.scrollWidth") <= width, f"{name} scrolls sideways at {width} px"
        if os.environ.get("GUI_SHOTS"):
            page.screenshot(path=str(Path(os.environ["GUI_SHOTS"]) / f"{name}-{label}.png"), full_page=True)


def test_modules_page_lists_each_module_with_its_state(bridge, page):
    bridge.switch("doorbell", True)
    page.goto(f"{bridge.url}#/modules")
    expect(nav(page, "Modules")).to_have_attribute("aria-current", "page")
    expect(row(page, "Sensors")).to_contain_text("ESPHome devices and alarm triggers")
    expect(row(page, "Sensors").locator(".pill")).to_have_text("Off")
    expect(page.get_by_role("switch", name="Sensors")).not_to_be_checked()
    expect(row(page, "Doorbell").locator(".pill")).to_have_text("Running")
    expect(page.get_by_role("switch", name="Doorbell")).to_be_checked()
    look(page, "modules-off-and-on")


def test_switching_shows_work_then_the_new_state_and_the_sensors_link(bridge, page):
    page.goto(f"{bridge.url}#/modules")
    switch = page.get_by_role("switch", name="Sensors")
    expect(switch).not_to_be_checked()
    expect(nav(page, "Sensors")).to_have_count(0)
    bridge.go.clear()
    switch.focus()
    page.keyboard.press("Space")
    expect(row(page, "Sensors").locator(".pill")).to_have_text("Switching on…")
    page.keyboard.press("Space")  # ignored while it works
    look(page, "modules-working")
    page.wait_for_timeout(3500)  # a poll passes and must not undo it
    expect(row(page, "Sensors").locator(".pill")).to_have_text("Switching on…")
    expect(switch).to_be_checked()
    bridge.go.set()
    expect(row(page, "Sensors").locator(".pill")).to_have_text("Running")
    expect(switch).to_be_checked()
    expect(switch).to_be_focused()
    expect(nav(page, "Sensors")).to_be_visible()
    assert bridge.posts == [("/api/modules/sensors", {}, {"enabled": True})]
    page.keyboard.press("Space")
    expect(row(page, "Sensors").locator(".pill")).to_have_text("Off")
    expect(nav(page, "Sensors")).to_have_count(0)


def test_refused_switch_goes_back_and_says_why(bridge, page):
    bridge.refuse["/api/modules/sensors"] = (500, "The settings file is read-only")
    page.goto(f"{bridge.url}#/modules")
    page.get_by_role("switch", name="Sensors").click()
    expect(row(page, "Sensors").locator(".err")).to_have_text("Could not switch Sensors on: The settings file is read-only")
    expect(page.get_by_role("switch", name="Sensors")).not_to_be_checked()
    expect(row(page, "Sensors").locator(".pill")).to_have_text("Off")
    look(page, "modules-refused")


def test_module_that_fails_to_start_shows_its_sentence(bridge, page):
    bridge.start_error["sensors"] = "The ESPHome library is missing."
    page.goto(f"{bridge.url}#/modules")
    page.get_by_role("switch", name="Sensors").click()
    expect(row(page, "Sensors").locator(".pill")).to_have_text("Error")
    expect(row(page, "Sensors").locator(".err")).to_have_text("The ESPHome library is missing.")
    expect(page.get_by_role("switch", name="Sensors")).to_be_checked()
    look(page, "modules-error")


def test_sensors_page_while_the_module_is_off(bridge, page):
    page.goto(f"{bridge.url}#/sensors")
    expect(page.get_by_text("The Sensors module is off.")).to_be_visible()
    expect(page.locator("#view .err")).to_have_count(0)
    look(page, "sensors-off")
    page.get_by_role("link", name="Open Modules").click()
    expect(page.get_by_role("heading", name="Modules", exact=True)).to_be_visible()


def test_sensors_page_while_on_and_then_switched_off_elsewhere(bridge, page):
    bridge.switch("sensors", True)
    page.goto(f"{bridge.url}#/sensors")
    expect(page.get_by_role("heading", name="No ESPHome devices yet")).to_be_visible()
    expect(nav(page, "Sensors")).to_be_visible()
    bridge.switch("sensors", False)
    expect(page.get_by_text("The Sensors module is off.")).to_be_visible()
    expect(nav(page, "Sensors")).to_have_count(0)


def test_no_doorbell_card_while_the_module_is_off(bridge, page):
    page.goto(camera_url(bridge))
    expect(page.get_by_role("heading", name="Test Cam")).to_be_visible()
    page.wait_for_timeout(500)
    expect(page.get_by_role("heading", name="Doorbell")).to_have_count(0)
    look(page, "camera-module-off")


def test_doorbell_card_switches_and_rings(bridge, page):
    bridge.switch("doorbell", True)
    page.goto(camera_url(bridge))
    card = page.locator("section[aria-labelledby=bell-h]")
    switch = page.get_by_role("switch", name="Doorbell for this camera")
    ring = page.get_by_role("button", name="Ring once")
    expect(switch).not_to_be_checked()
    expect(card).to_contain_text("The camera reconnects to Protect when you switch this.")
    expect(card).to_contain_text("Ring once sends a test ring.")
    expect(ring).to_have_count(0)
    look(page, "doorbell-off")
    switch.focus()
    page.keyboard.press("Space")
    expect(page.locator("#toast")).to_have_text("Doorbell on; the camera reconnects to Protect")
    expect(switch).to_be_checked()
    expect(switch).to_be_focused()
    ring.click()
    expect(page.locator("#toast")).to_have_text("Ring sent to Protect")
    assert bridge.posts == [(f"/api/cameras/{CAM}/doorbell", {}, {"enabled": True}),
                            ("/api/doorbell/ring", {"camera": [CAM]}, None)]
    look(page, "doorbell-on")
    bridge.refuse["/api/doorbell/ring"] = (409, "The camera is not connected")
    ring.click()
    expect(page.locator("#toast")).to_have_text("Could not ring: The camera is not connected")
    bridge.camera["connected"] = False
    expect(ring).to_be_disabled()


def test_refused_doorbell_switch_goes_back_and_says_why(bridge, page):
    bridge.switch("doorbell", True)
    bridge.refuse[f"/api/cameras/{CAM}/doorbell"] = (409, "The Doorbell module is off")
    page.goto(camera_url(bridge))
    switch = page.get_by_role("switch", name="Doorbell for this camera")
    switch.click()
    card = page.locator("section[aria-labelledby=bell-h]")
    expect(card.locator(".err")).to_have_text("Could not switch the doorbell on: The Doorbell module is off")
    expect(switch).not_to_be_checked()
    look(page, "doorbell-refused")


def test_bridge_without_the_modules_api(bridge, page):
    """The pages go on when GET /api/modules fails."""
    bridge.get = lambda path, get=bridge.get: (500, {"detail": "It broke"}) if path == "/api/modules" else get(path)
    page.goto(f"{bridge.url}#/modules")
    expect(page.get_by_text("Could not load the modules: It broke")).to_be_visible()
    page.goto(camera_url(bridge))
    expect(page.get_by_role("heading", name="Test Cam")).to_be_visible()
    expect(page.get_by_role("heading", name="Doorbell")).to_have_count(0)


def test_camera_detail_without_the_doorbell_switch(bridge, page):
    """docs/modules.md does not say where a camera's switch is read. The card says so and keeps the POST's answer."""
    bridge.switch("doorbell", True)
    bridge.camera.pop("doorbell")
    bridge.get = lambda path, get=bridge.get: (200, {k: v for k, v in bridge.camera.items() if k != "doorbell"}) \
        if path.endswith("/detail") else get(path)
    page.goto(camera_url(bridge))
    expect(page.get_by_text("The Bridge does not say if this is on")).to_be_visible()
    page.get_by_role("switch", name="Doorbell for this camera").click()
    expect(page.get_by_role("button", name="Ring once")).to_be_visible()
    page.wait_for_timeout(3500)  # a poll passes
    expect(page.get_by_role("switch", name="Doorbell for this camera")).to_be_checked()
