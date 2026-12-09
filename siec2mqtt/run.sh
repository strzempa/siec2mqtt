#!/usr/bin/with-contenv bashio
# Punkt startowy dodatku: opcje z UI -> zmienne środowiskowe -> siec2mqtt.py
set -e

export POLL_INTERVAL="$(bashio::config 'interval')"
export WINDOWS_EVERY="$(bashio::config 'windows_every')"
export ROUTE_EVERY="$(bashio::config 'route_every')"
export DEVICE_NAME="$(bashio::config 'device_name')"
export MQTT_BASE_TOPIC="$(bashio::config 'base_topic')"
export LOG_LEVEL="$(bashio::config 'log_level')"
for k in gateway wan1_modem wan2_modem target_internet target_wan1 target_wan2; do
    v="$(bashio::config "$k" '')"
    if [ -n "$v" ]; then export "SIEC_$(echo "$k" | tr '[:lower:]' '[:upper:]')=$v"; fi
done
if bashio::config.false 'auto_diagnosis'; then
    export NO_DIAGNOSIS=true
fi

export TZ="${TZ:-Europe/Warsaw}"

if bashio::config.true 'mqtt_override.enabled'; then
    bashio::log.info "Używam ręcznie podanego brokera MQTT"
    export MQTT_HOST="$(bashio::config 'mqtt_override.host')"
    export MQTT_PORT="$(bashio::config 'mqtt_override.port')"
    export MQTT_USER="$(bashio::config 'mqtt_override.user' '')"
    export MQTT_PASSWORD="$(bashio::config 'mqtt_override.password' '')"
elif bashio::services.available 'mqtt'; then
    bashio::log.info "Pobieram dane brokera MQTT z Supervisora (dodatek Mosquitto)"
    export MQTT_HOST="$(bashio::services 'mqtt' 'host')"
    export MQTT_PORT="$(bashio::services 'mqtt' 'port')"
    export MQTT_USER="$(bashio::services 'mqtt' 'username')"
    export MQTT_PASSWORD="$(bashio::services 'mqtt' 'password')"
else
    bashio::exit.nok "Brak brokera MQTT: zainstaluj dodatek 'Mosquitto broker' albo włącz mqtt_override w opcjach."
fi

bashio::log.info "Start siec2mqtt: ping co ${POLL_INTERVAL}s broker=${MQTT_HOST}:${MQTT_PORT}"
exec python3 /app/siec2mqtt.py
