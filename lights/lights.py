"""Adjust brightness and warmth through the day, and serve a page to control the lights by hand.

The schedule only touches lights that are on, so it never switches one on by itself.
"""
import json
import os
import re
import socket
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import paho.mqtt.client as mqtt

GROUP = os.environ.get("LIGHT_GROUP", "Jake Office")  # group name in Zigbee2MQTT, spelled exactly
HOST = os.environ.get("MQTT_HOST", "localhost")
PORT = 5220
UPDATE_SECONDS = 60
OFF_SECONDS = 3  # how long the lights get to confirm they are off
POWER_CUT_SECONDS = 30  # lights that rejoin within this long of each other lost power together
MAX_BODY = 1024
PAGE = Path(__file__).with_name("index.html")

BASE = "zigbee2mqtt"
BRIDGE_STATE = f"{BASE}/bridge/state"  # whether Zigbee2MQTT is running
BRIDGE_GROUPS = f"{BASE}/bridge/groups"  # every group and its members' addresses
BRIDGE_DEVICES = f"{BASE}/bridge/devices"  # every device's address and name
BRIDGE_EVENT = f"{BASE}/bridge/event"  # among others, a device joining again after a power cut

BRIGHTNESS = (1, 254)
COLOR_TEMP = (153, 454)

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


class Refused(Exception):
    """A request the lights can't carry out now. The page gets the status and the reason."""

    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status


def clamp(value, limits):
    return min(max(value, limits[0]), limits[1])


def to_percent(brightness):
    return clamp(round(brightness * 100 / 254), (1, 100))


def from_percent(percent):
    return clamp(round(percent * 254 / 100), BRIGHTNESS)


def target(now):
    hour = now.hour + now.minute / 60 + now.second / 3600
    for (h1, b1, c1), (h2, b2, c2) in zip(SCHEDULE, SCHEDULE[1:]):
        if h1 <= hour <= h2:
            f = (hour - h1) / (h2 - h1)
            return {"brightness": round(b1 + (b2 - b1) * f), "color_temp": round(c1 + (c2 - c1) * f)}
    raise ValueError("SCHEDULE must run from hour 0 to hour 24")


