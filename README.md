# hub-lights

Smart ceiling lights on the Family Hub Raspberry Pi 5 (`brown-family-hub`). Plain systemd, no Docker, as the rest of the hub.

```
lights/          `lights`: lights.py, the time-of-day schedule and the page to control the lights, on 5220
   | MQTT, zigbee2mqtt/Jake Office/set
bus/             `bus`: Mosquitto, from Debian's package
   |
zigbee2mqtt/     `zigbee2mqtt`: talks to the lights through the USB dongle. Its page is on 8080
```

`lights/` and `zigbee2mqtt/` are separate hub apps, each with its own `pi/app.json`. `/healthz` answers 200 only when the bus and Zigbee2MQTT are both up and Zigbee2MQTT has a group named `Jake Office` with lights in it, so the status site turns red when any link breaks. `curl -s localhost:5220/healthz` on the hub says what is wrong. It can't tell that a wall switch has cut the lights' power.

## The page

http://brown-family-hub.local:5220/ from any device on the home network: on/off, brightness, warmth and Auto. It is `lights/index.html`, served by `lights.py`.

- Moving a slider pauses the schedule. Auto resumes it, and so does all the lights going off. A restart of `lights` forgets the pause.
- While paused, a light that comes on takes the paused setting.
- The sliders change only the lights that are on. Switching on from the page switches on the whole group, at the scheduled setting.
- Changes made on Zigbee2MQTT's own page don't pause the schedule, so the next update, within a minute, replaces them.
- After a wall switch cuts the power, the page still shows the lights as on. The pause ends when the power returns: the app sees every light that was on join the Zigbee network again within 30 seconds.

| Request | Body |
| --- | --- |
| `GET /api/state` | |
| `POST /api/power` | `{"on": true}` or `{"on": false}` |
| `POST /api/manual` | `{"brightness": 1-100, "color_temp": 153-454}`, either or both; 409 while the lights are off |
| `POST /api/auto` | `{}` |

So that other websites can't control the lights through a browser at home, the app answers only under the names `localhost`, `brown-family-hub` and `brown-family-hub.local` or the Pi's IP address, and a POST needs `Content-Type: application/json` and, if it has an `Origin`, the page's own. A new name for the page, such as one from the front door, has to be added to `own_names()`.

## Deploy

From the PC, after pushing:

```sh
ssh -t pi-hub "git -C ~/hub-lights pull && hubctl deploy ~/hub-lights/lights"
ssh -t pi-hub "git -C ~/hub-lights pull && hubctl deploy ~/hub-lights/zigbee2mqtt"   # only when it changed
```

To change the times, brightness or warmth, edit `SCHEDULE` in `lights/lights.py` and deploy `lights`. If you rename the group in Zigbee2MQTT, change `GROUP` there too.

To update Zigbee2MQTT, run `npm install zigbee2mqtt@<version>` in `zigbee2mqtt/`, commit both files and deploy it.

## Test

On the PC, with Python 3.9 or later:

```powershell
py -m venv .venv
.venv\Scripts\python -m pip install paho-mqtt
.venv\Scripts\python -m unittest discover tests
.venv\Scripts\python tests\simulate.py
```

The last one serves the page at http://localhost:5220/ with simulated lights. Neither connects to the hub.

## Good to know

- `bus` is registered by hand from `bus/app.json`: `hubctl deploy` refuses units that a Debian package installs. If the platform repo takes the bus over, delete `bus/` here.
- `zigbee2mqtt` carries its own Node 22 (`node-linux-arm64` in its `package.json`), because the hub's Node 20 is too old for it. To update it, change that version and run `npm install`. It builds only on a 64-bit ARM Linux machine, such as the Pi.
- `zigbee2mqtt.service` is written by hand because the unit `hubctl` generates hides USB devices.
- `lights` publishes to `zigbee2mqtt/Jake Office/set`, outside its own topic tree, which the platform's manifest rules don't allow it to declare. Nothing enforces topics today. When Mosquitto gets a login per app, `lights` needs write access to that topic.
- `/var/lib/zigbee2mqtt` holds the Zigbee network key and the paired lights. Never commit it.
- Anyone on the home network can open ports 5220 and 8080 and control the lights. Don't forward either on the router.
