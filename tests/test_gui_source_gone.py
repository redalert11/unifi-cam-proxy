"""A camera that is not answering, and its picture (Web/static/bridge/), in a real browser against the stand-in
server of test_gui_modules.py. Skipped, and run, like that file. `source` is as docs/source-health.md says."""
import re
import time

import pytest

from test_gui_modules import CAM, bridge, browser, camera_url, expect, look, page  # noqa: F401 (fixtures)

SINCE = int(time.mktime((2026, 3, 4, 14, 5, 0, 0, 0, -1)))  # in the browser's own time zone
STATE = "Camera not answering"
HELP = "Check the camera's power and network. The Bridge reconnects by itself when the camera answers again."
NO_SNAPSHOT = "No snapshot available for this stream"
COLOURS = {"0": "#345a7a", "1": "#5a7a34"}


class Frames:
    """GET /frame: `mode` is "ok", "fail" (the Bridge's 502) or "hang" (no answer until release())."""

    def __init__(self):
        self.mode, self.asked, self.held = "ok", [], []

    def picture(self, route):
        colour = COLOURS[route.request.url.split("channel=")[1][0]]
        route.fulfill(content_type="image/svg+xml", body=f'<svg xmlns="http://www.w3.org/2000/svg" width="640" '
                      f'height="360"><rect width="640" height="360" fill="{colour}"/></svg>')

    def __call__(self, route):
        self.asked.append(route.request.url)
        if self.mode == "ok":
            self.picture(route)
        elif self.mode == "fail":
            route.fulfill(status=502, json={"detail": "snapshot failed: 500 Server Error"})
        else:
            self.held.append(route)

    def release(self):
        while self.held:
            self.picture(self.held.pop())


@pytest.fixture
def frames(bridge, page):  # noqa: F811
    bridge.camera["channels"] = [{"channel": 0, "label": "High", "source": "cam_high", "width": 1920, "height": 1080},
                                 {"channel": 1, "label": "Medium", "source": "cam_medium", "width": 1280, "height": 720}]
    answer = Frames()
    page.route("**/frame?*", answer)
    return answer


def gone(bridge, since=SINCE):  # noqa: F811
    bridge.camera.update(connected=False, source={"online": False, "since": since})


def back(bridge):  # noqa: F811
    bridge.camera.update(connected=True, source={"online": True, "since": None})


def picture(page):  # noqa: F811
    return page.locator(".preview img")


def test_overview_tells_the_states_apart(bridge, page):  # noqa: F811
    base = {**bridge.camera, "connected": False}
    cams = [{**base, "settings": f"{name}_Settings.json", "name": name, **more} for name, more in {
        "Gone": {"source": {"online": False, "since": SINCE}},
        "Gone unknown since": {"source": {"online": False, "since": None}},
        "Gone before Protect noticed": {"connected": True, "source": {"online": False, "since": SINCE}},
        "Connecting": {"source": {"online": True, "since": None}},
        "Fine": {"connected": True, "source": {"online": True, "since": None}},
        "Older Bridge": {"connected": True},
        "Stopped": {"running": False},
    }.items()]
    bridge.get = lambda path, get=bridge.get: (200, {"cameras": cams, "adoption_slot": None}) if path == "/api/cameras" else get(path)
    page.goto(f"{bridge.url}#/cameras")
    row = lambda name: page.locator("tbody tr").filter(has=page.get_by_role("link", name=name, exact=True))  # noqa: E731
    for name in ("Gone", "Gone unknown since", "Gone before Protect noticed"):
        expect(row(name).locator(".pill:visible")).to_have_text(STATE)
    expect(row("Gone").locator(".wideonly")).to_have_text(re.compile(r"since .*\b4\b.*05"))
    expect(row("Gone unknown since").locator(".wideonly")).to_have_text(STATE)
    for name, state in {"Connecting": "Connecting", "Fine": "Connected", "Older Bridge": "Connected", "Stopped": "Stopped"}.items():
        expect(row(name).locator(".pill")).to_have_text(state)
    look(page, "overview-gone")  # ends at 390 px
    state = row("Gone").locator(".pill:visible")
    expect(state).to_have_text(STATE)
    box = state.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= 390


def test_camera_page_while_gone_and_back_by_itself(bridge, page, frames):  # noqa: F811
    back(bridge)
    page.goto(camera_url(bridge))
    expect(picture(page)).to_be_visible()
    expect(page.get_by_text(STATE)).to_have_count(0)
    look(page, "camera-online")
    gone(bridge)
    expect(page.locator(".headrow .pill").first).to_have_text(STATE)
    expect(page.get_by_role("status").filter(has_text=HELP)).to_be_visible()
    expect(picture(page)).to_have_count(0)
    expect(page.locator(".preview")).to_contain_text(f"{STATE} since")
    expect(page.locator(".preview")).to_contain_text(HELP)
    expect(page.get_by_text("Snapshot refreshes every 5 s")).to_be_hidden()
    look(page, "camera-gone")
    asked = len(frames.asked)
    page.get_by_role("button", name="Medium").click()
    page.wait_for_timeout(5500)  # a snapshot turn passes
    assert len(frames.asked) == asked
    expect(picture(page)).to_have_count(0)
    back(bridge)
    expect(picture(page)).to_be_visible()
    assert "channel=1" in frames.asked[-1]
    expect(page.get_by_text(STATE)).to_have_count(0)
    expect(page.get_by_text(HELP)).to_have_count(0)


