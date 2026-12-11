"""The Cameras list (#/cameras) and the Add camera wizard (#/add) of Web/static/bridge/ (docs/gui-refresh.md), in a
real browser against the stand-in server of test_gui_modules.py. Skipped, and run, like that file (GUI_SHOTS=<folder>
saves screenshots). The answers have the shapes of GET /api/cameras, GET /api/bridge/health (Web/bridge_health.py),
GET /api/bridge/cameras (Web/bridge_api.py) and the onboarding API (Web/onboarding_api.py)."""
import re

from test_gui_modules import CAM, bridge, browser, expect, look, nav, page  # noqa: F401 (fixtures)
from test_gui_status import camera_health, channel, container

SIM = "SIM_Settings.json"
NEW = "0000005E0053AA_Settings.json"


def info(settings, kind, heights=(1080, 720, 360), mic=False, speaker=False, frigate=True, model="G4 Dome"):
    return {"settings": settings, "model": model, "sourceKind": kind, "audio": {"mic": mic, "speaker": speaker},
            "frigate": {"enabled": frigate}, "channels": [{"label": label, "height": h} for label, h in zip(("High", "Medium", "Low"), heights)]}


def serve(bridge, cameras, health=None, infos=None, slot=None):
    """Make the stand-in Bridge answer with these cameras; health or infos None: that endpoint is missing (404)."""
    get = bridge.get

    def answers(path):
        if path == "/api/cameras":
            return 200, {"cameras": cameras, "adoption_slot": slot}
        if path == "/api/bridge/health" and health is not None:
            return 200, health
        if path == "/api/bridge/cameras" and infos is not None:
            return 200, {"cameras": infos}
        return get(path)
    bridge.get = answers


def three(bridge):
    sim = {**bridge.camera, "settings": SIM, "name": "SIM-01"}
    stopped = {"settings": "Porch_Settings.json", "name": "Porch", "model": "G4 Bullet", "running": False, "adopted": True,
               "last_error": "adoption slot is busy with Lobby"}
    cams = [bridge.camera, sim, stopped]
    health = {"level": "ok", "container": container(), "cameras": [
        camera_health(),
        {**camera_health("SIM-01", SIM, channels=[channel("High"), channel("Medium", False, "bad"), channel("Low")]),
         "protect": {"level": "ok", "connected": True, "connectedFor": 2100}},
        camera_health("Porch", "Porch_Settings.json", running=False),
    ]}
    infos = [info(CAM, "tapo", (1296, 720, 360), mic=True, speaker=True, model="G4 PTZ"), info(SIM, "player"),
             info("Porch_Settings.json", "rtsp", (1080, 480), frigate=False, model="G4 Bullet")]
    serve(bridge, cams, health, infos)


def row(page, name):
    return page.locator("tbody tr").filter(has=page.get_by_role("link", name=name, exact=True))


def test_cameras_list_shows_each_camera(bridge, page):
    three(bridge)
    page.goto(f"{bridge.url}#/cameras")
    expect(nav(page, "Cameras")).to_have_attribute("aria-current", "page")
    expect(page.get_by_role("heading", name="Cameras", exact=True)).to_be_visible()
    expect(page.get_by_text("3 cameras · 2 connected to Protect", exact=True)).to_be_visible()
    table = page.get_by_role("region", name="Camera list")
    expect(table.locator("thead th")).to_have_text(["Camera", "Protect", "Streams", "Detection", "Source", "Actions"])
    cam = row(page, "Test Cam")
    expect(cam.locator("th")).to_have_text("Test CamShown as G4 Dome")
    expect(cam.locator("td").nth(0)).to_have_text("Connectedfor 1 h 44 min")
    expect(cam.locator("td").nth(1)).to_have_text("3 of 3 sending1296p · 720p · 360p")
    expect(cam.locator("td").nth(2)).to_have_text("5.1 fpsFrigate")
    expect(cam.locator("td").nth(3)).to_have_text("tapo://video, sound, talk-back")
    sim = row(page, "SIM-01")
    expect(sim.locator("th")).to_have_text("SIM-01Simulated camera · shown as G4 Dome")
    expect(sim.locator("td").nth(0)).to_have_text("Connectedfor 35 min")
    expect(sim.locator("td").nth(1)).to_have_text("2 of 3 sending1080p · 720p · 360p")
    expect(sim.locator("td").nth(3)).to_have_text("Video playerclips or test pattern")
    porch = row(page, "Porch")
    expect(porch.locator(".pill")).to_have_text("Failed")
    expect(porch.locator(".err")).to_have_text("adoption slot is busy with Lobby")
    expect(porch.locator("td").nth(1)).to_have_text("–1080p · 480p")
    expect(porch.locator("td").nth(2)).to_have_text("Off")
    expect(porch.locator("td").nth(3)).to_have_text("rtsp://video only")
    # Start, Stop, Restart and Remove are on the camera page only (docs/gui-refresh.md, "Cameras"); each row has Open.
    expect(table.get_by_role("button")).to_have_count(0)
    expect(table.locator(".rowactions")).to_have_text(["Open", "Open", "Open"])
    expect(porch.get_by_role("link", name="Open Porch")).to_have_attribute("href", "#/camera/Porch_Settings.json")
    expect(page.get_by_role("region", name="How cameras reach Protect")).to_be_visible()
    expect(page.get_by_role("region", name="No cameras yet")).to_be_hidden()
    look(page, "cameras-list")
    page.set_viewport_size({"width": 1280, "height": 900})
    cam.get_by_role("link", name="Open Test Cam").click()
    expect(page).to_have_url(re.compile(r"#/camera/Test%20Cam_Settings\.json$"))


