#!/bin/sh
# Point every path the app writes to at the /data volume, so settings,
# certificates and logs survive rebuilds and redeploys. The app itself uses
# paths relative to /app, so no code changes are needed.
set -eu

DATA=/data
mkdir -p "$DATA/certs" "$DATA/logs" "$DATA/go2rtc" "$DATA/web" \
         "$DATA/camera_data" "$DATA/debug_snaps"

link() { rm -rf "$2"; ln -s "$1" "$2"; }

link "$DATA/logs"   /app/logs
link "$DATA/go2rtc" /app/go2rtc
link "$DATA/web"    /app/Web/data
link "$DATA/certs/cert.pem" /app/cert.pem
link "$DATA/certs/key.pem"  /app/key.pem

# Hard-coded snapshot debug path in Unifi/wss_manager.py
mkdir -p /workspaces/unifi-cam-proxy
link "$DATA/debug_snaps" /workspaces/unifi-cam-proxy/debug_snaps

# Camera code always comes from the image; settings JSON stays on the volume.
cp -f /opt/camera_data_code/*.py "$DATA/camera_data/"

[ -f "$DATA/go2rtc/config.yaml" ] || printf 'streams: {}\n' > "$DATA/go2rtc/config.yaml"

cd /app
exec "$@"
