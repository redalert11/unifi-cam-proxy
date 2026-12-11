"""The header and the Status page (Web/static/bridge/, docs/gui-refresh.md), in a real browser against the stand-in
server of test_gui_modules.py. Skipped, and run, like that file (GUI_SHOTS=<folder> saves screenshots).
The health answer has the shape of GET /api/bridge/health (Web/bridge_health.py)."""
import re

import pytest

from test_gui_modules import CAM, bridge, browser, expect, look, nav, page  # noqa: F401 (fixtures)

HELP_GONE = "Check the camera's power and network."


def channel(label, sending=True, level="ok", reasons=()):
    return {"label": label, "level": level, "reasons": list(reasons), "text": "",
            "forwarder": {"running": sending, "lastWriteAgo": 0.4 if sending else None, "startedAgo": 600}}


def camera_health(name="Test Cam", settings=CAM, running=True, connected=True, level="ok", reasons=(), channels=None):
    return {
        "settings": settings, "name": name, "model": "G4 Dome", "running": running, "level": level if running else "off",
        "reasons": list(reasons),
        "protect": {"level": "ok", "connected": connected and running, "adopted": True, "connectedFor": 6240 if connected and running else None,
                    "lastMessageAgo": 1.0, "connects": 1, "reasons": []},
        "channels": channels if channels is not None else [channel("High"), channel("Medium"), channel("Low")],
        "recording": {"level": "unknown", "reasons": []},
        "frigate": {"level": "ok", "detectionFps": 5.1, "reasons": []},
    }


def container(go2rtc_up=True):
    rows = [
        {"key": "bridge", "label": "Bridge", "level": "ok", "text": "Up 1 h 44 min", "reasons": []},
        {"key": "go2rtc", "label": "go2rtc", "level": "ok", "text": "Up · 15 streams", "reasons": []}
        if go2rtc_up else
        {"key": "go2rtc", "label": "go2rtc", "level": "bad", "text": "Not reachable", "reasons": ["go2rtc: not reachable"]},
        {"key": "frigate", "label": "Frigate", "level": "ok", "text": "Up 1 h 40 min · 0.18.3 · detect 30.2 fps", "reasons": []},
        {"key": "gpu", "label": "iGPU", "level": "ok", "text": "27% busy · compute 25% · decode 3%", "reasons": []},
        {"key": "frigate-ws", "label": "Frigate events", "level": "ok", "text": "Websocket connected · 2490 events in",
         "reasons": []},
    ]
    return rows


def answer(bridge, health=None, cameras=None):
    """Make the stand-in Bridge answer with this health and camera list."""
    health = health or {"level": "ok", "container": container(), "cameras": [camera_health()]}
    cameras = cameras if cameras is not None else [bridge.camera]
    get = bridge.get

    def answers(path):
        if path == "/api/bridge/health":
            return 200, health
        if path == "/api/cameras":
            return 200, {"cameras": cameras, "adoption_slot": None}
        return get(path)
    bridge.get = answers
    return health


def overall(page):
    return page.get_by_role("region", name="Overall")


def card(page, name):
    return page.locator(".camcard").filter(has=page.get_by_text(name, exact=True))


def test_header_has_the_new_menu_version_and_protect(bridge, page):
    answer(bridge)
    page.goto(bridge.url)
    menu = page.get_by_role("navigation", name="Main").get_by_role("link")
    expect(menu).to_have_text(["Status", "Cameras", "Modules", "Logs"])  # Sensors only while its module is on
    expect(nav(page, "Status")).to_have_attribute("aria-current", "page")
    expect(page.locator("#versionLine")).to_have_text("v0.9.0")
    expect(page.locator("#protectLine")).to_have_text("Protect connected")
    expect(page.locator("#protectLine")).to_have_attribute("title", "Protect at protect.test")
    expect(page.get_by_role("link", name="Catalogue")).to_have_count(0)
    bridge.switch("sensors", True)
    page.reload()
    expect(menu).to_have_text(["Status", "Cameras", "Sensors", "Modules", "Logs"])