def test_cameras_list_from_a_bridge_without_health_or_source(bridge, page):
    serve(bridge, [bridge.camera])
    page.goto(f"{bridge.url}#/cameras")
    cam = row(page, "Test Cam")
    expect(cam.locator(".pill")).to_have_text("Connected")
    expect(cam.locator("td").nth(1)).to_have_text("–")
    expect(cam.locator("td").nth(3)).to_have_text("–")
    expect(cam.get_by_role("link", name="Open Test Cam")).to_be_visible()


def test_cameras_list_says_which_camera_waits_for_adoption(bridge, page):
    waiting = {**bridge.camera, "settings": NEW, "name": "Lobby", "adopted": False, "connected": False}
    serve(bridge, [bridge.camera, waiting], slot=NEW)
    page.goto(f"{bridge.url}#/cameras")
    expect(page.get_by_text("2 cameras · 1 connected to Protect · Lobby is waiting for adoption")).to_be_visible()
    expect(row(page, "Lobby").locator(".pill")).to_have_text("Waiting for adoption")


def test_cameras_list_of_a_new_install(bridge, page):
    serve(bridge, [], {"level": "ok", "container": container(), "cameras": []}, [])
    page.goto(f"{bridge.url}#/cameras")
    empty = page.get_by_role("region", name="No cameras yet")
    expect(empty).to_be_visible()
    expect(page.get_by_role("region", name="Camera list")).to_be_hidden()
    look(page, "cameras-empty")
    page.set_viewport_size({"width": 1280, "height": 900})
    empty.get_by_role("link", name="Add your first camera").click()
    expect(page).to_have_url(re.compile(r"#/add$"))
    expect(page.get_by_role("heading", name="Add a camera")).to_be_visible()


def test_cameras_list_keeps_the_focus_while_figures_change(bridge, page):
    three(bridge)
    page.goto(f"{bridge.url}#/cameras")
    link = page.get_by_role("link", name="Open Test Cam")
    link.focus()
    health = bridge.get("/api/bridge/health")[1]
    health["cameras"][0]["protect"]["connectedFor"] = 9000
    expect(row(page, "Test Cam").locator("td").nth(0)).to_have_text("Connectedfor 2 h 30 min", timeout=8000)
    expect(link).to_be_focused()


# ---------- the wizard ----------
PROBE = {
    "kind": "onvif", "host": "192.0.2.41",
    "device": {"manufacturer": "Example", "model": "Cam 4K", "firmware": "1.0"},
    "profiles": [
        {"token": "main", "name": "Main stream", "uri": "rtsp://192.0.2.41:554/main", "encoding": "H264", "width": 2560, "height": 1440, "fps": 20},
        {"token": "sub", "name": "Sub stream", "uri": "rtsp://192.0.2.41:554/sub", "encoding": "H264", "width": 896, "height": 512, "fps": 15},
    ],
    "ptz": {"supported": True, "works": True, "port": 80, "path": "/onvif/ptz", "profile": "main"},
    "audioIn": {"supported": True, "encoding": "AAC", "sampleRate": 16000}, "audioOut": {}, "events": {}, "imaging": {},
    "inUse": [],
    "plan": {"channels": ["p:main", "p:sub"], "derive": [{"width": 640, "height": 360, "fps": 15}], "existing": [],
             "model": "UVC_G4_PTZ", "modelReason": "it can pan and tilt", "modelAlternatives": ["UVC_G4_DOME"],
             "ptz": True, "frigate": True, "mic": True, "warnings": []},
}
MODELS = ["UVC_G4_DOME", "UVC_G4_BULLET", "UVC_G4_PTZ"]


