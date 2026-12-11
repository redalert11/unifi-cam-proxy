"""The Hardware card on the Status page (Web/static/bridge/, docs/gui-refresh.md "Hardware"), in a real browser
against the stand-in server of test_gui_modules.py. Skipped, and run, like that file (GUI_SHOTS=<folder> saves
screenshots). The answers have the shape of GET/POST /api/hardware and POST /api/hardware/test
(Web/hardware_api.py, Unifi/hardware.py)."""
import copy
import re

import pytest

from test_gui_modules import bridge, browser, expect, look, page  # noqa: F401 (fixtures)
from test_gui_status import answer

NPU_MISSING = "add /dev/accel/accel0 to the container's devices"
NVIDIA_MISSING = "pass the NVIDIA GPU to the container and use the NVIDIA image"
RESTART = "Frigate restarts: detection pauses for about 20 s, video to Protect keeps flowing."


def device(dev_id, name, available, missing=None, decode=True, detect_ms=None, busy=None):
    dec = None if decode is None else {"available": decode, "missing": None if decode else missing}
    return {"id": dev_id, "name": name, "kind": dev_id, "available": available, "missing": None if available else missing,
            "decode": dec, "detectMs": detect_ms, "busy": busy}


def hardware(detection="auto", decoding="auto", using="igpu", detect_ms=8.0, fell_back=False):
    """An Intel host: the iGPU and the CPU work, the NPU is not passed in, no NVIDIA GPU."""
    return {
        "devices": [
            device("igpu", "Intel iGPU", True, detect_ms=detect_ms if using == "igpu" else None, busy=17),
            device("npu", "Intel NPU", False, NPU_MISSING, decode=None),
            device("nvidia", "NVIDIA GPU", False, NVIDIA_MISSING, decode=False),
            device("cpu", "CPU", True, detect_ms=detect_ms if using == "cpu" else None),
        ],
        "detection": {"choice": detection, "using": using, "detectMs": detect_ms, "fellBack": fell_back},
        "decoding": {"choice": decoding, "using": "igpu", "fellBack": False},
    }


class Hardware:
    """The hardware endpoints of the stand-in Bridge: a POST waits while bridge.go is cleared, and bridge.refuse
    makes it fail like the real one (409 with what is missing)."""

    def __init__(self, bridge, state):
        self.state, self.gets = state, 0
        answer(bridge)
        get, post = bridge.get, bridge.post

        def answers(path):
            if path == "/api/hardware":
                self.gets += 1
                return (self.fail_get or (200, self.state))
            return get(path)

        def posts(path, query, body):
            if not path.startswith("/api/hardware"):
                return post(path, query, body)
            bridge.posts.append((path, query, body))
            bridge.go.wait(10)
            if path in bridge.refuse:
                return bridge.refuse[path][0], {"detail": bridge.refuse[path][1]}
            if path == "/api/hardware":
                new = copy.deepcopy(self.state)
                for role in ("detection", "decoding"):
                    if role in body:
                        new[role].update(choice=body[role], using="igpu" if body[role] == "auto" else body[role], fellBack=False)
                new["detection"]["detectMs"] = None if new["detection"]["using"] != "igpu" else 8.0
                self.state = new
                return 200, {**new, "applied": True, "restarted": True}
            for dev, ms in (("igpu", 8.0), ("cpu", 41.3)):
                next(d for d in self.state["devices"] if d["id"] == dev)["detectMs"] = ms
            self.state["detection"]["detectMs"] = 8.0
            return 200, self.state

        self.fail_get = None
        bridge.get, bridge.post = answers, posts


def card(page):
    return page.get_by_role("region", name="Hardware")


def options(select):
    return select.locator("option")