def test_status_when_everything_runs(bridge, page):
    answer(bridge)
    page.goto(bridge.url)
    expect(page.get_by_role("heading", name="Status", exact=True)).to_be_visible()
    expect(overall(page)).to_have_attribute("data-level", "ok")
    expect(overall(page).locator("strong")).to_have_text("Running")  # plain facts, no "all good" note (DESIGN.md rule 3)
    expect(overall(page).locator(".cell").first).to_have_text("BridgeRunningUp 1 h 44 min")
    expect(overall(page)).not_to_contain_text("Everything is running")
    expect(overall(page).locator(".figure")).to_have_text(["Cameras1/1connected to Protect", "Streams3/3sending to Protect",
                                                           "Services5/5up"])
    expect(overall(page).locator(".figure b")).to_have_text(["1/1", "3/3", "5/5"])
    expect(page.locator("#protectLine")).to_be_hidden()  # the strip says it on Status (DESIGN.md rule 2)
    rows = page.get_by_role("region", name="Container").locator("tbody tr")
    expect(rows.locator("th")).to_have_text(["Bridge", "go2rtc", "Frigate", "iGPU", "Frigate events"])
    expect(rows.locator(".pill")).to_have_text(["Up", "Up", "Up", "27% busy", "Connected"])
    expect(rows.first).to_contain_text("Up 1 h 44 min · v0.9.0 · 1 camera · modules: none on")
    expect(rows.nth(3)).to_contain_text("compute 25% · decode 3%")
    cam = card(page, "Test Cam")
    expect(cam).to_have_attribute("href", "#/camera/Test%20Cam_Settings.json")
    expect(cam.locator(".pill")).to_have_text("Connected")
    expect(cam).to_contain_text("Shown as G4 Dome")
    expect(cam.locator(".camfig-v")).to_have_text(["3/3", "5.1 fps", "1 h 44 min"])
    modules = page.get_by_role("region", name="Modules")
    expect(modules.locator(".sumrow")).to_have_text(["SensorsOff", "DoorbellOff"])
    expect(page.get_by_role("region", name="Sensors")).to_contain_text("The Sensors module is off.")
    expect(page.get_by_role("region", name="Needs attention")).to_have_count(0)  # nothing to do: nothing shown
    expect(page.get_by_role("alert")).to_have_count(0)
    expect(page.locator("footer")).to_contain_text("UniFi Bridge v0.9.0 · tested with Protect 7.3.74 · not affiliated with Ubiquiti")
    expect(page.locator("footer").get_by_role("link")).to_have_text(["Documentation", "Source code", "Report a problem"])
    repo = "https://github.com/redalert11/unifi-cam-proxy"
    links = page.locator("footer").get_by_role("link")
    assert [links.nth(i).get_attribute("href") for i in range(3)] == [f"{repo}#readme", repo, f"{repo}/issues"]
    assert {links.nth(i).get_attribute("target") for i in range(3)} == {"_blank"}
    expect(page.get_by_text(re.compile(r"Checked (just now|\d+ s ago) · refreshes every 5 s"))).to_be_visible()
    look(page, "status-ok")
    cam.click()
    expect(page).to_have_url(re.compile(r"#/camera/Test%20Cam_Settings\.json$"))
    expect(nav(page, "Cameras")).to_have_attribute("aria-current", "page")