def describe(setting):
    return " ".join(f"{key}={value}" for key, value in setting.items())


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
        self.levels = {}  # light's name -> its last known brightness and color_temp
        self.manual = None  # the setting chosen on the page; while there is one, the schedule is paused
        self.came_on = set()  # lights that still need the current setting
        self.rejoined = {}  # light's name -> when it last joined the network again
        self.off_until = 0  # until then, lights told to switch off may still be reported as on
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
            elif topic == BRIDGE_EVENT:
                if isinstance(payload, dict) and payload.get("type") == "device_announce":
                    self.power_returned(payload["data"]["friendly_name"])
            else:
                name = topic[len(BASE) + 1:]
                if name in self.on and isinstance(payload, dict):
                    self.light_reported(name, payload)

    def light_reported(self, name, payload):
        for key in ("brightness", "color_temp"):
            if type(payload.get(key)) in (int, float):
                self.levels.setdefault(name, {})[key] = payload[key]
        state = payload.get("state")
        if state == "ON":
            if not self.on[name] or name in self.came_on:
                self.came_on.add(name)
                self.wake.set()
            self.on[name] = True
        elif state == "OFF":
            self.on[name] = False
            self.came_on.discard(name)
            self.check_all_off()

    def power_returned(self, name):
        """A light cut off at the wall switch never reports going off, but it joins again when power returns."""
        if name not in self.on:
            return
        now = time.monotonic()
        self.rejoined[name] = now
        self.came_on.add(name)
        if all(now - self.rejoined.get(lit, float("-inf")) <= POWER_CUT_SECONDS for lit in self.lit()):
            self.resume("the lights lost power")
        self.ask([name])

    def check_all_off(self):
        if not self.lit():
            self.off_until = 0
            self.resume("the lights are off")

    def resume(self, reason):
        if self.manual is not None:
            print(f"schedule resumed: {reason}")
        self.manual = None

    def lit(self):
        return [name for name, on in self.on.items() if on]

    def turning_off(self):
        return time.monotonic() < self.off_until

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
        self.check_all_off()
        print(f"lights in '{GROUP}': {', '.join(found) or 'none'}")
        for name in added:
            self.client.subscribe(f"{BASE}/{name}")
        self.ask(added)

    def ask(self, names):
        for name in names:
            self.client.publish(f"{BASE}/{name}/get", json.dumps({"state": ""}))

    def apply(self, transition):
        """Bring the lights that are on to the schedule. While it is paused, only those that just came on."""
        with self.lock:
            lit = self.lit()
            if not lit or self.turning_off() or not self.online or not self.client.is_connected():
                return
            if self.manual is None:
                names, setting = lit, target(datetime.now())
            else:
                names, setting = [name for name in lit if name in self.came_on], self.manual
            self.came_on.clear()
            if names:
                self.send(names, setting, transition)
                print(f"{describe(setting)} ({len(names)} of {len(self.on)} lights)")

    def send(self, names, setting, transition):
        message = json.dumps({**setting, "transition": transition})
        # One message to the group moves them together, but would switch on any light that is off.
        for name in [GROUP] if len(names) == len(self.on) else names:
            self.client.publish(f"{BASE}/{name}/set", message)
        self.remember(names, setting)

    def remember(self, names, setting):
        for name in names:
            self.levels.setdefault(name, {}).update(setting)

    def current(self):
        """The average setting of the lights that are on, or the schedule's where that isn't known."""
        setting = target(datetime.now())
        for key in setting:
            known = [self.levels[name][key] for name in self.lit() if key in self.levels.get(name, {})]
            if known:
                setting[key] = round(sum(known) / len(known))
        return setting

    def state(self):
        with self.lock:
            setting = self.current()
            return {
                "problem": self.health()["problem"],
                "on": bool(self.lit()) and not self.turning_off(),
                "paused": self.manual is not None,
                "brightness": to_percent(setting["brightness"]),
                "color_temp": clamp(setting["color_temp"], COLOR_TEMP),
            }

    def check_ready(self):
        problem = self.health()["problem"]
        if problem:
            raise Refused(503, problem)

    def switch(self, on):
        with self.lock:
            self.check_ready()
            if on:
                self.off_until = 0
                self.resume("switched on from the page")
                setting = target(datetime.now())
                self.client.publish(f"{BASE}/{GROUP}/set", json.dumps({"state": "ON", **setting, "transition": 1}))
                self.remember(self.on, setting)
            else:
                self.off_until = time.monotonic() + OFF_SECONDS
                self.client.publish(f"{BASE}/{GROUP}/set", json.dumps({"state": "OFF"}))
            print(f"switched {'on' if on else 'off'} from the page")

    def set_manual(self, change):
        with self.lock:
            self.check_ready()
            lit = self.lit()
            if not lit or self.turning_off():
                raise Refused(409, "the lights are off")
            if self.manual is None:
                self.manual = self.current()
                self.rejoined.clear()
                print("schedule paused from the page")
            self.manual.update(change)
            self.send(lit, change, transition=0.3)

    def auto(self):
        with self.lock:
            self.check_ready()
            self.resume("Auto pressed on the page")
            self.apply(transition=1)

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
    topics = [BRIDGE_STATE, BRIDGE_GROUPS, BRIDGE_DEVICES, BRIDGE_EVENT, *(f"{BASE}/{name}" for name in lights.on)]
    client.subscribe([(topic, 0) for topic in topics])


def on_message(client, lights, msg):
    try:
        lights.handle(msg.topic, json.loads(msg.payload))
    except (ValueError, KeyError, TypeError) as error:
        print(f"ignored a message on {msg.topic}: {error!r}")


def read_power(body):
    if set(body) != {"on"} or type(body["on"]) is not bool:
        raise Refused(400, 'expected {"on": true} or {"on": false}')
    return body["on"]


def read_manual(body):
    if not body or not set(body) <= {"brightness", "color_temp"}:
        raise Refused(400, "expected brightness, color_temp or both")
    for key, value in body.items():
        if type(value) not in (int, float) or value != value:
            raise Refused(400, f"{key} must be a number")
    change = {}
    if "brightness" in body:
        change["brightness"] = from_percent(clamp(body["brightness"], (1, 100)))
    if "color_temp" in body:
        change["color_temp"] = round(clamp(body["color_temp"], COLOR_TEMP))
    return change


