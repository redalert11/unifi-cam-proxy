"""The Logs page (#/logs) of Web/static/bridge/ (docs/gui-refresh.md): one view over the existing log endpoints with a
source filter, a level filter, search, pause and download, newest first. In a real browser against the stand-in
server of test_gui_modules.py; skipped, and run, like that file (GUI_SHOTS=<folder> saves screenshots).

The lines have the formats the Bridge writes: its in-memory buffers "HH:MM:SS LEVEL name: message"
(Unifi/utils/logging_utils.py), the web page log "YYYY-MM-DD HH:MM:SS [LEVEL] name: message" (Web/app.py) and go2rtc
under Frigate's s6 log "YYYY-MM-DD HH:MM:SS.nnnnnnnnn  HH:MM:SS.mmm WRN [module] message"."""
import re
from datetime import datetime, timedelta

from test_gui_modules import bridge, browser, expect, look, nav, page  # noqa: F401 (fixtures)

MAC = "00005E0053AA"


def at(minutes_ago):
    return datetime.now() - timedelta(minutes=minutes_ago)


def logs(bridge, fail=()):
    """The stand-in Bridge answers the log endpoints; a source in `fail` answers 500. Returns the GETs it saw."""
    bridge.camera["mac"] = "00:00:5E:00:53:AA"
    bridge.unifi = {
        "main": [f"{at(50):%H:%M:%S} INFO main: Started: 1 camera"],
        f"wss.{MAC}": [f"{at(40):%H:%M:%S} WARNING wss.{MAC}: Protect connection lost, retrying in 5 s",
                       f"{at(10):%H:%M:%S} INFO wss.{MAC}: Protect connection: connected"],
    }
    s6 = lambda t, level, text: f"{t:%Y-%m-%d %H:%M:%S}.123456789  {t:%H:%M:%S}.123 {level} {text}"  # noqa: E731
    bridge.go2rtc = [s6(at(55), "INF", "go2rtc version 1.9.9 linux/amd64"),
                     s6(at(30), "WRN", "[rtsp] stream=SIM-01_High read timeout")]
    bridge.web = [f"{at(58):%Y-%m-%d %H:%M:%S} [INFO] uvicorn: Bridge page ready on port 8000",
                  f"{at(20):%Y-%m-%d %H:%M:%S} [ERROR] Web.app: Snapshot failed",
                  "Traceback (most recent call last):",
                  "ValueError: no picture"]
    seen = []
    get = bridge.get

    def answers(path):
        seen.append(path)
        name = {"/api/unifi/logs/sources": "bridge", "/api/unifi/logs": "bridge", "/api/go2rtc/logs": "go2rtc", "/api/web/logs": "web"}.get(path)
        if name in fail:
            return 500, {"detail": "It broke"}
        if path == "/api/unifi/logs/sources":
            return 200, {"sources": sorted(bridge.unifi)}
        if path == "/api/unifi/logs":
            assert bridge.request.query["lines"] == ["500"]
            source = bridge.request.query["source"][0]
            return 200, {"source": source, "lines": bridge.unifi.get(source, [])}
        if path == "/api/go2rtc/logs":
            return 200, {"lines": bridge.go2rtc, "count": len(bridge.go2rtc), "log_to_disk": True}
        if path == "/api/web/logs":
            return 200, {"lines": bridge.web, "count": len(bridge.web), "log_to_disk": True}
        return get(path)
    bridge.get = answers
    return seen


def lines(page):
    return page.locator(".logtable tbody tr")


def column(page, n):
    return page.locator(f".logtable tbody td:nth-child({n})")


def pressed(page, group, name):
    return page.get_by_role("group", name=group).get_by_role("button", name=name, exact=True)


ALL = ["Protect connection: connected", "ValueError: no picture", "Traceback (most recent call last):",
       "Web.app: Snapshot failed", "[rtsp] stream=SIM-01_High read timeout", "Protect connection lost, retrying in 5 s",
       "Started: 1 camera", "go2rtc version 1.9.9 linux/amd64", "uvicorn: Bridge page ready on port 8000"]


