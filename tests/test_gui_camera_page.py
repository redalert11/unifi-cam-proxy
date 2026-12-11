"""The camera page (#/camera/<file>) of Web/static/bridge/ (docs/gui-refresh.md, step 4): a header with the name, the
state and what the camera is, and the tabs Overview, Settings, Streams and Logs. In a real browser against the
stand-in server of test_gui_modules.py; skipped, and run, like that file (GUI_SHOTS=<folder> saves screenshots).

Example addresses only (192.0.2.x, 00:00:5E:00:53:xx)."""
import re
from datetime import datetime, timedelta

import pytest

from test_gui_modules import CAM, bridge, browser, camera_url, expect, look, nav, page  # noqa: F401 (fixtures)

MAC = "00005E0053AA"
OTHER = "00005E0053BB"
TABS = ["Overview", "Settings", "Streams", "Logs"]


def at(minutes_ago):
    return f"{datetime.now() - timedelta(minutes=minutes_ago):%H:%M:%S}"


@pytest.fixture
def cam(bridge):  # noqa: F811
    """A connected RTSP camera with three streams, the health answer, its kind and its own log. Returns the GETs."""
    bridge.camera.update(mac="00:00:5E:00:53:AA", host="192.0.2.10", firmware="4.69.55", channels=[
        {"channel": 0, "label": "High", "source": "cam_high", "width": 1920, "height": 1080, "fps": 15, "bitrate": 4000000, "codec": "h264"},
        {"channel": 1, "label": "Medium", "source": "cam_medium", "width": 1280, "height": 720, "fps": 15, "bitrate": 2000000, "codec": "h264"},
        {"channel": 2, "label": "Low", "source": "cam_low", "width": 640, "height": 360, "fps": 15, "bitrate": 300000, "codec": "h264"}],
        frigate={"enabled": True, "detectStream": "Medium"})
    bridge.health = {"cameras": [{"settings": CAM, "protect": {"connectedFor": 300, "lastMessageAgo": 2, "connects": 1}, "channels": [
        {"label": "High", "level": "ok", "text": "sending · last write 0 s ago", "reasons": []},
        {"label": "Medium", "level": "ok", "text": "sending · last write 0 s ago", "reasons": []},
        {"label": "Low", "level": "warn", "text": "waiting for Protect to open it", "reasons": ["Low: waiting for Protect to open it"]}]}]}
    bridge.info = {"cameras": [{"settings": CAM, "sourceKind": "rtsp"}]}
    bridge.unifi = {
        "main": [f"{at(50)} INFO main: Started: 2 cameras"],
        f"wss.{MAC}": [f"{at(40)} WARNING wss.{MAC}: Protect connection lost, retrying in 5 s",
                       f"{at(10)} INFO wss.{MAC}: Protect connection: connected"],
        f"wss.{MAC}.tcp_in": [f"{at(20)} DEBUG wss.{MAC}.tcp_in: ChangeVideoSettings"],
        f"wss.{OTHER}": [f"{at(5)} ERROR wss.{OTHER}: the other camera's line"],
    }
    seen = []
    get = bridge.get

    def answers(path):
        query = {k: v[0] for k, v in bridge.request.query.items()}
        seen.append((path, query))
        if path == "/api/bridge/health":
            return 200, bridge.health
        if path == "/api/bridge/cameras":
            return 200, bridge.info
        if path == "/api/frigate/status":
            return 200, {"available": True, "websocket": True, "cameras": {}}
        if path == "/api/unifi/logs/sources":
            return 200, {"sources": sorted(s for s in bridge.unifi if s.startswith(query.get("prefix", "")))}
        if path == "/api/unifi/logs":
            return 200, {"source": query["source"], "lines": bridge.unifi.get(query["source"], [])}
        return get(path)
    bridge.get = answers
    return seen


def tab(page, name):
    return page.get_by_role("navigation", name="Camera").get_by_role("link", name=name, exact=True)


def panel(page, name):
    return page.locator(f"[data-panel={name.lower()}]")


