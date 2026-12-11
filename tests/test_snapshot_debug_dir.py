"""Debug snapshots: written under the app root (like logs/), which in the Bridge image is linked to /data."""
from pathlib import Path

from Unifi.wss_manager import WssConfig

ROOT = Path(__file__).resolve().parents[1]


def test_snapshot_debug_dir_is_under_the_app_root():
    assert WssConfig.snapshot_debug_dir == ROOT / "debug_snaps"
    assert WssConfig.from_env().snapshot_debug_dir == ROOT / "debug_snaps"


def test_bridge_image_keeps_debug_snapshots_on_the_data_volume():
    # The image copies the repository to /app, so the app root above is /app there.
    assert "COPY . /app\n" in (ROOT / "docker/bridge/Dockerfile").read_text()
    run = (ROOT / "docker/bridge/run-bridge.sh").read_text()
    assert 'link "$DATA/debug_snaps" /app/debug_snaps\n' in run
