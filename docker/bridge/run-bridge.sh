#!/bin/bash
# Same /data layout as docker/entrypoint.sh, then the web app (port 8000).
set -euo pipefail
DATA=/data
mkdir -p "$DATA/certs" "$DATA/logs" "$DATA/go2rtc" "$DATA/web" "$DATA/camera_data" "$DATA/debug_snaps"
link() { rm -rf "$2"; ln -s "$1" "$2"; }
link "$DATA/logs"   /app/logs
link "$DATA/go2rtc" /app/go2rtc
link "$DATA/web"    /app/Web/data
link "$DATA/certs/cert.pem" /app/cert.pem
link "$DATA/certs/key.pem"  /app/key.pem
mkdir -p /workspaces/unifi-cam-proxy
link "$DATA/debug_snaps" /workspaces/unifi-cam-proxy/debug_snaps
cp -f /opt/camera_data_code/*.py "$DATA/camera_data/"
[ -f "$DATA/go2rtc/config.yaml" ] || printf 'streams: {}\n' > "$DATA/go2rtc/config.yaml"
cd /app
export PYTHONPATH=/app PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1  # Bridge only (see Dockerfile)
exec /opt/bridge/venv/bin/python -m Web.main