def test_header_tabs_and_overview(bridge, page, cam):  # noqa: F811
    page.goto(camera_url(bridge))
    expect(page.get_by_role("heading", name="Test Cam", level=1)).to_be_visible()
    expect(page.locator(".headrow .pill").first).to_have_text("Connected")
    expect(page.locator(".camhead")).to_contain_text("for 5 min")
    expect(page.locator(".camhead .subline")).to_have_text("RTSP camera at 192.0.2.10, shown in Protect as G4 Dome")
    expect(page.get_by_role("navigation", name="Camera").get_by_role("link")).to_have_text(TABS)
    expect(tab(page, "Overview")).to_have_attribute("aria-current", "page")
    expect(nav(page, "Cameras")).to_have_attribute("aria-current", "page")
    expect(page).to_have_title("Test Cam · UniFi Bridge")
    for heading in ("Protect connection", "PTZ", "Audio", "Frigate detections", "Simulate events", "Video player"):
        expect(page.get_by_role("heading", name=heading, exact=True)).to_be_visible()
    conn = page.locator("section[aria-labelledby=conn-h]")
    expect(conn).to_contain_text("Connected for 5 min")
    expect(conn).to_contain_text("Last message2 s ago")
    expect(conn).to_contain_text("00:00:5E:00:53:AA")
    for button in ("Stop", "Restart", "Remove"):
        expect(conn.get_by_role("button", name=button, exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name="Streams to Protect")).to_be_hidden()
    look(page, "camera-overview")


TALKBACK = {
    "available": "Available: Protect's talk button plays on the camera's speaker",
    "none": "Not available: the camera's source has no talk-back track",
    "off": "Off in this camera's settings (talkback.enabled)",
    "unknown": "Not known yet: the Bridge checks when the camera connects to Protect",
}


@pytest.mark.parametrize("state", list(TALKBACK))
def test_audio_card_says_whether_talk_back_works(bridge, page, cam, state):  # noqa: F811
    """audio.talkback of the detail answer (Web/bridge_api.py talkback_state, docs/talkback.md)."""
    bridge.camera["audio"] = {"mic": True, "speaker": state == "available", "talkback": state}
    page.goto(camera_url(bridge))
    rows = page.locator("section[aria-labelledby=audio-h] li")
    expect(rows).to_have_text(["MicrophoneCamera audio (AAC + Opus)", f"Talk-back{TALKBACK[state]}"])
    expect(page.locator("section[aria-labelledby=audio-h]")).not_to_contain_text("Phase 4")
    if state == "available":
        look(page, "camera-audio-talkback")


def test_audio_card_from_a_bridge_without_the_talkback_field(bridge, page, cam):  # noqa: F811
    bridge.camera["audio"] = {"mic": False, "speaker": True}
    page.goto(camera_url(bridge))
    expect(page.locator("section[aria-labelledby=audio-h] li").nth(1)).to_have_text(f"Talk-back{TALKBACK['available']}")


def test_tabs_switch_in_place_and_keep_the_focus(bridge, page, cam):  # noqa: F811
    page.goto(camera_url(bridge))
    expect(page.locator(".headrow .pill").first).to_have_text("Connected")
    page.evaluate("document.querySelector('.campage').dataset.mark = 'same page'")
    streams = tab(page, "Streams")
    streams.focus()
    page.keyboard.press("Enter")
    expect(page).to_have_url(re.compile(r"#/camera/Test%20Cam_Settings\.json/streams$"))
    expect(streams).to_have_attribute("aria-current", "page")
    expect(tab(page, "Overview")).to_have_attribute("aria-current", "false")
    expect(streams).to_be_focused()
    expect(page).to_have_title("Test Cam · Streams · UniFi Bridge")
    expect(panel(page, "overview")).to_be_hidden()
    page.wait_for_timeout(3500)  # a poll passes
    expect(streams).to_be_focused()
    page.go_back()
    expect(tab(page, "Overview")).to_have_attribute("aria-current", "page")
    expect(panel(page, "overview")).to_be_visible()
    assert page.evaluate("document.querySelector('.campage').dataset.mark") == "same page"


