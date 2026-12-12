"""Home Assistant entities for the CD player, through MQTT discovery.

The add-on asks the Supervisor for the MQTT broker (the Mosquitto add-on)
and announces one device, "Lecteur CD", with sensors (disc, album, rip and
read-ahead progress), buttons (eject, rip, ...), switches and selects for
the settings, and the album cover as an image entity.

Everything here talks to the rest of the add-on through two callables given
by main.py: `get_state()` returns a plain dict, `run_action(name, value)`
does what a button, switch or select asks.
"""

import json
import os
import threading
import time
import urllib.error
import urllib.request

DISCOVERY_PREFIX = "homeassistant"
BASE = "cd_player"
NODE = "cd_player"
AVAILABILITY = f"{BASE}/status"
STATE = f"{BASE}/state"
ATTRIBUTES = f"{BASE}/attributes"
COVER = f"{BASE}/cover"
PUBLISH_INTERVAL = 5  # seconds
NO_PLAYER = "Aucun"
FORMATS = {"FLAC": "flac", "MP3": "mp3", "Opus": "opus", "WAV": "wav"}
READ_AHEAD = {"Désactivée": "off", "Piste en cours et suivante": "track",
              "Tout le disque": "disc"}


def supervisor_mqtt():
    """Broker settings from the Supervisor, or None without the MQTT service."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return None
    request = urllib.request.Request(
        "http://supervisor/services/mqtt",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            data = json.loads(response.read().decode("utf-8")).get("data") or {}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        print(f"[CD Player] No MQTT service from the Supervisor: {exc}", flush=True)
        return None
    if not data.get("host"):
        return None
    return {"host": data["host"], "port": int(data.get("port") or 1883),
            "username": data.get("username"), "password": data.get("password"),
            "ssl": bool(data.get("ssl"))}


def entity_configs(version, players):
    """(component, object_id, config) for every entity, without topics' prefix."""
    device = {"identifiers": [NODE], "name": "Lecteur CD", "manufacturer": "HA CD Player",
              "model": "CD Audio Player", "sw_version": version}
    common = {"device": device, "availability_topic": AVAILABILITY}

    def entity(component, object_id, name, **extra):
        config = dict(common, name=name, unique_id=f"{NODE}_{object_id}",
                      object_id=f"{NODE}_{object_id}", **extra)
        return component, object_id, config

    def command(object_id):
        return f"{BASE}/cmd/{object_id}"

    def value(key):
        return {"state_topic": STATE, "value_template": "{{ value_json.%s }}" % key}

    player_names = [NO_PLAYER] + [p["name"] for p in players]
    return [
        entity("sensor", "disc", "Disque", icon="mdi:disc", json_attributes_topic=ATTRIBUTES,
               **value("disc")),
        entity("sensor", "artist", "Artiste", icon="mdi:account-music", **value("artist")),
        entity("sensor", "album", "Album", icon="mdi:album", **value("album")),
        entity("sensor", "track_count", "Pistes", icon="mdi:playlist-music",
               **value("track_count")),
        entity("sensor", "rip_progress", "Extraction", icon="mdi:harddisk",
               unit_of_measurement="%", state_class="measurement", **value("rip_percent")),
        entity("sensor", "rip_state", "État de l'extraction", icon="mdi:information-outline",
               **value("rip_message")),
        entity("sensor", "read_ahead", "Lecture anticipée", icon="mdi:download",
               unit_of_measurement="%", entity_category="diagnostic",
               **value("read_ahead_percent")),
        entity("binary_sensor", "disc_present", "Disque présent", icon="mdi:disc-player",
               payload_on="ON", payload_off="OFF", **value("disc_present")),
        entity("binary_sensor", "playing", "Lecture en cours", icon="mdi:play-circle",
               device_class="running", payload_on="ON", payload_off="OFF", **value("playing")),
        entity("button", "eject", "Éjecter", icon="mdi:eject", command_topic=command("eject")),
        entity("button", "insert", "Insérer", icon="mdi:tray-arrow-down",
               command_topic=command("insert")),
        entity("select", "read_ahead_mode", "Mode de lecture anticipée", icon="mdi:download",
               command_topic=command("read_ahead_mode"), options=list(READ_AHEAD),
               entity_category="config", **value("read_ahead_mode")),
        entity("button", "rip", "Extraire le CD", icon="mdi:content-save",
               command_topic=command("rip")),
        entity("button", "rip_cancel", "Annuler l'extraction", icon="mdi:cancel",
               command_topic=command("rip_cancel")),
        entity("button", "ma_sync", "Mettre à jour Music Assistant", icon="mdi:sync",
               command_topic=command("ma_sync")),
        entity("switch", "autoplay", "Lecture automatique", icon="mdi:play-box-outline",
               command_topic=command("autoplay"), payload_on="ON", payload_off="OFF",
               entity_category="config", **value("autoplay")),
        entity("switch", "autoplay_only_if_on", "Lecture auto seulement si allumé",
               icon="mdi:power-plug-outline", command_topic=command("autoplay_only_if_on"),
               payload_on="ON", payload_off="OFF", entity_category="config",
               **value("autoplay_only_if_on")),
        entity("select", "autoplay_player", "Lecteur par défaut", icon="mdi:speaker",
               command_topic=command("autoplay_player"), options=player_names,
               entity_category="config", **value("autoplay_player")),
        entity("select", "rip_format", "Format d'extraction", icon="mdi:file-music",
               command_topic=command("rip_format"), options=list(FORMATS),
               entity_category="config", **value("rip_format")),
        entity("switch", "rip_secure", "Extraction sécurisée", icon="mdi:shield-check",
               command_topic=command("rip_secure"), payload_on="ON", payload_off="OFF",
               entity_category="config", **value("rip_secure")),
        entity("image", "cover", "Pochette", image_topic=COVER, content_type="image/jpeg"),
    ]


