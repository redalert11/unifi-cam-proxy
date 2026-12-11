"""Publish hygiene: the public copy of this repository carries no private network details, keys, runtime state or
internal tool names.

Runs over the tracked files (`git ls-files`) minus the paths in `.publish-exclude` and fails, naming file and line,
on:
- an IPv4 address in the private ranges (RFC 1918: 10/8, 172.16/12, 192.168/16);
- a MAC address (with or without separators) outside the documentation range 00:00:5E:00:53:xx;
- a private key block, or a tracked *.pem, *.key, *_Settings.json, *.onnx or *.mp4 file;
- the internal tool names listed in WORDS (whole words, any case).

A line that has to keep an address or a MAC (a protocol constant, say) ends with the comment `# publish-ok`
(`// publish-ok` or `<!-- publish-ok -->` in JS, CSS, HTML or Markdown). Example values to use instead:
addresses in 192.0.2.0/24, 198.51.100.0/24 or 203.0.113.0/24, MACs 00:00:5E:00:53:00 to 00:00:5E:00:53:FF.
Binary files are skipped.
"""
import fnmatch
import ipaddress
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

PRIVATE_NETS = [ipaddress.ip_network(n) for n in ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12")]  # publish-ok
IPV4 = re.compile(r"(?<![\w.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?!\.?\d)")
MAC_SEP = re.compile(r"(?<![\w:-])([0-9A-Fa-f]{2})([:-])((?:[0-9A-Fa-f]{2}\2){4}[0-9A-Fa-f]{2})(?![\w:-])")
MAC_BARE = re.compile(r"(?<![\w-])([0-9A-Fa-f]{12})(?![\w-])")  # not a UUID's last group
EXAMPLE_MAC_PREFIX = "00005E0053"
PUBLISH_OK = re.compile(r"(#|//|<!--|/\*)\s*publish-ok\b")
# Split so this file does not trip its own checks.
PRIVATE_KEY = re.compile("BEGIN [A-Z ]*" + "PRIVATE KEY")
WORDS = ["multi" + "ca", "forge" + "jo", "dock" + "hand", "service" + r"\.js"]
WORD = re.compile(r"\b(" + "|".join(WORDS) + r")\b", re.IGNORECASE)
FORBIDDEN_FILES = ["*.pem", "*.key", "*_Settings.json", "*.onnx", "*.mp4"]


def tracked_files():
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    return [p for p in out.decode().split("\0") if p]


def excluded_paths():
    lines = (ROOT / ".publish-exclude").read_text(encoding="utf-8").splitlines()
    return [ln.strip().rstrip("/") for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]


def is_excluded(path, excluded):
    return any(path == ex or path.startswith(ex + "/") for ex in excluded)


def published_files():
    excluded = excluded_paths()
    return [p for p in tracked_files() if not is_excluded(p, excluded)]


def read_text(path):
    """The file's text, or None for a binary (or missing) file."""
    try:
        data = (ROOT / path).read_bytes()
    except OSError:
        return None
    if b"\0" in data[:8192]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def is_private_ipv4(match):
    octets = [int(g) for g in match.groups()]
    if any(o > 255 for o in octets):
        return False
    address = ipaddress.ip_address(".".join(map(str, octets)))
    return any(address in net for net in PRIVATE_NETS)


def looks_like_mac(hex12):
    """A bare 12-digit hex word is only taken for a MAC when it mixes digits and letters, or is all digits with a
    MAC's shape; pure letter words (e.g. 'deadbeefcafe') and long runs of one digit are left alone."""
    if len(set(hex12.lower())) <= 2:
        return False
    return any(c.isdigit() for c in hex12) and any(c.isalpha() for c in hex12)


def line_problems(line, words=True):
    problems = []
    allowed = bool(PUBLISH_OK.search(line))
    if not allowed:
        for m in IPV4.finditer(line):
            if is_private_ipv4(m):
                problems.append(f"private IPv4 address {m.group(0)}")
        for m in MAC_SEP.finditer(line):
            mac = m.group(0)
            if re.sub(r"[:-]", "", mac).upper()[:10] != EXAMPLE_MAC_PREFIX:
                problems.append(f"MAC address {mac}")
        for m in MAC_BARE.finditer(line):
            mac = m.group(1)
            if looks_like_mac(mac) and mac.upper()[:10] != EXAMPLE_MAC_PREFIX:
                problems.append(f"MAC address {mac}")
    if PRIVATE_KEY.search(line):
        problems.append("private key block")
    for m in WORD.finditer(line) if words else ():
        problems.append(f"internal name '{m.group(0)}'")
    return problems


def test_publish_exclude_lists_the_unpublished_files():
    assert excluded_paths() == ["compose.yaml", "CLAUDE.md", "." + "forge" + "jo"]


def test_no_private_files_are_tracked():
    bad = [p for p in published_files() if any(fnmatch.fnmatch(Path(p).name, pat) for pat in FORBIDDEN_FILES)]
    assert not bad, "tracked files that must never be published:\n" + "\n".join(bad)


def test_published_files_hold_no_private_details():
    found = []
    for path in published_files():
        text = read_text(path)
        if text is None:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            for problem in line_problems(line, words=path != ".publish-exclude"):
                found.append(f"{path}:{number}: {problem}")
    assert not found, f"{len(found)} publish problem(s):\n" + "\n".join(found)


@pytest.mark.parametrize("line, expected", [
    ("host = '192.168.1.20'", "private IPv4 address 192.168.1.20"),  # publish-ok
    ("subnet 10.0.0.0/8", "private IPv4 address 10.0.0.0"),  # publish-ok
    ("gw 172.20.1.1.", "private IPv4 address 172.20.1.1"),  # publish-ok
    ("mac = '02:1a:2b:3c:4d:5e'", "MAC address 02:1a:2b:3c:4d:5e"),  # publish-ok
    ("mac = '02-1A-2B-3C-4D-5E'", "MAC address 02-1A-2B-3C-4D-5E"),  # publish-ok
    ("mac = '021A2B3C4D5E'", "MAC address 021A2B3C4D5E"),  # publish-ok
    ("mac = '00:00:00:00:00:00'", "MAC address 00:00:00:00:00:00"),  # publish-ok
    ("-----BEGIN RSA " + "PRIVATE KEY-----", "private key block"),
    ("deployed by " + "Dock" + "hand", "internal name 'Dock" + "hand'"),
    ("see service" + ".js", "internal name 'service" + ".js'"),
])
def test_finds(line, expected):
    assert expected in line_problems(line)


@pytest.mark.parametrize("line", [
    "host = '192.0.2.10'",
    "public 172.15.0.1 and 172.32.0.1 and 11.0.0.1",
    "version 1.10.0.0.1",
    "mac = '00:00:5E:00:53:2a'",
    "mac = '00005e00532a'",
    "multicast = True  # MulticastConfiguration",
    "the deadbeefcafe marker",
    "addr = '192.168.0.1'  # publish-ok",
    "const a = '10.1.2.3'; // publish-ok",
    "sha 3f2a9c0e1b7d4a8f6e5c2b1a0d9e8f7c6b5a4d3e",
    "uuid c0ffee00-1234-5678-9abc-def123456789",
])
def test_leaves_alone(line):
    assert line_problems(line) == []
