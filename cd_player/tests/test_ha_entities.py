"""MQTT discovery entities. Run: python3 -m unittest discover -s cd_player/tests

The broker test runs when paho-mqtt and mosquitto are installed.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))
import ha_entities  # noqa: E402

try:
    import paho.mqtt.client as mqtt
except ImportError:
    mqtt = None

PLAYERS = [{"id": "media_player.salon", "name": "Salon"}]
STATE = {"disc_label": "Prêt", "disc_present": True, "artist": "Miles Davis",
         "album": "Kind of Blue", "track_count": 5, "autoplay": True,
         "autoplay_player": "media_player.salon", "rip_format": "opus", "rip_secure": True,
         "cover_key": "d:1", "attributes": {"tracks": ["So What"]}}


class ConfigTests(unittest.TestCase):
    def test_every_entity_is_unique_and_on_the_device(self):
        configs = ha_entities.entity_configs("0.8.0", PLAYERS)
        ids = [c["unique_id"] for _, _, c in configs]
        self.assertEqual(len(ids), len(set(ids)))
        for _, _, config in configs:
            self.assertEqual(config["device"]["identifiers"], ["cd_player"])
            self.assertEqual(config["availability_topic"], "cd_player/status")
        select = next(c for comp, oid, c in configs if oid == "autoplay_player")
        self.assertEqual(select["options"], ["Aucun", "Salon"])

    def test_commands(self):
        cv = ha_entities.command_value
        self.assertEqual(cv("autoplay", b"ON", PLAYERS), ("autoplay", True))
        self.assertEqual(cv("autoplay_player", b"Salon", PLAYERS),
                         ("autoplay_player", "media_player.salon"))
        self.assertEqual(cv("autoplay_player", b"Aucun", PLAYERS), ("autoplay_player", ""))
        self.assertEqual(cv("autoplay_player", b"Inconnu", PLAYERS), (None, None))
        self.assertEqual(cv("rip_format", b"MP3", PLAYERS), ("rip_format", "mp3"))
        self.assertEqual(cv("eject", b"PRESS", PLAYERS), ("eject", None))
        self.assertEqual(cv("../x", b"", PLAYERS), (None, None))

    def test_state_payload(self):
        bridge = ha_entities.HaBridge("0.8.0", None, None, None, None)
        bridge.players = PLAYERS
        payload = bridge.state_payload(STATE)
        self.assertEqual(payload["autoplay_player"], "Salon")
        self.assertEqual(payload["rip_format"], "Opus")
        self.assertEqual(payload["disc_present"], "ON")
        self.assertEqual(payload["playing"], "OFF")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(mqtt and (shutil.which("mosquitto")
                              or os.path.exists("/usr/sbin/mosquitto")),
                     "mosquitto/paho not installed")
class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.port = free_port()
        conf = os.path.join(tempfile.mkdtemp(), "m.conf")
        with open(conf, "w") as handle:
            handle.write(f"listener {self.port} 127.0.0.1\nallow_anonymous true\n")
        binary = shutil.which("mosquitto") or "/usr/sbin/mosquitto"
        self.broker = subprocess.Popen([binary, "-c", conf], stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
        time.sleep(0.5)
        self.actions = []
        self.done = threading.Event()

        def run_action(action, value):
            self.actions.append((action, value))
            self.done.set()

        self.bridge = ha_entities.HaBridge(
            "0.8.0", lambda: STATE, run_action, lambda: PLAYERS, lambda: ("image/jpeg", b"JPEG"),
            client_factory=lambda: mqtt.Client(mqtt.CallbackAPIVersion.VERSION2))
        self.bridge.start({"host": "127.0.0.1", "port": self.port})

    def tearDown(self):
        self.bridge.client.loop_stop()
        self.bridge.client.disconnect()
        self.broker.terminate()
        self.broker.wait()

    def test_discovery_state_and_commands(self):
        seen = {}
        got = threading.Event()
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)

        def on_message(c, u, message):
            seen[message.topic] = message.payload
            if "cd_player/cover" in seen and "cd_player/state" in seen \
                    and "homeassistant/button/cd_player/eject/config" in seen:
                got.set()

        client.on_message = on_message
        client.on_connect = lambda c, *a: (c.subscribe("homeassistant/#"),
                                           c.subscribe("cd_player/#"))
        client.connect("127.0.0.1", self.port)
        client.loop_start()
        try:
            self.assertTrue(got.wait(10), sorted(seen))
            eject = json.loads(seen["homeassistant/button/cd_player/eject/config"])
            self.assertEqual(eject["command_topic"], "cd_player/cmd/eject")
            self.assertEqual(json.loads(seen["cd_player/state"])["album"], "Kind of Blue")
            self.assertEqual(seen["cd_player/cover"], b"JPEG")
            self.assertEqual(seen["cd_player/status"], b"online")
            client.publish("cd_player/cmd/eject", "PRESS")
            self.assertTrue(self.done.wait(5))
            self.assertEqual(self.actions, [("eject", None)])
        finally:
            client.loop_stop()
            client.disconnect()


if __name__ == "__main__":
    unittest.main()