def test_snapshot_that_arrives_after_the_camera_went_is_not_shown(bridge, page, frames):  # noqa: F811
    frames.mode = "hang"
    # not "load": the held snapshot can start before the page's load event (the fonts load first) and would hold it
    page.goto(camera_url(bridge), wait_until="domcontentloaded")
    expect(page.get_by_role("button", name="High")).to_be_visible()
    gone(bridge)
    expect(page.locator(".preview")).to_contain_text(STATE)
    frames.release()
    page.wait_for_timeout(500)
    expect(picture(page)).to_have_count(0)
    expect(page.locator(".preview")).to_contain_text(STATE)


def test_failed_snapshot_takes_the_last_one_away(bridge, page, frames):  # noqa: F811
    """Also on a Bridge that does not send `source`."""
    page.goto(camera_url(bridge))
    expect(picture(page)).to_be_visible()
    frames.mode = "fail"
    expect(page.locator(".preview")).to_contain_text(NO_SNAPSHOT, timeout=8000)
    expect(picture(page)).to_have_count(0)
    expect(page.locator(".headrow .pill").first).to_have_text("Connected")
    look(page, "camera-snapshot-failed")
    frames.mode = "ok"
    expect(picture(page)).to_be_visible(timeout=8000)


def test_snapshot_that_never_comes_takes_the_last_one_away(bridge, page, frames):  # noqa: F811
    page.goto(camera_url(bridge))
    expect(picture(page)).to_be_visible()
    frames.mode = "hang"
    expect(page.locator(".preview")).to_contain_text(NO_SNAPSHOT, timeout=20000)
    expect(picture(page)).to_have_count(0)
    frames.release()  # too late
    page.wait_for_timeout(300)
    expect(picture(page)).to_have_count(0)


def test_other_stream_with_the_keyboard_never_shows_the_last_streams_picture(bridge, page, frames):  # noqa: F811
    page.goto(camera_url(bridge))
    expect(picture(page)).to_be_visible()
    frames.mode = "hang"
    medium = page.get_by_role("button", name="Medium")
    medium.focus()
    page.keyboard.press("Enter")
    expect(medium).to_have_attribute("aria-pressed", "true")
    expect(medium).to_be_focused()
    expect(page.get_by_role("button", name="High")).to_have_attribute("aria-pressed", "false")
    expect(page.locator(".preview")).to_have_text("Loading snapshot…")
    frames.release()
    expect(picture(page)).to_have_attribute("src", frames.asked[-1].split(bridge.url.rstrip("/"))[1])
    assert "channel=1" in frames.asked[-1]


def test_keyboard_focus_stays_while_the_pages_refresh(bridge, page, frames):  # noqa: F811
    gone(bridge)
    page.goto(f"{bridge.url}#/cameras")
    link = page.get_by_role("link", name="Open Test Cam")  # the list has only Open (docs/gui-refresh.md, "Cameras")
    link.focus()
    page.wait_for_timeout(3500)  # a poll passes
    expect(link).to_be_focused()
    page.goto(camera_url(bridge))
    stop = page.get_by_role("button", name="Stop", exact=True)
    stop.focus()
    page.wait_for_timeout(3500)
    expect(stop).to_be_focused()


def test_camera_page_buttons_come_back_after_an_action_and_a_failed_poll(bridge, page):  # noqa: F811
    """Start, Stop and Restart are on the camera page only. Its buttons are redrawn only on a change: they must
    come back when nothing else changed, and a failed health poll leaves them alone."""
    page.goto(camera_url(bridge))
    conn = page.locator("section[aria-labelledby=conn-h]")
    buttons = conn.locator(".camactions button")
    expect(buttons).to_have_text(["Stop", "Restart", "Remove"])
    bridge.go.clear()  # the POST waits
    conn.get_by_role("button", name="Restart").click()
    expect(buttons).to_have_text(["Stop", "Working…", "Remove"])
    for i in range(3):
        expect(buttons.nth(i)).to_be_disabled()
    bridge.go.set()
    expect(buttons).to_have_text(["Stop", "Restart", "Remove"])
    for i in range(3):
        expect(buttons.nth(i)).to_be_enabled()
    expect(page.locator("#toast")).to_have_text("Test Cam: restarted, settings re-synced with Protect")
    assert bridge.posts[-1][0] == f"/api/cameras/{CAM}/restart"
    get = bridge.get
    bridge.get = lambda path: (500, {"detail": "It broke"}) if path == "/api/bridge/health" else get(path)
    page.wait_for_timeout(5500)  # a health poll fails
    bridge.get = get
    expect(conn.get_by_role("button", name="Stop", exact=True)).to_be_enabled()
    expect(conn.get_by_role("button", name="Restart")).to_be_enabled()