def test_hardware_card_shows_the_choices_what_is_in_use_and_the_devices(bridge, page):
    Hardware(bridge, hardware())
    page.goto(bridge.url)
    hw = card(page)
    detection = hw.get_by_label("Detection", exact=True)
    expect(options(detection)).to_have_text(["Automatic", "Intel iGPU", "Intel NPU (not available)",
                                             "NVIDIA GPU (not available)", "CPU"])
    expect(detection).to_have_value("auto")
    expect(detection).to_be_enabled()
    expect(options(detection).nth(2)).to_be_disabled()
    expect(options(detection).nth(3)).to_be_disabled()
    expect(options(detection).nth(4)).to_be_enabled()
    decoding = hw.get_by_label("Video decoding", exact=True)
    expect(options(decoding)).to_have_text(["Automatic", "Intel iGPU", "NVIDIA GPU (not available)", "CPU"])
    expect(hw.locator(".hwusing")).to_have_text(["Automatic is using Intel iGPU · 8.0 ms per detection",
                                                 "Automatic is using Intel iGPU · 17% busy"])
    expect(hw.locator(".hwusing").first).to_have_attribute("data-level", "ok")
    rows = hw.locator("tbody tr")
    expect(rows.locator("th")).to_have_text(["Intel iGPU", "Intel NPU", "NVIDIA GPU", "CPU"])
    expect(rows.locator(".pill")).to_have_text(["In use", "Not available", "Not available", "Ready"])
    expect(rows.locator("td:nth-child(3)")).to_have_text(["8.0 ms", "–", "–", "Not tested"])
    expect(rows.nth(0)).to_contain_text("Detection and video decoding · 17% busy")
    expect(rows.nth(1)).to_contain_text("Add /dev/accel/accel0 to the container's devices")
    expect(rows.nth(1).locator("code")).to_have_text("/dev/accel/accel0")
    expect(rows.nth(2)).to_contain_text("Pass the NVIDIA GPU to the container and use the NVIDIA image")
    expect(hw).to_contain_text("Changing it restarts Frigate")
    expect(hw.get_by_role("button", name="Test speed")).to_be_enabled()
    look(page, "status-hardware")


def test_a_chosen_device_that_is_gone_says_automatic_is_in_use(bridge, page):
    Hardware(bridge, hardware(detection="npu", fell_back=True))
    page.goto(bridge.url)
    hw = card(page)
    expect(hw.get_by_label("Detection", exact=True)).to_have_value("npu")  # the stored choice, shown as not available
    line = hw.locator(".hwusing").first
    expect(line).to_have_text("Intel NPU is not available any more, so Automatic is in use: Intel iGPU · 8.0 ms per detection")
    expect(line).to_have_attribute("data-level", "warn")
    expect(hw.locator(".hwusing").nth(1)).to_have_attribute("data-level", "ok")
    look(page, "status-hardware-fell-back")


def test_a_change_is_confirmed_in_the_page_then_sent(bridge, page):
    hwstate = Hardware(bridge, hardware())
    page.goto(bridge.url)
    hw = card(page)
    detection = hw.get_by_label("Detection", exact=True)
    expect(detection).to_be_enabled()
    detection.select_option("cpu")
    confirm = hw.get_by_role("group", name="Confirm the hardware change")
    expect(confirm).to_be_visible()
    expect(confirm).to_contain_text("Change Detection: CPU?")
    expect(confirm).to_contain_text(RESTART)
    assert bridge.posts == []  # nothing is sent before the OK
    look(page, "status-hardware-confirm")
    confirm.get_by_role("button", name="Cancel").click()
    expect(confirm).to_be_hidden()
    expect(detection).to_have_value("auto")
    expect(detection).to_be_focused()
    assert bridge.posts == []

    detection.select_option("cpu")
    bridge.go.clear()
    confirm.get_by_role("button", name="Change and restart Frigate").click()
    expect(confirm.get_by_role("button", name="Changing…")).to_be_disabled()
    expect(detection).to_be_disabled()
    bridge.go.set()
    expect(confirm).to_be_hidden()
    expect(hw.get_by_role("status").filter(has_text="Saved.")).to_have_text(
        "Saved. Frigate is restarting: detection is back in about 20 s.")
    assert bridge.posts == [("/api/hardware", {}, {"detection": "cpu"})]
    expect(detection).to_have_value("cpu")
    expect(detection).to_be_focused()
    expect(hw.locator(".hwusing").first).to_have_text("Using CPU")
    expect(hw.locator("tbody tr").nth(3).locator(".pill")).to_have_text("In use")
    expect(hw.locator("tbody tr").nth(3)).to_contain_text("Detection")
    assert hwstate.state["detection"]["choice"] == "cpu"


def test_both_choices_go_in_one_change(bridge, page):
    Hardware(bridge, hardware())
    page.goto(bridge.url)
    hw = card(page)
    hw.get_by_label("Detection", exact=True).select_option("cpu")
    hw.get_by_label("Video decoding", exact=True).select_option("cpu")
    confirm = hw.get_by_role("group", name="Confirm the hardware change")
    expect(confirm).to_contain_text("Change Detection: CPU, Video decoding: CPU?")
    confirm.get_by_role("button", name="Change and restart Frigate").click()
    expect(confirm).to_be_hidden()
    assert bridge.posts == [("/api/hardware", {}, {"detection": "cpu", "decoding": "cpu"})]