def onboarding(bridge, probe_error=None):
    """The onboarding API of the stand-in Bridge: a discovered camera, the probe above, and a camera that is adopted
    as soon as it starts."""
    get, post = bridge.get, bridge.post
    started = []

    def answers(path):
        if path == "/api/onboarding/discover":
            return 200, {"devices": [
                {"address": "192.0.2.41", "xaddr": "http://192.0.2.41/onvif/device_service", "name": "Cam 4K", "hardware": "Example Cam 4K", "inUse": []},
                {"address": "192.0.2.23", "name": "Tapo C210", "inUse": ["SIM-02"]}]}
        if path == "/api/unifi/camera-models":
            return 200, {"models": MODELS}
        if path.startswith("/api/flightcheck/"):
            return 200, {"summary": {"video": {"width": 1920, "height": 1080}}}
        if path == f"/api/cameras/{NEW}/detail":
            return 200, {"settings": NEW, "name": "Lobby", "running": bool(started), "adopted": bool(started), "connected": bool(started)}
        return get(path)

    def posts(path, query, body):
        if path == "/api/onboarding/probe":
            bridge.posts.append((path, query, body))
            return (422, {"detail": probe_error}) if probe_error else (200, PROBE)
        if path == "/api/onboarding/streams":
            bridge.posts.append((path, query, body))
            return 200, {"streams": [{"name": n, "role": r} for n, r in (("Lobby", "High"), ("Lobby_sub", "Medium"), ("Lobby_low", "Low"))]}
        if path == "/api/onboarding/settings":
            bridge.posts.append((path, query, body))
            return 200, {"filename": NEW, "mac": "00:00:5E:00:53:AA", "model": body["model"], "ptz": bool(body["ptz"]), "frigate": body["frigate"],
                         "channels": [{"label": "High", "stream": "Lobby", "width": 2560, "height": 1440}], "warnings": []}
        if path == f"/api/cameras/{NEW}/start":
            started.append(True)
            return 200, {"settings": NEW, "running": True}
        return post(path, query, body)
    bridge.get, bridge.post = answers, posts


def step(page):
    return page.get_by_role("list", name="Steps").locator('[aria-current="step"]')


def sent(bridge, path):
    return [body for p, _, body in bridge.posts if p == path]


def test_wizard_walks_through_five_steps(bridge, page):
    onboarding(bridge)
    page.goto(f"{bridge.url}#/add")
    expect(nav(page, "Cameras")).to_have_attribute("aria-current", "page")
    expect(page.get_by_role("list", name="Steps").locator("li")).to_have_text(
        [re.compile(rf"{i}.*{t}$") for i, t in enumerate(["Find the camera", "Streams", "Name and model", "Review", "Adopt in Protect"], 1)])
    expect(step(page)).to_contain_text("Find the camera")
    found = page.get_by_role("region", name="Found on your network")
    expect(found.locator("tbody tr")).to_have_count(2)
    expect(found.locator("tbody tr").nth(1)).to_contain_text("Already added as SIM-02")
    look(page, "add-1-find")
    page.set_viewport_size({"width": 1280, "height": 900})
    found.get_by_role("button", name="Use Cam 4K at 192.0.2.41").click()
    expect(page.get_by_label("Camera address (ONVIF)")).to_have_value("192.0.2.41")
    expect(page.get_by_label("User name (the camera's ONVIF account)")).to_be_focused()
    page.keyboard.type("admin")
    page.get_by_label("Password", exact=True).fill("example")
    page.get_by_role("button", name="Check the camera").click()

    expect(step(page)).to_contain_text("Streams")
    assert sent(bridge, "/api/onboarding/probe") == [
        {"address": "http://192.0.2.41/onvif/device_service", "username": "admin", "password": "example"}]
    expect(page.get_by_role("heading", name="What Cam 4K has")).to_be_focused()
    expect(page.get_by_label("High stream")).to_have_value("p:main")
    expect(page.get_by_label("Medium stream")).to_have_value("p:sub")
    expect(page.get_by_label("Low stream")).to_have_value("")
    expect(page.get_by_text("Make the missing Low by re-encoding the smallest stream to 640×360")).to_be_visible()
    look(page, "add-2-streams")
    page.set_viewport_size({"width": 1280, "height": 900})
    page.get_by_role("button", name="Next: name and model").click()

    expect(step(page)).to_contain_text("Name and model")
    expect(page.get_by_label("Camera name")).to_have_value("Cam_4K")
    page.get_by_label("Camera name").fill("Lobby")
    expect(page.get_by_role("combobox", name=re.compile("^Show in Protect as"))).to_have_value("UVC_G4_PTZ")
    expect(page.get_by_label("Pan / tilt from Protect (ONVIF main on port 80)")).to_be_checked()
    look(page, "add-3-name")
    page.set_viewport_size({"width": 1280, "height": 900})
    page.get_by_role("button", name="Next: review").click()

    expect(step(page)).to_contain_text("Review")
    review = page.locator("dl.kv")
    expect(review).to_contain_text("NameLobby")
    expect(review).to_contain_text("Shown in Protect asG4 PTZ")
    expect(review).to_contain_text("HighNew stream: Main stream (2560×1440 · H264 · 20 fps)")
    expect(review).to_contain_text("LowMade by the Bridge: 640×360")
    look(page, "add-4-review")
    page.set_viewport_size({"width": 1280, "height": 900})
    page.get_by_role("button", name="Create camera").click()

    expect(step(page)).to_contain_text("Adopt in Protect")
    streams = sent(bridge, "/api/onboarding/streams")[0]
    assert streams == {"name": "Lobby", "username": "admin", "password": "example", "tapoPassword": "",
                       "channels": [{"uri": "rtsp://192.0.2.41:554/main", "tapo": None}, {"uri": "rtsp://192.0.2.41:554/sub", "tapo": None}],
                       "derive": [{"width": 640, "height": 360, "fps": 15}]}
    settings = sent(bridge, "/api/onboarding/settings")[0]
    assert settings["name"] == "Lobby" and settings["model"] == "UVC_G4_PTZ" and settings["mic"] is True and settings["frigate"] is True
    assert [s["name"] for s in settings["streams"]] == ["Lobby", "Lobby_sub", "Lobby_low"]
    assert settings["ptz"] == {"host": "192.0.2.41", "port": 80, "path": "/onvif/ptz", "profile": "main", "username": "admin", "password": "example"}
    expect(page.get_by_text(NEW)).to_be_visible()
    look(page, "add-5-adopt")
    page.set_viewport_size({"width": 1280, "height": 900})
    page.get_by_role("button", name="Start and wait for adoption").click()
    expect(page.get_by_text("Adopted and connected")).to_be_visible()
    expect(page.get_by_role("link", name="Open Lobby")).to_have_attribute("href", f"#/camera/{NEW}")


