"""The lights page on this computer, with simulated lights: http://localhost:5220/

Usage: python tests/simulate.py. Nothing here connects to MQTT or the hub.
"""
import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "lights"))
import lights as app

NAMES = ["Light 1", "Light 2", "Light 3"]
DELAY = 0.15


class SimulatedClient:
    """Stands in for paho's client, Mosquitto, Zigbee2MQTT and the lights themselves."""

    def __init__(self, names=NAMES):
        self.lights = None
        self.connected = True
        self.bulbs = {name: {"state": "OFF", "brightness": 127, "color_temp": 300} for name in names}

    def start(self, lights):
        self.lights = lights
        lights.handle(app.BRIDGE_STATE, {"state": "online"})
        lights.handle(app.BRIDGE_DEVICES, [{"ieee_address": name, "friendly_name": name} for name in self.bulbs])
        members = [{"ieee_address": name} for name in self.bulbs]
        lights.handle(app.BRIDGE_GROUPS, [{"friendly_name": app.GROUP, "members": members}])

    def is_connected(self):
        return self.connected

    def subscribe(self, topic):
        pass

    def unsubscribe(self, topic):
        pass

    def publish(self, topic, message):
        _, name, verb = topic.split("/")
        change = json.loads(message) if verb == "set" else {}
        names = list(self.bulbs) if name == app.GROUP else [name]
        threading.Timer(DELAY, self.change, (names, change)).start()

    def change(self, names, change):
        """Changes bulbs and reports them, as a remote or Zigbee2MQTT's own page also would."""
        change = {key: value for key, value in change.items() if key != "transition"}
        if "brightness" in change:
            change.setdefault("state", "ON")
        for name in names:
            self.bulbs[name].update(change)
            self.lights.handle(f"{app.BASE}/{name}", dict(self.bulbs[name]))


def start():
    client = SimulatedClient()
    lights = app.Lights(client)
    app.web_server(lights, "127.0.0.1")
    client.start(lights)
    threading.Thread(target=app.run, args=(lights,), daemon=True).start()
    return client, lights


if __name__ == "__main__":
    start()
    print(f"http://localhost:{app.PORT}/", flush=True)
    while True:
        time.sleep(3600)
