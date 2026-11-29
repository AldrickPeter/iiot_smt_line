#!/bin/sh
# Builds the password file from environment variables, then starts Mosquitto.
set -eu
PW=/mosquitto/data/passwd
rm -f "$PW"
touch "$PW"
chmod 0700 "$PW"
mosquitto_passwd -b "$PW" ingest "$MQTT_INGEST_PASSWORD"
mosquitto_passwd -b "$PW" edge-line1 "$MQTT_EDGE_PASSWORD"
mosquitto_passwd -b "$PW" edge-lab "$MQTT_EDGE_PASSWORD"
mosquitto_passwd -b "$PW" replay "$MQTT_REPLAY_PASSWORD"
chown mosquitto:mosquitto "$PW" 2>/dev/null || true
exec mosquitto -c /mosquitto/config/mosquitto.conf