def test_wizard_back_keeps_the_choices(bridge, page):
    onboarding(bridge)
    page.goto(f"{bridge.url}#/add")
    page.get_by_label("Stream addresses").fill("rtsp://192.0.2.41/one\nrtsp://192.0.2.41/two")
    page.get_by_role("button", name="Check the camera").click()
    expect(step(page)).to_contain_text("Streams")
    assert sent(bridge, "/api/onboarding/probe") == [{"urls": ["rtsp://192.0.2.41/one", "rtsp://192.0.2.41/two"]}]
    page.get_by_label("Low stream").select_option("p:sub")
    page.get_by_role("button", name="Next: name and model").click()
    page.get_by_role("button", name="Back").click()
    expect(page.get_by_label("Low stream")).to_have_value("p:sub")
    page.get_by_role("button", name="Back").click()
    expect(step(page)).to_contain_text("Find the camera")
    expect(page.get_by_label("Stream addresses")).to_have_value("rtsp://192.0.2.41/one\nrtsp://192.0.2.41/two")


def test_wizard_says_why_a_camera_could_not_be_read(bridge, page):
    onboarding(bridge, probe_error="the camera refused the user name or password")
    page.goto(f"{bridge.url}#/add")
    page.get_by_role("button", name="Check the camera").click()
    expect(page.get_by_text("Pick a camera or enter an address")).to_be_visible()
    page.get_by_label("Camera address (ONVIF)").fill("192.0.2.41")
    page.get_by_role("button", name="Check the camera").click()
    expect(page.get_by_role("status").filter(has_text="Could not read the camera: the camera refused the user name or password")).to_be_visible()
    expect(step(page)).to_contain_text("Find the camera")
    expect(page.get_by_role("button", name="Check the camera")).to_be_enabled()


def test_wizard_adds_a_simulated_camera(bridge, page):
    onboarding(bridge)
    page.goto(f"{bridge.url}#/add")
    page.get_by_role("button", name="Add a simulated camera").click()
    expect(step(page)).to_contain_text("Name and model")
    expect(page.get_by_label("Camera name")).to_have_count(0)
    expect(page.get_by_role("combobox", name=re.compile("^Show in Protect as"))).to_have_value("UVC_G4_DOME")
    page.get_by_role("button", name="Next: review").click()
    expect(page.locator("dl.kv")).to_contain_text("HighReuse go2rtc stream SIM_TestPattern")
    page.get_by_role("button", name="Create camera").click()
    expect(step(page)).to_contain_text("Adopt in Protect")
    assert sent(bridge, "/api/onboarding/streams") == []
    assert [s["name"] for s in sent(bridge, "/api/onboarding/settings")[0]["streams"]] == \
        ["SIM_TestPattern", "SIM_TestPattern_720", "SIM_TestPattern_360"]
