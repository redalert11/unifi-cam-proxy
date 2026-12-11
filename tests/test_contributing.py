"""The contributing guide and GitHub's issue forms: the forms parse, and the guide's links point at files that
exist."""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = sorted((ROOT / ".github" / "ISSUE_TEMPLATE").glob("*.yml"))


def test_issue_templates_exist():
    names = {p.name for p in TEMPLATES}
    assert {"bug_report.yml", "feature_request.yml", "config.yml"} <= names


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_issue_template_parses(path):
    yaml = pytest.importorskip("yaml")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    if path.name == "config.yml":
        assert "blank_issues_enabled" in data
    else:
        assert data.get("name")
        assert isinstance(data.get("body"), list) and data["body"]


def test_pull_request_template_exists():
    assert (ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md").is_file()


@pytest.mark.parametrize("name", ["SECURITY.md", "CHANGELOG.md"])
def test_contributing_links(name):
    text = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    links = re.findall(r"\]\(([^)#]+)", text)
    assert name in links
    assert (ROOT / name).is_file()