def command_value(object_id, payload, players):
    """Turn an MQTT command payload into (action, value) for main.py."""
    text = payload.decode("utf-8", "replace").strip()
    if object_id in ("autoplay", "autoplay_only_if_on", "rip_secure"):
        return object_id, text.upper() == "ON"
    if object_id == "autoplay_player":
        if text == NO_PLAYER:
            return object_id, ""
        match = next((p["id"] for p in players if p["name"] == text), None)
        return (object_id, match) if match else (None, None)
    if object_id == "rip_format":
        return (object_id, FORMATS[text]) if text in FORMATS else (None, None)
    if object_id == "read_ahead_mode":
        return (object_id, READ_AHEAD[text]) if text in READ_AHEAD else (None, None)
    if object_id in ("eject", "insert", "rip", "rip_cancel", "ma_sync"):
        return object_id, None
    return None, None


class HaBridge:
    def __init__(self, version, get_state, run_action, get_players, get_cover,
                 client_factory=None):
        self.version = version
        self.get_state = get_state
        self.run_action = run_action
        self.get_players = get_players
        self.get_cover = get_cover
        self.client_factory = client_factory or _paho_client
        self.client = None
        self.players = []
        self._last_state = None
        self._last_cover_key = _UNSET
        self._announced = set()
        self.connected = False
        self.error = None

    # ---- connection ---------------------------------------------------------

    def start(self, broker):
        self.client = self.client_factory()
        self.client.will_set(AVAILABILITY, "offline", retain=True)
        if broker.get("username"):
            self.client.username_pw_set(broker["username"], broker.get("password"))
        if broker.get("ssl"):
            self.client.tls_set()
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self.client.connect_async(broker["host"], broker["port"], keepalive=60)
        self.client.loop_start()
        threading.Thread(target=self._publish_loop, daemon=True).start()
        print(f"[CD Player] MQTT: connecting to {broker['host']}:{broker['port']}", flush=True)

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if getattr(reason_code, "is_failure", reason_code not in (0, None)):
            self.error = f"Connexion MQTT refusée : {reason_code}"
            print(f"[CD Player] {self.error}", flush=True)
            return
        self.connected, self.error = True, None
        print("[CD Player] MQTT connected: Home Assistant entities announced.", flush=True)
        client.subscribe(f"{BASE}/cmd/+")
        client.subscribe(f"{DISCOVERY_PREFIX}/status")
        self.announce(force=True)
        client.publish(AVAILABILITY, "online", retain=True)
        self._last_state = None
        self._last_cover_key = _UNSET
        self.publish_state()

    def _on_disconnect(self, client, userdata, *args):
        self.connected = False
        print("[CD Player] MQTT disconnected.", flush=True)

    # ---- discovery and state ------------------------------------------------

    def announce(self, force=False):
        """Publish the discovery configs (again when the players change)."""
        try:
            players = self.get_players()
        except RuntimeError:
            players = self.players
        key = tuple((p["id"], p["name"]) for p in players)
        if not force and key == tuple((p["id"], p["name"]) for p in self.players):
            return
        self.players = players
        for component, object_id, config in entity_configs(self.version, players):
            topic = f"{DISCOVERY_PREFIX}/{component}/{NODE}/{object_id}/config"
            self.client.publish(topic, json.dumps(config, ensure_ascii=False), retain=True)

    def state_payload(self, state):
        """The JSON state message that every entity reads its value from."""
        player = next((p["name"] for p in self.players
                       if p["id"] == state.get("autoplay_player")), NO_PLAYER)
        fmt = next((label for label, value in FORMATS.items()
                    if value == state.get("rip_format")), "FLAC")
        on = lambda flag: "ON" if flag else "OFF"  # noqa: E731
        return {
            "disc": state.get("disc_label") or "",
            "artist": state.get("artist") or "",
            "album": state.get("album") or "",
            "track_count": state.get("track_count") or 0,
            "rip_percent": state.get("rip_percent") or 0,
            "rip_message": (state.get("rip_message") or "")[:250],
            "read_ahead_percent": state.get("read_ahead_percent") or 0,
            "disc_present": on(state.get("disc_present")),
            "playing": on(state.get("playing")),
            "autoplay": on(state.get("autoplay")),
            "autoplay_only_if_on": on(state.get("autoplay_only_if_on")),
            "autoplay_player": player,
            "rip_format": fmt,
            "rip_secure": on(state.get("rip_secure")),
            "read_ahead_mode": next((label for label, v in READ_AHEAD.items()
                                     if v == state.get("read_ahead_mode")),
                                    "Piste en cours et suivante"),
        }

    def publish_state(self):
        if not self.client or not self.connected:
            return
        state = self.get_state()
        payload = self.state_payload(state)
        message = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if message != self._last_state:
            self.client.publish(STATE, message, retain=True)
            self.client.publish(ATTRIBUTES, json.dumps(state.get("attributes") or {},
                                                       ensure_ascii=False), retain=True)
            self._last_state = message
        cover_key = state.get("cover_key")
        if cover_key != self._last_cover_key:
            cover = self.get_cover() if cover_key else None
            # An empty retained message would delete the image: send a blank pixel.
            self.client.publish(COVER, cover[1] if cover else BLANK_JPEG, retain=True)
            self._last_cover_key = cover_key

    def _publish_loop(self):
        last_announce = time.monotonic()
        while True:
            time.sleep(PUBLISH_INTERVAL)
            try:
                if self.connected and time.monotonic() - last_announce > 60:
                    last_announce = time.monotonic()
                    self.announce()  # New Music Assistant players show up.
                self.publish_state()
            except Exception as exc:  # noqa: BLE001 - keep publishing
                print(f"[CD Player] MQTT publish failed: {exc}", flush=True)

    # ---- commands -------------------------------------------------------------

    def _on_message(self, client, userdata, message):
        if message.topic == f"{DISCOVERY_PREFIX}/status":
            if message.payload == b"online":  # Home Assistant restarted.
                self.announce(force=True)
                client.publish(AVAILABILITY, "online", retain=True)
                self._last_state = None
                self._last_cover_key = _UNSET
            return
        object_id = message.topic.rsplit("/", 1)[-1]
        action, value = command_value(object_id, message.payload, self.players)
        if action is None:
            print(f"[CD Player] MQTT: ignored {message.topic}", flush=True)
            return
        threading.Thread(target=self._run, args=(action, value), daemon=True).start()

    def _run(self, action, value):
        try:
            self.run_action(action, value)
        except Exception as exc:  # noqa: BLE001 - report to the log only
            print(f"[CD Player] Action {action} failed: {exc}", flush=True)
        self.publish_state()


_UNSET = object()  # Forces the first cover message.


def _paho_client():
    import paho.mqtt.client as mqtt

    return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="cd_player")


# 8x8 grey JPEG, shown by the image entity when there is no cover.
BLANK_JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010200000100010000fffe00104c61766336302e33312e31303200ffdb"
    "00430008040404040405050505050506060606060606060606060606070707080808070707060607"
    "07080808080909090808080809090a0a0a0c0c0b0b0e0e0e111114ffc4004c000101000000000000"
    "00000000000000000007010101000000000000000000000000000002031001000000000000000000"
    "00000000000000110100000000000000000000000000000000ffc000110800080008030122000211"
    "00031100ffda000c03010002110311003f009700b03fffd9"
)