def test_streams_tab(bridge, page, cam):  # noqa: F811
    page.goto(f"{camera_url(bridge)}/streams")
    rows = panel(page, "streams").locator("tbody tr")
    expect(rows).to_have_count(3)
    expect(rows.nth(0)).to_contain_text("High")
    expect(rows.nth(0)).to_contain_text("1920×1080")
    expect(rows.nth(0)).to_contain_text("4 Mb/s")
    expect(rows.nth(0)).to_contain_text("Sending · last write 0 s ago")
    expect(rows.nth(2)).to_contain_text("Low: waiting for Protect to open it")
    expect(panel(page, "streams")).to_contain_text("Frigate detects on the Medium stream.")
    expect(page.locator(".preview")).to_be_hidden()
    look(page, "camera-streams")
    bridge.health = {"cameras": []}  # the health check no longer knows the camera
    expect(rows.nth(0)).not_to_contain_text("Sending", timeout=8000)


def test_settings_tab_says_it_comes_later(bridge, page, cam):  # noqa: F811
    page.goto(f"{camera_url(bridge)}/settings")
    settings = panel(page, "settings")
    expect(settings.get_by_role("heading", name="Settings come in a later version")).to_be_visible()
    expect(settings).to_contain_text("every setting Protect has for Test Cam")
    expect(settings).to_contain_text("change the camera's settings in Protect")
    expect(page).to_have_title("Test Cam · Settings · UniFi Bridge")
    expect(page.locator(".camhead")).to_contain_text("for 5 min")
    look(page, "camera-settings")


def test_unknown_tab_opens_the_overview(bridge, page, cam):  # noqa: F811
    page.goto(f"{camera_url(bridge)}/nonsense")
    expect(tab(page, "Overview")).to_have_attribute("aria-current", "page")
    expect(page.get_by_role("heading", name="Protect connection")).to_be_visible()


def test_logs_tab_shows_only_this_cameras_lines(bridge, page, cam):  # noqa: F811
    page.goto(camera_url(bridge))
    expect(page.locator(".headrow .pill").first).to_have_text("Connected")
    page.wait_for_timeout(500)
    assert not [p for p, _ in cam if p.startswith("/api/unifi/logs")], "the log is read while its tab is not shown"
    tab(page, "Logs").click()
    lines = panel(page, "logs").locator(".logtable tbody tr")
    expect(lines).to_have_count(3)
    expect(lines.nth(0)).to_contain_text("Protect connection: connected")
    expect(lines.nth(0).locator(".logsrc")).to_have_text("Protect link")
    expect(lines.nth(1).locator(".logsrc")).to_have_text("From Protect")
    expect(lines.nth(1).locator(".logmsg")).to_have_text("ChangeVideoSettings")
    expect(panel(page, "logs")).not_to_contain_text("the other camera's line")
    expect(panel(page, "logs")).not_to_contain_text("Started: 2 cameras")
    asked = {q.get("source") for p, q in cam if p == "/api/unifi/logs"}
    assert asked == {f"wss.{MAC}", f"wss.{MAC}.tcp_in"}
    look(page, "camera-logs")
    page.get_by_role("button", name="Warnings and errors").click()
    expect(lines).to_have_count(1)
    expect(lines.nth(0).locator(".loglevel")).to_have_text("WARN")
    page.get_by_role("searchbox", name="Search the logs").fill("nothing like this")
    expect(panel(page, "logs").get_by_text("No lines match.")).to_be_visible()
    page.get_by_role("searchbox", name="Search the logs").fill("")
    page.get_by_role("button", name="All levels").click()
    with page.expect_download() as wait:
        panel(page, "logs").get_by_role("button", name="Download").click()
    download = wait.value
    assert re.fullmatch(r"Test_Cam-log-\d{8}-\d{6}\.txt", download.suggested_filename)
    text = open(download.path(), encoding="utf-8").read()
    assert "Protect connection: connected" in text and "the other camera's line" not in text
    expect(panel(page, "logs").get_by_role("link", name="All logs")).to_have_attribute("href", "#/logs")


