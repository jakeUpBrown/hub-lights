# hub-lights

Smart ceiling lights on the Family Hub Raspberry Pi 5 (`brown-family-hub`). Plain systemd, no Docker, as the rest of the hub.

```
lights/          `lights`: lights.py, the time-of-day schedule. /healthz on 5220, this Pi only
   | MQTT, zigbee2mqtt/Jake Office/set
bus/             `bus`: Mosquitto, from Debian's package
   |
zigbee2mqtt/     `zigbee2mqtt`: talks to the lights through the USB dongle. Its page is on 8080
```

`lights/` and `zigbee2mqtt/` are separate hub apps, each with its own `pi/app.json`. `/healthz` answers 200 only when the bus and Zigbee2MQTT are both up and Zigbee2MQTT has a group named `Jake Office` with lights in it, so the status site turns red when any link breaks. `curl -s localhost:5220/healthz` on the hub says what is wrong. It can't tell that a wall switch has cut the lights' power.

## Deploy

From the PC, after pushing:

```sh
ssh -t pi-hub "git -C ~/hub-lights pull && hubctl deploy ~/hub-lights/lights"
ssh -t pi-hub "git -C ~/hub-lights pull && hubctl deploy ~/hub-lights/zigbee2mqtt"   # only when it changed
```

To change the times, brightness or warmth, edit `SCHEDULE` in `lights/lights.py` and deploy `lights`. If you rename the group in Zigbee2MQTT, change `GROUP` there too.

To update Zigbee2MQTT, run `npm install zigbee2mqtt@<version>` in `zigbee2mqtt/`, commit both files and deploy it.

## Good to know

- `bus` is registered by hand from `bus/app.json`: `hubctl deploy` refuses units that a Debian package installs. If the platform repo takes the bus over, delete `bus/` here.
- `zigbee2mqtt` carries its own Node 22 (`node-linux-arm64` in its `package.json`), because the hub's Node 20 is too old for it. To update it, change that version and run `npm install`. It builds only on a 64-bit ARM Linux machine, such as the Pi.
- `zigbee2mqtt.service` is written by hand because the unit `hubctl` generates hides USB devices.
- `lights` publishes to `zigbee2mqtt/Jake Office/set`, outside its own topic tree, which the platform's manifest rules don't allow it to declare. Nothing enforces topics today. When Mosquitto gets a login per app, `lights` needs write access to that topic.
- `/var/lib/zigbee2mqtt` holds the Zigbee network key and the paired lights. Never commit it.
- Anyone on the home network can open port 8080 and control the lights. Don't forward it on the router.