def test_status_says_what_needs_attention_and_what_to_do(bridge, page):
    gone = {**bridge.camera, "settings": "Gone_Settings.json", "name": "Gone", "connected": False,
            "source": {"online": False, "since": None}}
    slow = {**bridge.camera, "settings": "Slow_Settings.json", "name": "Slow"}
    stopped = {**bridge.camera, "settings": "Off_Settings.json", "name": "Off", "running": False}
    health = {"level": "bad", "container": container(go2rtc_up=False), "cameras": [
        camera_health("Gone", "Gone_Settings.json", connected=False, level="bad",
                      reasons=["High: nothing reaches Protect for 40 s"],
                      channels=[channel("High", False, "bad"), channel("Low", False, "bad")]),
        camera_health("Slow", "Slow_Settings.json", level="warn", reasons=["Medium: source reader 7 s without data"]),
        camera_health("Off", "Off_Settings.json", running=False),
    ]}
    answer(bridge, health, [gone, slow, stopped])
    page.goto(bridge.url)
    expect(overall(page)).to_have_attribute("data-level", "bad")
    expect(overall(page)).to_contain_text("Something is not working")
    expect(overall(page)).to_contain_text("3 things to look at below")
    expect(overall(page).locator(".figure")).to_have_text(["Cameras1/2connected to Protect · 1 stopped",
                                                           "Streams3/5sending to Protect", "Services4/5up"])
    expect(overall(page).locator(".figure b")).to_have_text(["1/2", "3/5", "4/5"])
    expect(page.locator("#protectLine")).to_have_text("Protect: 1 of 2 cameras connected")
    go2rtc = page.get_by_role("region", name="Container").locator("tbody tr").nth(1)
    expect(go2rtc.locator(".pill")).to_have_text("Down")
    expect(go2rtc).to_contain_text("Not reachable")
    expect(go2rtc).not_to_contain_text("go2rtc: not reachable")  # said once, under Needs attention
    expect(card(page, "Gone").locator(".pill")).to_have_text("Camera not answering")
    expect(card(page, "Gone").locator(".camfig-v")).to_have_text(["0/2", "5.1 fps", "–"])
    expect(card(page, "Off").locator(".pill")).to_have_text("Stopped")
    expect(card(page, "Off").locator(".camfig-v")).to_have_text(["–", "–", "–"])
    items = page.get_by_role("region", name="Needs attention").locator("li")
    expect(items).to_have_count(3)
    expect(items.nth(0)).to_contain_text("go2rtc: not reachable")
    expect(items.nth(0)).to_contain_text("go2rtc runs inside this container")
    expect(items.nth(0).get_by_role("link")).to_have_attribute("href", "#/logs")
    expect(items.nth(1).locator(".pill")).to_have_text("Problem")
    expect(items.nth(1)).to_contain_text("Gone: High: nothing reaches Protect for 40 s")
    expect(items.nth(1)).to_contain_text(HELP_GONE)
    expect(items.nth(2).locator(".pill")).to_have_text("Warning")
    expect(items.nth(2).get_by_role("link", name="Open Slow")).to_have_attribute("href", "#/camera/Slow_Settings.json")
    look(page, "status-problems")


def test_old_links_and_the_cameras_route(bridge, page):
    answer(bridge)
    for old in ("#/health", "#/catalogue", "#/catalogue/some-item"):
        page.goto(f"{bridge.url}{old}")
        expect(page.get_by_role("heading", name="Status", exact=True)).to_be_visible()
        expect(nav(page, "Status")).to_have_attribute("aria-current", "page")
        expect(page.locator("iframe")).to_have_count(0)
    page.goto(f"{bridge.url}#/cameras")
    expect(page.get_by_role("heading", name="Cameras", exact=True)).to_be_visible()
    expect(nav(page, "Cameras")).to_have_attribute("aria-current", "page")
    expect(page.get_by_role("link", name="Test Cam", exact=True)).to_be_visible()
    page.get_by_role("link", name="Add camera").click()
    expect(page).to_have_url(re.compile(r"#/add$"))
    expect(nav(page, "Cameras")).to_have_attribute("aria-current", "page")


