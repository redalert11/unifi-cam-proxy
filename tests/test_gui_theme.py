"""Light and dark (DESIGN.md §2) in a real browser, against the stand-in server of test_gui_modules.py. Skipped
where Playwright or its Chromium is missing, like that file. The rules checked without a browser:
tests/test_design_rules.py."""
import pytest

sync_api = pytest.importorskip("playwright.sync_api")
from test_gui_modules import bridge, browser, expect, nav  # noqa: E402,F401 (fixtures)


@pytest.mark.parametrize("system", ["light", "dark"])
def test_mode_follows_the_system_until_one_is_chosen(bridge, browser, system):
    context = browser.new_context(viewport={"width": 1280, "height": 800}, color_scheme=system)
    page = context.new_page()
    try:
        html = page.locator("html")
        page.goto(f"{bridge.url}#/modules")
        expect(html).to_have_attribute("data-mode", system)
        theme = page.get_by_role("group", name="Theme")
        expect(theme.get_by_role("button", name="Auto")).to_have_attribute("aria-pressed", "true")
        other = "dark" if system == "light" else "light"
        theme.get_by_role("button", name=other.capitalize()).click()
        expect(html).to_have_attribute("data-mode", other)
        page.reload()
        expect(html).to_have_attribute("data-mode", other)  # saved in the browser
        expect(theme.get_by_role("button", name=other.capitalize())).to_have_attribute("aria-pressed", "true")
        page.emulate_media(color_scheme=other)
        theme.get_by_role("button", name="Auto").click()
        expect(html).to_have_attribute("data-mode", other)
        page.emulate_media(color_scheme=system)  # Auto follows a change of the system's mode
        expect(html).to_have_attribute("data-mode", system)
        background = page.evaluate("getComputedStyle(document.body).backgroundColor")
        expect(nav(page, "Modules")).to_have_attribute("aria-current", "page")
        assert background == ("rgb(250, 250, 250)" if system == "light" else "rgb(16, 15, 15)")
    finally:
        context.close()


def test_phone_menu_scrolls_inside_the_top_bar(bridge, browser):
    context = browser.new_context(viewport={"width": 375, "height": 812})
    page = context.new_page()
    try:
        bridge.switch("sensors", True)
        page.goto(bridge.url)
        expect(nav(page, "Logs")).to_be_attached()
        assert page.evaluate("document.documentElement.scrollWidth") <= 375
        expect(page.get_by_role("group", name="Theme")).to_be_hidden()  # phones follow the system
    finally:
        context.close()
