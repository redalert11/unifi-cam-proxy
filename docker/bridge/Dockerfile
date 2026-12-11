# UniFi Bridge (docs/roadmap.md Phase 1): the camera proxy running inside Frigate's image.
# Frigate brings go2rtc, hardware-accelerated ffmpeg, detectors and the s6 init; the Bridge is
# one more s6 service. Hardware variants follow Frigate's tags (stable, stable-tensorrt, ...).
ARG FRIGATE_IMAGE=ghcr.io/blakeblackshear/frigate:stable
FROM ${FRIGATE_IMAGE}

# No PYTHONUNBUFFERED / PYTHONDONTWRITEBYTECODE here: image ENV reaches every s6 service, and
# Frigate's nginx start pipes `python3 get_nginx_settings.py | tempio`. Unbuffered, print() writes
# the JSON and the newline separately; tempio exits after the JSON, the newline hits a closed pipe
# (BrokenPipeError), the pipeline fails, nginx's finish script halts the container and Docker
# restarts it: one extra restart on most fresh deploys. run-bridge.sh sets both for the Bridge only.
ENV UCP_GO2RTC_MODE=frigate \
    GO2RTC_ALLOW_ARBITRARY_EXEC=true

# openssl: camera certificates. All cameras share the container's one IP (see Web/camera_manager.py).
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends openssl tzdata \
    && rm -rf /var/lib/apt/lists/*

# Frigate keeps ffmpeg under /usr/lib/ffmpeg/<version>/bin (not on PATH). The Bridge's forwarders
# and go2rtc exec: sources call "ffmpeg"/"ffprobe": link Frigate's default version.
RUN ff="$(python3 /usr/local/ffmpeg/get_ffmpeg_path.py | tail -1)" \
    && ln -sf "$ff" /usr/local/bin/ffmpeg \
    && ln -sf "$(dirname "$ff")/ffprobe" /usr/local/bin/ffprobe \
    && /usr/local/bin/ffmpeg -version | head -1

# The Bridge's Python packages live in their own venv so Frigate's packages are never touched.
COPY requirements.txt /opt/bridge/requirements.txt
# Frigate's Python has no ensurepip: create the venv without pip and install into it with the
# system pip (pip --python), which still keeps the packages out of Frigate's site-packages.
RUN python3 -m venv --without-pip /opt/bridge/venv \
    && python3 -m pip --python /opt/bridge/venv/bin/python install --no-cache-dir -r /opt/bridge/requirements.txt

COPY . /app
RUN mv /app/Unifi/camera_data /opt/camera_data_code \
    && ln -s /data/camera_data /app/Unifi/camera_data \
    && chmod +x /app/docker/bridge/run-bridge.sh

# s6 service "bridge" in Frigate's user bundle.
COPY docker/bridge/s6-rc.d/bridge /etc/s6-overlay/s6-rc.d/bridge
RUN chmod +x /etc/s6-overlay/s6-rc.d/bridge/run \
    && touch /etc/s6-overlay/s6-rc.d/user/contents.d/bridge

VOLUME ["/data"]
EXPOSE 8000
