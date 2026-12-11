"""The design guide's rules that can be checked without a browser (DESIGN.md, CLAUDE.md "UI and styling").
The light and dark modes in a real browser: tests/test_gui_theme.py."""
import re
from pathlib import Path


STATIC = Path(__file__).resolve().parents[1] / "Web" / "static"
CSS = (STATIC / "bridge" / "bridge.css").read_text()
JS = (STATIC / "bridge" / "bridge.js").read_text()
HTML = (STATIC / "bridge" / "index.html").read_text()
HEX = re.compile(r"#[0-9a-fA-F]{3,8}\b")


def test_colours_only_in_the_token_blocks():
    tokens, components = CSS.split("/* ---------- base ---------- */", 1)
    assert ':root[data-mode="dark"]' in tokens
    assert HEX.findall(components) == []
    assert HEX.findall(JS) == []


def test_no_letter_spaced_capitals():
    assert "text-transform: uppercase" not in CSS
    assert "letter-spacing: ." not in CSS  # only the guide's -0.01em on headings


def test_fonts_are_bundled_and_nothing_comes_from_elsewhere():
    fonts = (STATIC / "fonts" / "fonts.css").read_text()
    for name in re.findall(r"url\('([^']+)'\)", fonts):
        assert (STATIC / "fonts" / name).is_file(), name
    for text in (HTML, CSS, fonts):
        assert not re.search(r"(src|href|url)\s*[=(]\s*['\"]?(https?:)?//", text)
    assert '<link rel="stylesheet" href="/static/fonts/fonts.css">' in HTML


def test_the_mode_is_set_before_the_first_paint():
    head = HTML.split("</head>")[0]
    assert head.index("data-mode") < head.index('rel="stylesheet"')