def test_a_poll_keeps_the_focus_on_a_camera_card(bridge, page):
    health = answer(bridge)
    page.goto(bridge.url)
    cam = card(page, "Test Cam")
    expect(cam.locator(".pill")).to_have_text("Connected")
    cam.focus()
    health["cameras"][0]["protect"]["connectedFor"] = 9000  # the card changes, the focus stays
    page.wait_for_timeout(5600)  # a poll passes
    expect(cam.locator(".camfig-v").nth(2)).to_have_text("2 h 30 min")
    expect(cam).to_be_focused()


def test_status_when_the_health_check_fails_and_comes_back(bridge, page):
    answer(bridge)
    get = bridge.get
    bridge.get = lambda path: (500, {"detail": "It broke"}) if path == "/api/bridge/health" else get(path)
    page.goto(bridge.url)
    banner = page.get_by_role("alert")  # one banner says it, with what to do (DESIGN.md rule 3)
    expect(banner).to_contain_text("The Bridge's health check does not answer")
    expect(banner).to_contain_text("It broke. The page tries again every 5 s; the logs may say why.")
    expect(banner.get_by_role("link", name="Open logs")).to_have_attribute("href", "#/logs")
    expect(overall(page).locator(".figure b")).to_have_text(["–", "–", "–"])
    expect(page.get_by_role("region", name="Container")).to_contain_text("The services show here again when the health check answers.")
    expect(page.locator("#protectLine")).to_have_text("Protect connected")  # from the camera list
    expect(page.get_by_role("region", name="Needs attention")).to_have_count(0)
    expect(page.get_by_text("The cameras show here again when the health check answers.")).to_be_visible()
    look(page, "status-health-fails")
    bridge.get = get
    expect(overall(page).locator("strong")).to_have_text("Running", timeout=8000)  # the next poll
    expect(page.get_by_role("alert")).to_have_count(0)
    expect(card(page, "Test Cam").locator(".pill")).to_have_text("Connected")
    expect(page.get_by_role("region", name="Container").locator("tbody tr")).to_have_count(5)


def test_status_with_the_sensors_module_on(bridge, page):
    bridge.switch("sensors", True)
    answer(bridge)
    get = bridge.get
    bridge.get = lambda path: (200, {"devices": [{"id": "d1", "state": "connected", "entities": [{}, {}]}]}) \
        if path == "/api/esphome" else (200, {"rules": [{"id": "r1"}], "history": [], "settings": {}}) \
        if path == "/api/esphome/alarms" else get(path)
    page.goto(bridge.url)
    sensors = page.get_by_role("region", name="Sensors")
    expect(sensors.locator(".sumrow")).to_have_text(["ESPHome devices1 of 1 connected · 2 entities",
                                                     "Alarm webhooks1 rule · last sent never"])
    expect(sensors.get_by_role("link", name="Open")).to_have_attribute("href", "#/sensors")
    expect(page.get_by_role("region", name="Modules").locator(".sumrow").first).to_have_text("SensorsRunning")
    expect(page.get_by_role("region", name="Container").locator("tbody tr").first).to_contain_text("modules: Sensors")


def test_status_of_a_new_install(bridge, page):
    answer(bridge, {"level": "ok", "container": container(), "cameras": []}, [])
    page.goto(bridge.url)
    expect(overall(page)).to_contain_text("No cameras yet")
    expect(overall(page)).to_contain_text("Add a camera to get started")
    expect(page.locator("#protectLine")).to_have_text("Protect: no cameras yet")
    page.get_by_role("link", name="Add a camera").click()
    expect(page).to_have_url(re.compile(r"#/add$"))
    page.go_back()
    expect(overall(page)).to_be_visible()
    look(page, "status-new-install")


@pytest.mark.parametrize("width", [390])
def test_status_fits_a_phone(bridge, page, width):
    answer(bridge)
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(bridge.url)
    expect(card(page, "Test Cam")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth") <= width
    box = page.get_by_role("region", name="Container").locator(".tablewrap")
    assert box.evaluate("el => el.scrollWidth > el.clientWidth")  # the table scrolls inside its own box
