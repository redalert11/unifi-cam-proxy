# unifi-cam-proxy: emulated UniFi camera + web UI.
# Runs on a macvlan network with its own LAN IP (see compose.yaml).
FROM python:3.11-slim-bookworm

ARG GO2RTC_VERSION=v1.9.15

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
       ffmpeg openssl curl ca-certificates iputils-ping tzdata tshark \
    && rm -rf /var/lib/apt/lists/*

RUN arch="$(dpkg --print-architecture)" \
    && curl -fsSL "https://github.com/AlexxIT/go2rtc/releases/download/${GO2RTC_VERSION}/go2rtc_linux_${arch}" \
       -o /usr/local/bin/go2rtc \
    && chmod +x /usr/local/bin/go2rtc

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Unifi/camera_data mixes code with per-camera settings files. Keep the code in
# /opt and make the directory itself live on the data volume; the entrypoint
# copies the code back in on every start.
RUN mv Unifi/camera_data /opt/camera_data_code \
    && ln -s /data/camera_data Unifi/camera_data \
    && chmod +x docker/entrypoint.sh

VOLUME ["/data"]
EXPOSE 443 7442 8000 1984 10001/udp

ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["python", "-m", "Web.main"]
