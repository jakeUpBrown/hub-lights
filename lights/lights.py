"""Adjust brightness and warmth through the day.

Only touches the lights while they are on, so it never switches them on by itself.
"""
import json
import os
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import paho.mqtt.client as mqtt

GROUP = os.environ.get("LIGHT_GROUP", "ceiling")  # group name in Zigbee2MQTT
HOST = os.environ.get("MQTT_HOST", "localhost")
TOPIC = f"zigbee2mqtt/{GROUP}"
BRIDGE_TOPIC = "zigbee2mqtt/bridge/state"  # Zigbee2MQTT says here whether it is running
HEALTH_PORT = int(os.environ.get("HEALTH_PORT", "5220"))
UPDATE_SECONDS = 60

# (hour, brightness 1-254, color_temp 153 = coolest ... 454 = warmest)
# Values blend smoothly between rows. Keep the 0 and 24 rows identical.
SCHEDULE = [
    (0, 25, 454),
    (6, 25, 454),
    (8, 200, 300),
    (12, 254, 230),
    (17, 220, 300),
    (20, 130, 400),
    (22, 50, 454),
    (24, 25, 454),
]

is_on = False
bridge_online = False


def target(now):
    hour = now.hour + now.minute / 60 + now.second / 3600
    for (h1, b1, c1), (h2, b2, c2) in zip(SCHEDULE, SCHEDULE[1:]):
        if h1 <= hour <= h2:
            f = (hour - h1) / (h2 - h1)
            return round(b1 + (b2 - b1) * f), round(c1 + (c2 - c1) * f)
    raise ValueError("SCHEDULE must run from hour 0 to hour 24")


def apply(client, transition):
    brightness, color_temp = target(datetime.now())
    client.publish(f"{TOPIC}/set", json.dumps({
        "brightness": brightness,
        "color_temp": color_temp,
        "transition": transition,
    }))
    print(f"brightness={brightness} color_temp={color_temp}")


def on_connect(client, userdata, flags, reason_code, properties):
    print(f"connected: {reason_code}")
    client.subscribe([(TOPIC, 0), (BRIDGE_TOPIC, 0)])


def on_message(client, userdata, msg):
    global is_on, bridge_online
    try:
        state = json.loads(msg.payload).get("state")
    except (ValueError, AttributeError):
        return
    if msg.topic == BRIDGE_TOPIC:
        bridge_online = state == "online"
        print(f"zigbee2mqtt is {state}")
        if bridge_online:  # ask whether the lights are on
            client.publish(f"{TOPIC}/get", json.dumps({"state": ""}))
        return
    if state not in ("ON", "OFF"):
        return
    was_on, is_on = is_on, state == "ON"
    if is_on and not was_on:  # just switched on: jump to the right setting
        apply(client, transition=1)


def health_server(client):
    """/healthz: 200 when the lights can be controlled, 503 when a link in the chain is down."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/healthz":
                self.send_error(404)
                return
            bus = client.is_connected()
            zigbee = bus and bridge_online
            body = json.dumps({"ok": zigbee, "bus": bus, "zigbee2mqtt": zigbee, "lights_on": is_on}).encode()
            self.send_response(200 if zigbee else 503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # the drift check asks every five minutes; keep the log quiet
            pass

    # This Pi only: the deploy and the drift check both ask from the Pi itself.
    server = ThreadingHTTPServer(("127.0.0.1", HEALTH_PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def main():
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_connect = on_connect
    client.on_message = on_message
    health_server(client)
    client.connect_async(HOST)
    client.loop_start()  # connects, and reconnects if the broker restarts
    while True:
        time.sleep(UPDATE_SECONDS)
        if is_on and bridge_online and client.is_connected():
            apply(client, transition=5)


if __name__ == "__main__":
    main()