def test_all_sources_newest_first(bridge, page):
    logs(bridge)
    page.goto(f"{bridge.url}#/logs")
    expect(nav(page, "Logs")).to_have_attribute("aria-current", "page")
    expect(page.get_by_role("heading", name="Logs", exact=True)).to_be_visible()
    expect(page.get_by_text("Newest first · follows new lines")).to_be_visible()
    expect(pressed(page, "Source", "All")).to_have_attribute("aria-pressed", "true")
    expect(pressed(page, "Level", "All levels")).to_have_attribute("aria-pressed", "true")
    expect(page.locator(".logtable thead th")).to_have_text(["Time", "Level", "Source", "Message"])
    expect(column(page, 4)).to_have_text(ALL)
    expect(column(page, 2)).to_have_text(["INFO", "ERROR", "ERROR", "ERROR", "WARN", "WARN", "INFO", "INFO", "INFO"])
    expect(column(page, 3)).to_have_text(["Test Cam", "Web", "Web", "Web", "go2rtc", "Test Cam", "Bridge", "go2rtc", "Web"])
    expect(column(page, 1).first).to_have_text(re.compile(r"^\d\d:\d\d:\d\d$"))  # the buffers have no date
    expect(column(page, 1).nth(4)).to_have_text(re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$"))
    expect(column(page, 3).first).to_have_attribute("title", f"wss.{MAC}")
    expect(page.get_by_text("9 lines.")).to_be_visible()
    look(page, "logs-all")


def test_source_filter(bridge, page):
    seen = logs(bridge)
    page.goto(f"{bridge.url}#/logs")
    expect(lines(page)).to_have_count(9)
    pressed(page, "Source", "go2rtc").click()
    expect(pressed(page, "Source", "go2rtc")).to_have_attribute("aria-pressed", "true")
    expect(pressed(page, "Source", "All")).to_have_attribute("aria-pressed", "false")
    expect(column(page, 4)).to_have_text(["[rtsp] stream=SIM-01_High read timeout", "go2rtc version 1.9.9 linux/amd64"])
    pressed(page, "Source", "Bridge and cameras").click()
    expect(column(page, 3)).to_have_text(["Test Cam", "Test Cam", "Bridge"])
    seen.clear()
    pressed(page, "Source", "Web page").click()
    expect(column(page, 4)).to_have_text(["ValueError: no picture", "Traceback (most recent call last):",
                                          "Web.app: Snapshot failed", "uvicorn: Bridge page ready on port 8000"])
    assert "/api/go2rtc/logs" not in seen and "/api/unifi/logs" not in seen  # only the chosen source is asked
    look(page, "logs-web")


def test_level_filter_keeps_a_traceback_with_its_error(bridge, page):
    logs(bridge)
    page.goto(f"{bridge.url}#/logs")
    expect(lines(page)).to_have_count(9)
    pressed(page, "Level", "Warnings and errors").click()
    expect(pressed(page, "Level", "Warnings and errors")).to_have_attribute("aria-pressed", "true")
    expect(column(page, 2)).to_have_text(["ERROR", "ERROR", "ERROR", "WARN", "WARN"])
    expect(column(page, 4)).to_have_text(ALL[1:6])
    expect(page.get_by_text("5 lines of 9.")).to_be_visible()
    pressed(page, "Source", "Bridge and cameras").click()
    expect(column(page, 4)).to_have_text(["Protect connection lost, retrying in 5 s"])
    expect(pressed(page, "Level", "Warnings and errors")).to_have_attribute("aria-pressed", "true")
    look(page, "logs-warnings")
    pressed(page, "Level", "All levels").click()
    expect(lines(page)).to_have_count(3)


def test_search(bridge, page):
    logs(bridge)
    page.goto(f"{bridge.url}#/logs")
    search = page.get_by_role("searchbox", name="Search the logs")
    search.fill("protect connection")
    expect(column(page, 4)).to_have_text(["Protect connection: connected", "Protect connection lost, retrying in 5 s"])
    search.fill("test cam")  # the source name counts too
    expect(lines(page)).to_have_count(2)
    pressed(page, "Level", "Warnings and errors").click()
    expect(column(page, 4)).to_have_text(["Protect connection lost, retrying in 5 s"])
    search.fill("nothing like this")
    expect(page.get_by_text("No lines match.")).to_be_visible()
    expect(page.locator(".logtable")).to_be_hidden()
    look(page, "logs-nothing")


def test_pause_stops_asking_and_resume_shows_new_lines(bridge, page):
    seen = logs(bridge)
    page.goto(f"{bridge.url}#/logs")
    expect(lines(page)).to_have_count(9)
    pause = page.get_by_role("button", name="Pause")
    pause.click()
    expect(page.get_by_role("button", name="Resume")).to_have_attribute("aria-pressed", "true")
    expect(page.get_by_text("Newest first · paused")).to_be_visible()
    seen.clear()
    bridge.web = bridge.web + [f"{at(0):%Y-%m-%d %H:%M:%S} [INFO] Web.app: A new line"]
    page.wait_for_timeout(6000)  # more than one poll
    assert seen == []
    expect(lines(page)).to_have_count(9)
    pressed(page, "Level", "Warnings and errors").click()  # the filters still work on what is there
    expect(lines(page)).to_have_count(5)
    pressed(page, "Level", "All levels").click()
    page.get_by_role("button", name="Resume").click()
    expect(column(page, 4).first).to_have_text("Web.app: A new line")
    expect(page.get_by_role("button", name="Pause")).to_have_attribute("aria-pressed", "false")


def test_download_saves_the_lines_shown(bridge, page):
    logs(bridge)
    page.goto(f"{bridge.url}#/logs")
    expect(lines(page)).to_have_count(9)
    pressed(page, "Level", "Warnings and errors").click()
    expect(lines(page)).to_have_count(5)
    with page.expect_download() as info:
        page.get_by_role("button", name="Download").click()
    download = info.value
    assert download.suggested_filename.startswith("bridge-logs-all-")
    text = open(download.path(), encoding="utf-8").read().splitlines()
    assert text == [f"[Web] {bridge.web[3]}", f"[Web] {bridge.web[2]}", f"[Web] {bridge.web[1]}",
                    f"[go2rtc] {bridge.go2rtc[1]}", f"[Test Cam] {bridge.unifi[f'wss.{MAC}'][0]}"]
    pressed(page, "Source", "go2rtc").click()
    expect(lines(page)).to_have_count(1)
    with page.expect_download() as info:
        page.get_by_role("button", name="Download").click()
    assert open(info.value.path(), encoding="utf-8").read().splitlines() == [bridge.go2rtc[1]]


def test_a_source_that_fails_says_so_and_the_rest_shows(bridge, page):
    logs(bridge, fail=("go2rtc",))
    page.goto(f"{bridge.url}#/logs")
    expect(page.get_by_text("go2rtc: could not load (It broke).")).to_be_visible()
    expect(lines(page)).to_have_count(7)
    assert "go2rtc" not in column(page, 3).all_inner_texts()
    look(page, "logs-failed")