def test_a_refused_change_shows_why(bridge, page):
    hwstate = Hardware(bridge, hardware())
    bridge.refuse["/api/hardware"] = (409, "detection: put yolov9-s-320.onnx in Frigate's model_cache folder (docs/frigate.md)")
    page.goto(bridge.url)
    hw = card(page)
    detection = hw.get_by_label("Detection", exact=True)
    expect(detection).to_be_enabled()
    detection.select_option("cpu")
    hw.get_by_role("button", name="Change and restart Frigate").click()
    expect(hw.get_by_role("alert")).to_have_text(
        "Not changed: detection: put yolov9-s-320.onnx in Frigate's model_cache folder (docs/frigate.md)")
    expect(hw.get_by_role("group", name="Confirm the hardware change")).to_be_hidden()
    expect(detection).to_have_value("auto")
    expect(detection).to_be_focused()
    for _ in range(50):  # after a refusal the card asks again what is available
        if hwstate.gets >= 2:
            break
        page.wait_for_timeout(100)
    assert hwstate.gets >= 2
    look(page, "status-hardware-refused")


def test_test_speed_shows_progress_keeps_the_page_usable_and_fills_in_the_times(bridge, page):
    Hardware(bridge, hardware(detect_ms=None))
    page.goto(bridge.url)
    hw = card(page)
    expect(hw.locator(".hwusing").first).to_have_text("Automatic is using Intel iGPU")
    expect(hw.locator("tbody tr td:nth-child(3)")).to_have_text(["Not tested", "–", "–", "Not tested"])
    bridge.go.clear()
    button = hw.get_by_role("button", name="Test speed")
    button.click()
    expect(button).to_be_disabled()
    expect(button).to_have_attribute("aria-busy", "true")
    expect(hw.get_by_role("status").filter(has_text="Testing")).to_have_text(
        "Testing the speed on 2 available devices. This can take a minute; the page stays usable.")
    expect(hw.get_by_text(re.compile(r"^\d+ s$"))).to_be_visible()
    look(page, "status-hardware-testing")
    expect(hw.get_by_label("Detection", exact=True)).to_be_enabled()  # the page stays usable
    page.get_by_role("link", name="Open logs").focus()
    expect(page.get_by_role("link", name="Open logs")).to_be_focused()
    bridge.go.set()
    expect(hw.locator("tbody tr td:nth-child(3)")).to_have_text(["8.0 ms", "–", "–", "41.3 ms"])
    expect(hw.get_by_role("status").filter(has_text="Tested")).to_have_text("Tested: Intel iGPU 8.0 ms, CPU 41.3 ms.")
    expect(hw.locator(".hwusing").first).to_have_text("Automatic is using Intel iGPU · 8.0 ms per detection")
    expect(button).to_be_enabled()
    assert [p[0] for p in bridge.posts] == ["/api/hardware/test"]
    look(page, "status-hardware-tested")


def test_hardware_that_does_not_answer(bridge, page):
    hwstate = Hardware(bridge, hardware())
    hwstate.fail_get = (500, {"detail": "hardware detection failed: boom"})
    page.goto(bridge.url)
    hw = card(page)
    expect(hw).to_contain_text("Could not load the hardware: hardware detection failed: boom")
    expect(hw.get_by_role("button", name="Test speed")).to_be_disabled()
    expect(hw.get_by_label("Detection", exact=True)).to_be_disabled()
    expect(page.get_by_role("region", name="Overall")).to_contain_text("Running")  # the rest still works


@pytest.mark.parametrize("width", [390])
def test_hardware_card_fits_a_phone(bridge, page, width):
    Hardware(bridge, hardware(detection="npu", fell_back=True))
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(bridge.url)
    hw = card(page)
    expect(hw.locator("tbody tr")).to_have_count(4)
    assert page.evaluate("document.documentElement.scrollWidth") <= width
    box = hw.locator(".tablewrap")
    assert box.evaluate("el => el.scrollWidth > el.clientWidth")  # the table scrolls inside its own box
    hw.get_by_label("Detection", exact=True).select_option("cpu")
    expect(hw.get_by_role("group", name="Confirm the hardware change")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth") <= width
    for select in (hw.get_by_label("Detection", exact=True), hw.get_by_label("Video decoding", exact=True)):
        assert select.bounding_box()["width"] <= width - 32