def test_logs_tab_of_a_camera_without_a_mac(bridge, page, cam):  # noqa: F811
    bridge.camera.pop("mac")
    page.goto(f"{camera_url(bridge)}/logs")
    expect(panel(page, "logs")).to_contain_text("This camera has no MAC address yet, so it has no log of its own.")
    expect(panel(page, "logs")).to_contain_text("No log lines yet.")


def test_simulated_camera_says_so(bridge, page, cam):  # noqa: F811
    bridge.info = {"cameras": [{"settings": CAM, "sourceKind": "player"}]}
    bridge.camera.pop("host")
    page.goto(camera_url(bridge))
    expect(page.locator(".camhead .subline")).to_have_text("Test camera (video player), shown in Protect as G4 Dome")


def test_buttons_stop_restart_and_remove(bridge, page, cam):  # noqa: F811
    post = bridge.post

    def answers(path, query, body):
        if path in (f"/api/cameras/{CAM}/stop", f"/api/cameras/{CAM}/restart", f"/api/cameras/{CAM}"):
            bridge.posts.append((path, query, body))
            if path.endswith("/stop"):
                bridge.camera.update(running=False, connected=False)
            return 200, {"ok": True}
        return post(path, query, body)
    bridge.post = answers
    page.goto(camera_url(bridge))
    conn = page.locator("section[aria-labelledby=conn-h]")
    conn.get_by_role("button", name="Restart").click()
    expect(page.locator("#toast")).to_have_text("Test Cam: restarted, settings re-synced with Protect")
    conn.get_by_role("button", name="Stop", exact=True).click()
    expect(conn.get_by_role("button", name="Start", exact=True)).to_be_visible()
    expect(conn.get_by_role("button", name="Restart")).to_have_count(0)
    expect(page.locator(".headrow .pill").first).to_have_text("Stopped")
    look(page, "camera-stopped")
    page.once("dialog", lambda d: d.accept())
    conn.get_by_role("button", name="Remove").click()
    expect(page).to_have_url(re.compile(r"#/cameras$"))
    assert [(p, bridge.verbs[i]) for i, (p, _, _) in enumerate(bridge.posts)] == [
        (f"/api/cameras/{CAM}/restart", "POST"), (f"/api/cameras/{CAM}/stop", "POST"), (f"/api/cameras/{CAM}", "DELETE")]


def test_clip_picker_is_a_button_with_the_chosen_name(bridge, page, cam):  # noqa: F811
    """Clips (DESIGN.md §4): no bare native file input; "Choose clip…" opens it and the chosen name shows next to it."""
    sent = []

    def put(route):
        sent.append((route.request.method, route.request.url, route.request.post_data_buffer))
        route.fulfill(status=200, content_type="application/json", body='{"name": "drive.mp4"}')
    page.route("**/api/sim/clips/*", put)
    page.goto(camera_url(bridge))
    player = page.locator(".filepick")
    expect(player.locator("input[type=file]")).to_be_hidden()
    expect(player.locator("input[type=file]")).to_have_attribute("accept", ".mp4")
    choose = player.get_by_role("button", name="Choose clip…")
    expect(choose).to_be_visible()
    expect(player).to_contain_text("No clip chosen")
    with page.expect_file_chooser() as chooser:
        choose.focus()
        page.keyboard.press("Enter")  # keyboard opens the picker too
    chooser.value.set_files({"name": "drive.mp4", "mimeType": "video/mp4", "buffer": b"\x00\x00\x00\x18ftypmp42"})
    expect(player.locator(".mono")).to_have_text("drive.mp4")
    look(page, "camera-clip-picker")
    player.get_by_role("button", name="Upload").click()
    expect(page.locator("#toast")).to_contain_text("Uploaded drive.mp4")
    assert sent == [("PUT", f"{bridge.url}api/sim/clips/drive.mp4", b"\x00\x00\x00\x18ftypmp42")]
