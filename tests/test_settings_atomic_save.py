"""Settings files are saved atomically and a corrupt file is never silently overwritten."""
import json

import pytest

from Unifi.utils.settings_manager import SettingsManager


def test_save_is_complete_and_leaves_no_temp_file(tmp_path):
    p = tmp_path / "X_Settings.json"
    m = SettingsManager(p)
    m.update({"management.token": "abc", "device.mac": "AA"})
    assert json.loads(p.read_text())["management"]["token"] == "abc"
    assert not list(tmp_path.glob("*.tmp"))


def test_failed_write_keeps_the_previous_file(tmp_path, monkeypatch):
    p = tmp_path / "X_Settings.json"
    m = SettingsManager(p)
    m.update({"management.token": "good"})
    before = p.read_text()

    real_dumps = json.dumps
    monkeypatch.setattr(json, "dumps", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        m.update({"management.token": "new"})
    monkeypatch.setattr(json, "dumps", real_dumps)
    assert p.read_text() == before  # old version intact, never half-written


def test_corrupt_file_is_kept_aside(tmp_path):
    p = tmp_path / "X_Settings.json"
    p.write_text('{"management": {"token": "abc"')  # truncated
    SettingsManager(p)
    kept = list(tmp_path.glob("X_Settings.json.corrupt-*"))
    assert len(kept) == 1 and kept[0].read_text().startswith('{"management"')