def read_nothing(body):
    if body:
        raise Refused(400, "expected {}")


def own_names():
    name = socket.gethostname().lower().split(".")[0]
    return {"localhost", "127.0.0.1", name, f"{name}.local"}


def web_server(lights, address="0.0.0.0", port=PORT):
    """The page, its API, and /healthz: 200 when the schedule can reach the lights, 503 with the reason when it can't."""
    page = PAGE.read_bytes()
    names = own_names()
    actions = {
        "/api/power": lambda body: lights.switch(read_power(body)),
        "/api/manual": lambda body: lights.set_manual(read_manual(body)),
        "/api/auto": lambda body: (read_nothing(body), lights.auto()),
    }

    class Handler(BaseHTTPRequestHandler):
        timeout = 10  # a device that connects and says nothing doesn't hold its thread for long

        def do_GET(self):
            try:
                self.check_host()
                if self.path == "/":
                    self.reply(200, page, "text/html; charset=utf-8")
                elif self.path == "/api/state":
                    self.reply_json(200, lights.state())
                elif self.path == "/healthz":
                    health = lights.health()
                    self.reply_json(200 if health["ok"] else 503, health)
                else:
                    self.send_error(404)
            except Refused as refusal:
                self.refuse(refusal)

        def do_POST(self):
            try:
                body = self.read_body()  # first: closing with it unread could cut off the answer
                self.check_host()
                self.check_sender()
                if self.path not in actions:
                    raise Refused(404, "not found")
                actions[self.path](self.parse(body))
                self.reply_json(200, lights.state())
            except Refused as refusal:
                self.refuse(refusal)

        def check_host(self):
            """A website can point its own name at this Pi, and the browser then treats the two as one site."""
            host = re.sub(r":\d+$", "", self.headers.get("Host", "")).lower()
            if host not in names and host != self.connection.getsockname()[0]:
                raise Refused(403, "open this page by the hub's own name or address")

        def check_sender(self):
            # Another website can't send this type without asking first, and nothing here says yes.
            if self.headers.get_content_type() != "application/json":
                raise Refused(415, "expected Content-Type: application/json")
            origin = self.headers.get("Origin")
            if origin is not None and origin.lower() != f"http://{self.headers['Host']}".lower():
                raise Refused(403, "requests from other websites are not allowed")

        def read_body(self):
            length = self.headers.get("Content-Length", "")
            if not re.fullmatch(r"[0-9]{1,9}", length):
                raise Refused(411, "expected a Content-Length")
            if int(length) > MAX_BODY:
                raise Refused(413, "too long")
            return self.rfile.read(int(length))

        def parse(self, body):
            try:
                value = json.loads(body)
            except (ValueError, RecursionError):
                raise Refused(400, "not valid JSON") from None
            if not isinstance(value, dict):
                raise Refused(400, "expected a JSON object")
            return value

        def refuse(self, refusal):
            self.reply_json(refusal.status, {"error": str(refusal)})

        def reply_json(self, status, value):
            self.reply(status, json.dumps(value).encode(), "application/json")

        def reply(self, status, body, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            # frame-ancestors: another website can't show the page inside its own and steer clicks onto it.
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                "connect-src 'self'; img-src data:; frame-ancestors 'none'",
            )
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # open pages ask every second; keep the log quiet
            pass

    server = ThreadingHTTPServer((address, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def run(lights):
    while True:
        just_on = lights.wake.wait(UPDATE_SECONDS)
        if just_on:
            time.sleep(0.3)  # let the rest of the group report too, so they change together
            lights.wake.clear()
        lights.apply(transition=1 if just_on else 5)


def main():
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    lights = Lights(client)
    client.user_data_set(lights)
    client.on_connect = on_connect
    client.on_message = on_message
    web_server(lights)
    client.connect_async(HOST)
    client.loop_start()  # connects, and reconnects if the broker restarts
    run(lights)


if __name__ == "__main__":
    main()
