"""The Bridge image must not set PYTHONUNBUFFERED for every s6 service.

Frigate's nginx start runs `python3 get_nginx_settings.py | tempio ...` under `set -o pipefail`.
Unbuffered, print() writes the JSON and its newline in two writes; tempio exits after reading the
JSON, the newline hits a closed pipe (BrokenPipeError, exit 1), nginx's finish script halts the
container and Docker restarts it (2026-11-29 07:04 deploy: "Service NGINX exited with code 1";
reproduced in the image: 46 of 60 runs fail unbuffered, 0 of 60 buffered).
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _env_block(dockerfile: str) -> str:
    lines, out, cont = dockerfile.splitlines(), [], False
    for line in lines:
        if line.startswith("ENV ") or cont:
            out.append(line)
            cont = line.rstrip().endswith("\\")
    return "\n".join(out)


def test_python_env_is_scoped_to_the_bridge():
    env = _env_block((ROOT / "docker/bridge/Dockerfile").read_text())
    assert "PYTHONUNBUFFERED" not in env and "PYTHONDONTWRITEBYTECODE" not in env
    run = (ROOT / "docker/bridge/run-bridge.sh").read_text()
    export = next(line for line in run.splitlines() if line.startswith("export PYTHONPATH="))
    assert "PYTHONUNBUFFERED=1" in export and "PYTHONDONTWRITEBYTECODE=1" in export
