"""README badges stay in sync with Web/version.py.

The badge line under the README's title shows the Protect version the Bridge is tested with and the Bridge's own
version. Both come from `Web/version.py` (`TESTED_PROTECT`, `BRIDGE_VERSION`); raising one without the README (or
the other way round) fails here, naming both values.
"""
import ast
import re
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]

# [![alt](https://img.shields.io/badge/<label>-<message>-<colour>)](link); in a static badge a literal '-' is '--'.
BADGE = re.compile(r"\[!\[([^\]]*)\]\((https://img\.shields\.io/badge/[^)\s]+)\)\]\(([^)\s]+)\)")
PART = re.compile(r"(?:[^-]|--)+")


def version_constants():
    """BRIDGE_VERSION and TESTED_PROTECT, read from Web/version.py without importing it."""
    tree = ast.parse((ROOT / "Web" / "version.py").read_text(encoding="utf-8"))
    values = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    values[target.id] = node.value.value
    return values


def shields_parts(url):
    """(label, message, colour) of a shields.io static badge URL, decoded ('--' -> '-', '%20' -> ' ')."""
    path = url.split("/badge/", 1)[1]
    parts = PART.findall(path)
    assert len(parts) == 3, f"not a static badge (label-message-colour): {url}"
    return tuple(unquote(p.replace("--", "-")) for p in parts)


def badges():
    """The badges in the README's badge line: [(alt, label, message, link)] for each shields.io static badge."""
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    found = []
    for alt, url, link in BADGE.findall(text):
        label, message, _colour = shields_parts(url)
        found.append((alt, label, message, link))
    return found


def badge(label):
    matches = [b for b in badges() if b[1] == label]
    assert len(matches) == 1, f"expected one '{label}' badge in README.md, found {len(matches)}"
    return matches[0]


def test_protect_badge_matches_tested_protect():
    tested = version_constants()["TESTED_PROTECT"]
    alt, _label, message, link = badge("UniFi Protect")
    assert message == f"{tested} tested", (
        f"README.md Protect badge says '{message}', Web/version.py TESTED_PROTECT is '{tested}'"
    )
    assert alt == f"Tested with UniFi Protect {tested}", (
        f"README.md Protect badge alt text is '{alt}', Web/version.py TESTED_PROTECT is '{tested}'"
    )
    assert link == "docs/compatibility.md"


def test_version_badge_matches_bridge_version():
    version = version_constants()["BRIDGE_VERSION"]
    alt, _label, message, link = badge("version")
    assert message == version, (
        f"README.md version badge says '{message}', Web/version.py BRIDGE_VERSION is '{version}'"
    )
    assert version in alt, f"README.md version badge alt text '{alt}' does not name BRIDGE_VERSION '{version}'"
    assert link == "CHANGELOG.md"


def test_badge_line_sits_under_the_title():
    lines = (ROOT / "README.md").read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("# ")
    assert lines[1] == ""
    assert lines[2].startswith("[![Tested with UniFi Protect "), "the badge line goes directly under the title"


def test_shields_parts_decodes_escapes():
    url = "https://img.shields.io/badge/licence-AGPL--3.0--or--later-blue"
    assert shields_parts(url) == ("licence", "AGPL-3.0-or-later", "blue")
    url = "https://img.shields.io/badge/UniFi%20Protect-7.3.74%20tested-0559C9"
    assert shields_parts(url) == ("UniFi Protect", "7.3.74 tested", "0559C9")
