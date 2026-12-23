#!/usr/bin/env bash
# Copies the Docker Zigbee2MQTT's settings and paired lights to the hub's own Zigbee2MQTT.
# Run once on the hub, after `hubctl deploy ~/hub-lights/zigbee2mqtt`: bash ~/hub-lights/move-from-docker.sh
# The Docker copy in ~/lights is only read, so going back stays possible.
set -euo pipefail

SRC="${SRC:-$HOME/lights/zigbee2mqtt-data}"
DEST=/var/lib/zigbee2mqtt
OWNER=app-zigbee2mqtt
UNIT=zigbee2mqtt.service

fail() { echo "error: $*" >&2; exit 1; }

sudo test -f "$SRC/configuration.yaml" || fail "no configuration.yaml in $SRC"
id -u "$OWNER" >/dev/null 2>&1 || fail "deploy zigbee2mqtt first: hubctl deploy ~/hub-lights/zigbee2mqtt"
if command -v docker >/dev/null && sudo docker ps --format '{{.Names}}' | grep -qx zigbee2mqtt; then
  fail "the Docker copy is still running; stop it first: cd ~/lights && docker compose down"
fi
if sudo test -s "$DEST/database.db"; then
  fail "$DEST already has a Zigbee network; not overwriting it"
fi
shopt -s nullglob
dongles=(/dev/serial/by-id/*)
[ "${#dongles[@]}" -eq 1 ] || fail "expected one USB serial device in /dev/serial/by-id, found ${#dongles[@]}"

sudo systemctl stop "$UNIT"
for file in configuration.yaml database.db state.json coordinator_backup.json; do
  if sudo test -f "$SRC/$file"; then
    sudo install -o "$OWNER" -g "$OWNER" -m 600 "$SRC/$file" "$DEST/$file"
    echo "copied $file"
  fi
done
# Docker's names for the bus and the dongle mean nothing outside Docker.
sudo sed -i -E \
  -e 's|^(  server: ).*|\1mqtt://localhost:1883|' \
  -e "s|^(  port: )['\"]?/dev/.*|\1${dongles[0]}|" \
  -e 's|^onboarding: true|onboarding: false|' "$DEST/configuration.yaml"
sudo chown "$OWNER:$OWNER" "$DEST/configuration.yaml"
sudo grep -qF "  server: mqtt://localhost:1883" "$DEST/configuration.yaml" || fail "couldn't set the MQTT server in $DEST/configuration.yaml"
sudo grep -qF "  port: ${dongles[0]}" "$DEST/configuration.yaml" || fail "couldn't set the dongle in $DEST/configuration.yaml"

since="$(date '+%Y-%m-%d %H:%M:%S')"
sudo systemctl start "$UNIT"
echo "Starting Zigbee2MQTT; this can take a minute."
for _ in $(seq 60); do
  if sudo journalctl -u "$UNIT" --since "$since" --no-pager | grep -q 'Zigbee2MQTT started!'; then
    sudo journalctl -u "$UNIT" --since "$since" --no-pager | grep 'devices are joined' || true
    echo "Zigbee2MQTT is running."
    exit 0
  fi
  sleep 2
done
sudo journalctl -u "$UNIT" --since "$since" --no-pager | tail -n 30 >&2
fail "Zigbee2MQTT didn't start within two minutes; its log is above"
