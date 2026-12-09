# Supervisor podaje obraz bazowy z build.yaml; wartość domyślna na wypadek
# ręcznego `docker build` bez --build-arg.
ARG BUILD_FROM=ghcr.io/home-assistant/amd64-base:3.21
FROM ${BUILD_FROM}

# python3 + paho-mqtt; iputils daje pełny `ping` (-c/-W jak na Linuksie),
# traceroute jest w busyboksie bazowego obrazu (-n -m -q -w obsługiwane);
# tzdata, żeby znaczniki czasu diagnozy były lokalne.
RUN apk add --no-cache python3 py3-pip iputils tzdata \
    && pip3 install --no-cache-dir --break-system-packages "paho-mqtt>=1.6"

WORKDIR /app
# monitor_siec.py = kopia ../../monitor-siec.py (sync_monitor.sh)
COPY monitor_siec.py siec2mqtt.py /app/
COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD ["/run.sh"]
