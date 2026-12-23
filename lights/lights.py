"""Adjust brightness and warmth through the day.

Only touches lights that are on, so it never switches one on by itself.
"""
import json
import os
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import paho.mqtt.client as mqtt

GROUP = os.environ.get("LIGHT_GROUP", "Jake Office")  # group name in Zigbee2MQTT, spelled exactly
HOST = os.environ.get("MQTT_HOST", "localhost")
HEALTH_PORT = int(os.environ.get("HEALTH_PORT", "5220"))
UPDATE_SECONDS = 60

BASE = "zigbee2mqtt"
BRIDGE_STATE = f"{BASE}/bridge/state"  # whether Zigbee2MQTT is running
BRIDGE_GROUPS = f"{BASE}/bridge/groups"  # every group and its members' addresses
BRIDGE_DEVICES = f"{BASE}/bridge/devices"  # every device's address and name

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

def target(now):
    hour = now.hour + now.minute / 60 + now.second / 3600
    for (h1, b1, c1), (h2, b2, c2) in zip(SCHEDULE, SCHEDULE[1:]):
        if h1 <= hour <= h2:
            f = (hour - h1) / (h2 - h1)
            return round(b1 + (b2 - b1) * f), round(c1 + (c2 - c1) * f)
    raise ValueError("SCHEDULE must run from hour 0 to hour 24")


class Lights:
    """The group's lights, each tracked by itself.

    Zigbee2MQTT publishes a group's state only when it changes, so the group alone can't say that the
    lights were already on when this program started. Each light does answer when asked.
    """

    def __init__(self, client):
        self.client = client
        self.online = False
        self.groups = None  # None until Zigbee2MQTT has listed them
        self.names = {}  # address -> name
        self.on = {}  # light's name -> True, False, or None while unknown
        self.problem = None
        self.lock = threading.RLock()
        self.wake = threading.Event()  # set when a light has just come on

    def handle(self, topic, payload):
        with self.lock:
            if topic == BRIDGE_STATE:
                self.online = isinstance(payload, dict) and payload.get("state") == "online"
                print(f"zigbee2mqtt is {'online' if self.online else 'offline'}")
                if self.online:
                    self.ask(self.on)
            elif topic == BRIDGE_GROUPS:
                self.groups = {g["friendly_name"]: [m["ieee_address"] for m in g["members"]] for g in payload}
                self.find_lights()
            elif topic == BRIDGE_DEVICES:
                self.names = {d["ieee_address"]: d["friendly_name"] for d in payload}
                self.find_lights()
            else:
                name = topic[len(BASE) + 1:]
                state = payload.get("state") if isinstance(payload, dict) else None
                if name in self.on and state in ("ON", "OFF"):
                    if state == "ON" and not self.on[name]:
                        self.wake.set()
                    self.on[name] = state == "ON"

    def find_lights(self):
        if self.groups is None or not self.names:
            return
        found = [self.names[a] for a in self.groups.get(GROUP, []) if a in self.names]
        if GROUP not in self.groups:
            others = ", ".join(sorted(self.groups)) or "none"
            problem = f"no group named '{GROUP}' in Zigbee2MQTT (groups: {others})"
        elif not found:
            problem = f"the group '{GROUP}' has no lights in it"
        else:
            problem = None
        if problem and problem != self.problem:
            print(problem)
        self.problem = problem
        if set(found) == set(self.on):
            return
        for gone in set(self.on) - set(found):
            self.client.unsubscribe(f"{BASE}/{gone}")
        added = [name for name in found if name not in self.on]
        self.on = {name: self.on.get(name) for name in found}
        print(f"lights in '{GROUP}': {', '.join(found) or 'none'}")
        for name in added:
            self.client.subscribe(f"{BASE}/{name}")
        self.ask(added)

    def ask(self, names):
        for name in names:
            self.client.publish(f"{BASE}/{name}/get", json.dumps({"state": ""}))

    def apply(self, transition):
        with self.lock:
            lit = [name for name, on in self.on.items() if on]
            if not lit or not self.online or not self.client.is_connected():
                return
            brightness, color_temp = target(datetime.now())
            message = json.dumps({"brightness": brightness, "color_temp": color_temp, "transition": transition})
            # One message to the group moves them together, but would switch on any light that is off.
            for name in [GROUP] if len(lit) == len(self.on) else lit:
                self.client.publish(f"{BASE}/{name}/set", message)
            print(f"brightness={brightness} color_temp={color_temp} ({len(lit)} of {len(self.on)} lights on)")

    def health(self):
        with self.lock:
            bus = self.client.is_connected()
            if not bus:
                problem = "not connected to Mosquitto"
            elif not self.online:
                problem = "Zigbee2MQTT is offline"
            elif not self.on and not self.problem:
                problem = "waiting for Zigbee2MQTT's list of lights"
            else:
                problem = self.problem
            return {"ok": problem is None, "problem": problem, "lights": self.on}


def on_connect(client, lights, flags, reason_code, properties):
    print(f"connected: {reason_code}")
    topics = [BRIDGE_STATE, BRIDGE_GROUPS, BRIDGE_DEVICES, *(f"{BASE}/{name}" for name in lights.on)]
    client.subscribe([(topic, 0) for topic in topics])


def on_message(client, lights, msg):
    try:
        lights.handle(msg.topic, json.loads(msg.payload))
    except (ValueError, KeyError, TypeError) as error:
        print(f"ignored a message on {msg.topic}: {error!r}")


def health_server(lights):
    """/healthz: 200 when the schedule can reach the lights, 503 with the reason when it can't."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/healthz":
                self.send_error(404)
                return
            health = lights.health()
            body = json.dumps(health).encode()
            self.send_response(200 if health["ok"] else 503)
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
    lights = Lights(client)
    client.user_data_set(lights)
    client.on_connect = on_connect
    client.on_message = on_message
    health_server(lights)
    client.connect_async(HOST)
    client.loop_start()  # connects, and reconnects if the broker restarts
    while True:
        just_on = lights.wake.wait(UPDATE_SECONDS)
        if just_on:
            time.sleep(0.3)  # let the rest of the group report too, so they change together
            lights.wake.clear()
        lights.apply(transition=1 if just_on else 5)


if __name__ == "__main__":
    main()
