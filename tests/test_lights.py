import http.client
import json
import socket
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / "lights"))
import lights as app

GROUP_SET = f"{app.BASE}/{app.GROUP}/set"
SCHEDULED = {"brightness": 200, "color_temp": 300}  # the 8:00 row


class FakeClient:
    def __init__(self):
        self.connected = True
        self.sent = []

    def is_connected(self):
        return self.connected

    def subscribe(self, topic):
        pass

    def unsubscribe(self, topic):
        pass

    def publish(self, topic, message):
        self.sent.append((topic, json.loads(message)))


class LightsCase(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        for patch in (
            mock.patch.object(app, "print", create=True),
            mock.patch.object(app.time, "monotonic", lambda: self.now),
            mock.patch.object(app, "datetime", mock.Mock(now=lambda: datetime(2026, 1, 1, 8))),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.client = FakeClient()
        self.lights = app.Lights(self.client)
        self.lights.handle(app.BRIDGE_STATE, {"state": "online"})
        self.lights.handle(app.BRIDGE_DEVICES, [{"ieee_address": n, "friendly_name": n} for n in "ABC"])
        self.set_members("AB")

    def set_members(self, names):
        members = [{"ieee_address": name} for name in names]
        self.lights.handle(app.BRIDGE_GROUPS, [{"friendly_name": app.GROUP, "members": members}])

    def report(self, name, state, **levels):
        self.lights.handle(f"{app.BASE}/{name}", {"state": state, **levels})

    def announce(self, name):
        self.lights.handle(app.BRIDGE_EVENT, {"type": "device_announce", "data": {"friendly_name": name}})

    def both_on(self):
        self.report("A", "ON", **SCHEDULED)
        self.report("B", "ON", **SCHEDULED)
        self.lights.apply(1)
        self.lights.wake.clear()
        self.client.sent.clear()

    def commands(self):
        """What was sent since the last call, without transitions and state questions."""
        sent = [(t, {k: v for k, v in m.items() if k != "transition"}) for t, m in self.client.sent if t.endswith("/set")]
        self.client.sent.clear()
        return sent

    def to(self, name, **setting):
        return f"{app.BASE}/{name}/set", setting


class ScheduleTest(LightsCase):
    def test_lights_that_are_on_follow_the_schedule(self):
        self.both_on()
        self.lights.apply(5)
        self.assertEqual(self.commands(), [(GROUP_SET, SCHEDULED)])

    def test_lights_that_are_off_are_left_off(self):
        self.report("A", "OFF")
        self.lights.apply(5)
        self.assertEqual(self.commands(), [])

    def test_a_change_made_in_zigbee2mqtt_does_not_pause(self):
        self.both_on()
        self.report("A", "ON", brightness=10, color_temp=200)
        self.assertFalse(self.lights.state()["paused"])
        self.lights.apply(5)
        self.assertEqual(self.commands(), [(GROUP_SET, SCHEDULED)])


class PauseTest(LightsCase):
    def setUp(self):
        super().setUp()
        self.both_on()
        self.lights.set_manual({"brightness": 50})

    def test_a_manual_value_is_sent_and_pauses(self):
        self.assertEqual(self.commands(), [(GROUP_SET, {"brightness": 50})])
        self.assertTrue(self.lights.state()["paused"])
        self.assertEqual(self.lights.state()["brightness"], 20)

    def test_the_schedule_leaves_paused_lights_alone(self):
        self.commands()
        self.lights.apply(5)
        self.lights.apply(5)
        self.assertEqual(self.commands(), [])

    def test_auto_resumes_and_applies_at_once(self):
        self.commands()
        self.lights.auto()
        self.assertFalse(self.lights.state()["paused"])
        self.assertEqual(self.commands(), [(GROUP_SET, SCHEDULED)])

    def test_the_pause_ends_only_when_the_last_light_goes_off(self):
        self.commands()
        self.report("A", "OFF")
        self.assertTrue(self.lights.state()["paused"])
        self.report("B", "OFF")
        self.assertFalse(self.lights.state()["paused"])
        self.report("A", "ON")
        self.assertTrue(self.lights.wake.is_set())
        self.lights.apply(1)
        self.assertEqual(self.commands(), [self.to("A", **SCHEDULED)])

    def test_the_pause_ends_when_the_lit_lights_leave_the_group(self):
        self.report("B", "OFF")
        self.set_members("BC")
        self.assertFalse(self.lights.state()["paused"])

    def test_a_light_that_joins_matches_the_paused_setting_once(self):
        self.report("B", "OFF")
        self.commands()
        self.report("B", "ON", brightness=254, color_temp=153)
        self.assertTrue(self.lights.wake.is_set())
        self.lights.apply(1)
        self.assertEqual(self.commands(), [self.to("B", brightness=50, color_temp=300)])
        self.lights.apply(5)
        self.assertEqual(self.commands(), [])

    def test_a_restart_of_zigbee2mqtt_keeps_the_pause(self):
        self.lights.handle(app.BRIDGE_STATE, {"state": "offline"})
        self.lights.handle(app.BRIDGE_STATE, {"state": "online"})
        self.report("A", "ON")
        self.report("B", "ON")
        self.commands()
        self.lights.apply(5)
        self.assertEqual(self.commands(), [])
        self.assertTrue(self.lights.state()["paused"])


class PowerCutTest(LightsCase):
    def setUp(self):
        super().setUp()
        self.both_on()
        self.lights.set_manual({"brightness": 50})
        self.commands()

    def test_every_lit_light_rejoining_ends_the_pause(self):
        self.announce("A")
        self.assertTrue(self.lights.state()["paused"])
        self.now += 10
        self.announce("B")
        self.assertFalse(self.lights.state()["paused"])
        self.assertIn((f"{app.BASE}/B/get", {"state": ""}), self.client.sent)
        self.report("A", "ON")
        self.assertTrue(self.lights.wake.is_set())
        self.commands()
        self.lights.apply(1)
        self.assertEqual(self.commands(), [(GROUP_SET, SCHEDULED)])

    def test_one_light_rejoining_keeps_the_pause_and_matches_it(self):
        self.announce("A")
        self.report("A", "ON", brightness=254)
        self.lights.apply(1)
        self.assertEqual(self.commands(), [self.to("A", brightness=50, color_temp=300)])
        self.assertTrue(self.lights.state()["paused"])

    def test_lights_rejoining_far_apart_keep_the_pause(self):
        self.announce("A")
        self.now += app.POWER_CUT_SECONDS + 1
        self.announce("B")
        self.assertTrue(self.lights.state()["paused"])

    def test_rejoining_before_the_pause_does_not_count(self):
        self.lights.auto()
        self.announce("A")
        self.lights.set_manual({"brightness": 60})
        self.announce("B")
        self.assertTrue(self.lights.state()["paused"])

    def test_other_events_and_other_devices_are_ignored(self):
        self.announce("C")
        self.lights.handle(app.BRIDGE_EVENT, {"type": "device_leave", "data": {"friendly_name": "A"}})
        self.lights.handle(app.BRIDGE_EVENT, "odd")
        self.assertEqual(self.client.sent, [])


class SwitchTest(LightsCase):
    def test_on_brings_the_scheduled_setting(self):
        self.lights.switch(True)
        self.assertEqual(self.commands(), [(GROUP_SET, {"state": "ON", **SCHEDULED})])

    def test_off_shows_at_once_and_nothing_can_light_them_again(self):
        self.both_on()
        self.lights.set_manual({"brightness": 50})
        self.lights.switch(False)
        self.assertEqual(self.commands()[-1], (GROUP_SET, {"state": "OFF"}))
        self.assertFalse(self.lights.state()["on"])
        self.lights.apply(5)
        with self.assertRaises(app.Refused):
            self.lights.set_manual({"brightness": 60})
        self.assertEqual(self.commands(), [])
        self.report("A", "OFF")
        self.report("B", "OFF")
        self.assertFalse(self.lights.state()["paused"])

    def test_lights_that_ignore_off_are_shown_as_on_again(self):
        self.both_on()
        self.lights.switch(False)
        self.now += app.OFF_SECONDS
        self.assertTrue(self.lights.state()["on"])


class PartlyOnTest(LightsCase):
    def setUp(self):
        super().setUp()
        self.report("A", "ON", brightness=100, color_temp=250)
        self.report("B", "OFF", brightness=254, color_temp=153)

    def test_shows_on_with_the_lit_lights_setting(self):
        state = self.lights.state()
        self.assertTrue(state["on"])
        self.assertEqual((state["brightness"], state["color_temp"]), (39, 250))

    def test_sliders_change_only_the_lit_lights(self):
        self.lights.set_manual({"color_temp": 400})
        self.assertEqual(self.commands(), [self.to("A", color_temp=400)])

    def test_a_light_not_heard_from_is_not_switched_on(self):
        self.set_members("AC")
        self.lights.set_manual({"brightness": 90})
        self.assertEqual(self.commands(), [self.to("A", brightness=90)])


class PercentTest(unittest.TestCase):
    def test_every_percent_survives_the_round_trip(self):
        for percent in range(1, 101):
            brightness = app.from_percent(percent)
            self.assertTrue(1 <= brightness <= 254)
            self.assertEqual(app.to_percent(brightness), percent)


class WebTest(LightsCase):
    def setUp(self):
        super().setUp()
        server = app.web_server(self.lights, "127.0.0.1", 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_port

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(connection.close)
        connection.request(method, path, body, headers or {})
        response = connection.getresponse()
        return response.status, response.headers, response.read()

    def post(self, path, body, **headers):
        raw = body if isinstance(body, (str, bytes)) else json.dumps(body)
        names = {name.replace("_", "-"): value for name, value in headers.items()}
        return self.request("POST", path, raw, {"Content-Type": "application/json", **names})[0]

    def test_the_page(self):
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertIn(b"Office lights", body)

    def test_healthz(self):
        self.report("A", "ON")
        status, _, body = self.request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True, "problem": None, "lights": {"A": True, "B": None}})
        self.client.connected = False
        status, _, body = self.request("GET", "/healthz")
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body)["problem"], "not connected to Mosquitto")

    def test_the_api(self):
        self.both_on()
        self.assertEqual(self.post("/api/manual", {"brightness": 20, "color_temp": 400}), 200)
        self.assertEqual(self.commands(), [(GROUP_SET, {"brightness": 51, "color_temp": 400})])
        status, _, body = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(body), {"problem": None, "on": True, "paused": True, "brightness": 20, "color_temp": 400}
        )
        self.assertEqual(self.post("/api/auto", {}), 200)
        self.assertEqual(self.post("/api/power", {"on": False}), 200)
        self.assertEqual(self.commands(), [(GROUP_SET, SCHEDULED), (GROUP_SET, {"state": "OFF"})])

    def test_sliders_cannot_switch_lights_on(self):
        self.report("A", "OFF")
        self.assertEqual(self.post("/api/manual", {"brightness": 50}), 409)
        self.assertEqual(self.commands(), [])

    def test_a_problem_refuses_commands(self):
        self.both_on()
        self.lights.handle(app.BRIDGE_STATE, {"state": "offline"})
        for path, body in (("power", {"on": True}), ("manual", {"brightness": 5}), ("auto", {})):
            self.assertEqual(self.post(f"/api/{path}", body), 503)
        self.assertEqual(self.commands(), [])
        self.assertEqual(json.loads(self.request("GET", "/api/state")[2])["problem"], "Zigbee2MQTT is offline")

    def test_values_are_clamped(self):
        self.both_on()
        for sent, expected in (
            ({"brightness": 0}, {"brightness": 3}),
            ({"brightness": 1e9}, {"brightness": 254}),
            ({"color_temp": -5}, {"color_temp": 153}),
            ({"color_temp": 300.4}, {"color_temp": 300}),
            ('{"color_temp": Infinity}', {"color_temp": 454}),
            ('{"brightness": 1' + "0" * 500 + "}", {"brightness": 254}),
        ):
            with self.subTest(sent=sent):
                self.assertEqual(self.post("/api/manual", sent), 200)
                self.assertEqual(self.commands(), [(GROUP_SET, expected)])

    def test_bad_bodies_are_refused(self):
        self.both_on()
        for path, body in (
            ("/api/manual", {}),
            ("/api/manual", {"brightness": "50"}),
            ("/api/manual", {"brightness": True}),
            ("/api/manual", {"brightness": None}),
            ("/api/manual", '{"brightness": NaN}'),
            ("/api/manual", {"brightness": 5, "state": "ON"}),
            ("/api/manual", [50]),
            ("/api/manual", "[" * 1000),
            ("/api/manual", b"\xff"),
            ("/api/manual", ""),
            ("/api/power", {}),
            ("/api/power", {"on": 1}),
            ("/api/power", {"on": True, "brightness": 5}),
            ("/api/auto", {"on": True}),
            ("/api/auto", "null"),
        ):
            with self.subTest(path=path, body=body):
                self.assertEqual(self.post(path, body), 400)
        self.assertEqual(self.commands(), [])
        self.assertFalse(self.lights.state()["paused"])

    def test_body_size_and_length(self):
        for length, expected in ((str(app.MAX_BODY + 1), 413), ("-1", 411), ("x", 411)):
            headers = {"Content-Type": "application/json", "Content-Length": length}
            self.assertEqual(self.request("POST", "/api/auto", None, headers)[0], expected)

    def test_unknown_paths(self):
        self.assertEqual(self.request("GET", "/lights.py")[0], 404)
        self.assertEqual(self.request("GET", "/api/power")[0], 404)
        self.assertEqual(self.post("/api/other", {}), 404)

    def test_content_type_must_be_json(self):
        for kind in ("text/plain", "application/x-www-form-urlencoded", "", "text/plain; application/json"):
            with self.subTest(kind=kind):
                self.assertEqual(self.post("/api/power", {"on": True}, Content_Type=kind), 415)
        self.assertEqual(self.commands(), [])
        self.assertEqual(self.post("/api/power", {"on": True}, Content_Type="application/json; charset=utf-8"), 200)

    def test_origin_must_match(self):
        host = f"localhost:{self.port}"
        for origin in ("http://evil.example", "null", "", "http://localhost:8080", f"https://{host}", f"http://{host}.evil.example"):
            with self.subTest(origin=origin):
                self.assertEqual(self.post("/api/power", {"on": True}, Host=host, Origin=origin), 403)
        self.assertEqual(self.commands(), [])
        self.assertEqual(self.post("/api/power", {"on": True}, Host=host, Origin=f"http://{host}"), 200)

    def test_host_must_be_the_hubs_own(self):
        name = socket.gethostname().split(".")[0]
        for host in ("localhost", "127.0.0.1:5220", f"{name}:5220", f"{name.upper()}.local:5220"):
            with self.subTest(host=host):
                self.assertEqual(self.request("GET", "/api/state", headers={"Host": host})[0], 200)
        for host in ("evil.example", "evil.example:5220", "", "localhost.evil.example", "192.0.2.1:5220", "localhost:5220:x"):
            with self.subTest(host=host):
                self.assertEqual(self.request("GET", "/", headers={"Host": host})[0], 403)
                self.assertEqual(self.post("/api/power", {"on": True}, Host=host, Origin=f"http://{host}"), 403)
        self.assertEqual(self.commands(), [])

    def test_the_address_a_device_connected_to_is_the_hubs_own(self):
        server = app.web_server(self.lights, "127.0.0.2", 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        for host, expected in (("127.0.0.2", 200), ("127.0.0.3", 403)):
            connection = http.client.HTTPConnection("127.0.0.2", server.server_port, timeout=5)
            self.addCleanup(connection.close)
            connection.request("GET", "/api/state", headers={"Host": host})
            self.assertEqual(connection.getresponse().status, expected)

    def test_other_websites_get_no_permission(self):
        status, headers, _ = self.request("OPTIONS", "/api/power", headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 501)
        for response in (headers, self.request("GET", "/api/state", headers={"Origin": "http://evil.example"})[1]):
            self.assertFalse([name for name in response if name.lower().startswith("access-control-")])


if __name__ == "__main__":
    unittest.main()
