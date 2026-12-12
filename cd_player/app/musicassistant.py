"""Ask Music Assistant to resync the CD source after a disc change.

Music Assistant copies the Open Subsonic album into its library during a
provider sync, so a new disc only shows up (and an ejected one only goes
away) after a sync. This calls Music Assistant's HTTP API:
POST <url>/api {"command": ..., "args": ...} with a long-lived token.
"""

import json
import urllib.error
import urllib.request

# GUESS: from the add-on's container, the Home Assistant host (where the
# Music Assistant add-on listens on 8095 in host network mode) is the
# Supervisor network gateway.
DEFAULT_URL = "http://172.30.32.1:8095"
SUBSONIC_DOMAIN = "opensubsonic"


class MusicAssistant:
    def __init__(self, url, token, timeout=20):
        self.url = (url or DEFAULT_URL).rstrip("/")
        self.token = token
        self.timeout = timeout
        self._counter = 0

    def command(self, command, **args):
        self._counter += 1
        body = json.dumps({
            "message_id": str(self._counter),
            "command": command,
            "args": args,
        }).encode("utf-8")
        request = urllib.request.Request(
            self.url + "/api",
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                text = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            raise RuntimeError(f"Music Assistant a répondu HTTP {exc.code} : {detail}")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"Music Assistant injoignable ({self.url}) : {exc}")
        data = json.loads(text) if text else None
        if isinstance(data, dict) and data.get("error_code"):
            raise RuntimeError(f"Music Assistant : {data.get('details') or data}")
        # The API answers either the bare result or {"result": ...}.
        if isinstance(data, dict) and "result" in data and "message_id" in data:
            return data["result"]
        return data

    def subsonic_instances(self):
        """Instance ids of the Open Subsonic providers configured in MA."""
        configs = self.command("config/providers", provider_domain=SUBSONIC_DOMAIN)
        return [
            config.get("instance_id")
            for config in configs or []
            if isinstance(config, dict) and config.get("domain") == SUBSONIC_DOMAIN
            and config.get("instance_id")
        ]

    def sync_subsonic(self):
        """Start a library sync of the Open Subsonic provider(s)."""
        instances = self.subsonic_instances()
        if not instances:
            raise RuntimeError("Aucun provider Open Subsonic trouvé dans Music Assistant.")
        self.command("music/sync", providers=instances)
        return instances

    def players(self):
        """[{id, name, available, powered, power_control, state}] of MA's players."""
        result = []
        for player in self.command("players/all") or []:
            if not isinstance(player, dict) or not player.get("player_id"):
                continue
            if player.get("enabled") is False:
                continue
            result.append({
                "id": player["player_id"],
                "name": player.get("name") or player.get("display_name") or player["player_id"],
                "available": bool(player.get("available", True)),
                "powered": player.get("powered"),
                "power_control": player.get("power_control"),
                "volume": player.get("volume_level"),
                "state": player.get("playback_state") or player.get("state"),
            })
        result.sort(key=lambda p: p["name"].lower())
        return result

    def play_album(self, player_id, album_item_ids):
        """Play the disc's album(s) (Subsonic ids) on a player.

        The provider URI works before the library sync has copied the album.
        """
        if isinstance(album_item_ids, str):
            album_item_ids = [album_item_ids]
        uris = [f"{self._instance()}://album/{item}" for item in album_item_ids]
        self.command("player_queues/play_media", queue_id=player_id,
                     media=uris if len(uris) > 1 else uris[0], option="replace")
        return uris

    def play_tracks(self, player_id, track_ids):
        """Play tracks (Subsonic ids), in order, replacing the queue.

        Not an album with start_item: MA resolves a provider album to its
        library copy, whose track ids differ, and then plays nothing.
        """
        uris = [f"{self._instance()}://track/{item}" for item in track_ids]
        self.command("player_queues/play_media", queue_id=player_id, media=uris,
                     option="replace")
        return uris

    def _instance(self):
        instances = self.subsonic_instances()
        if not instances:
            raise RuntimeError("Aucun provider Open Subsonic trouvé dans Music Assistant.")
        return instances[0]

    def queue(self, player_id):
        """The queue playing on a player (its own, or a group's it follows)."""
        try:
            queue = self.command("player_queues/get_active_queue", player_id=player_id)
        except RuntimeError:
            queue = None
        if not isinstance(queue, dict):
            queue = self.command("player_queues/get", queue_id=player_id)
        return queue if isinstance(queue, dict) else None

    QUEUE_ACTIONS = ("play_pause", "next", "previous", "stop")

    def control(self, player_id, action, value=None):
        """Remote control: queue commands, volume and power."""
        if action in self.QUEUE_ACTIONS:
            queue = self.queue(player_id)
            queue_id = (queue or {}).get("queue_id") or player_id
            self.command(f"player_queues/{action}", queue_id=queue_id)
        elif action == "volume":
            self.command("players/cmd/volume_set", player_id=player_id,
                         volume_level=max(0, min(100, int(value))))
        elif action == "power":
            self.command("players/cmd/power", player_id=player_id, powered=bool(value))
        else:
            raise ValueError(f"commande inconnue : {action}")


def now_playing(player, queue):
    """What the page shows for a player: state, current track and position."""
    queue = queue or {}
    item = queue.get("current_item") or {}
    media = item.get("media_item") or {}
    artists = [a.get("name") for a in media.get("artists") or [] if isinstance(a, dict)]
    album = media.get("album") if isinstance(media.get("album"), dict) else {}
    return {
        "player": {"id": player["id"], "name": player["name"],
                   "available": player.get("available"), "powered": player.get("powered"),
                   "power_control": player.get("power_control"),
                   "volume": player.get("volume")},
        "state": queue.get("state") or player.get("state") or "idle",
        "title": media.get("name") or item.get("name"),
        "artist": ", ".join(a for a in artists if a) or None,
        "album": album.get("name"),
        "duration": item.get("duration") or media.get("duration"),
        "elapsed": queue.get("elapsed_time"),
        "elapsed_at": queue.get("elapsed_time_last_updated"),
        "index": queue.get("current_index"),
        "items": queue.get("items"),
    }


def player_is_on(player):
    """True only when Music Assistant says the player is on.

    `powered` is True when it is on. It is None when the state is unknown:
    MA sends None for a player with power control whose power was never
    read (a speaker behind a smart plug or an HA entity, say). Playing on
    such a player switches it on, so unknown counts as off. A player with no
    power control at all (power_control "none") is always reachable: on.
    """
    if not player.get("available"):
        return False
    powered = player.get("powered")
    if powered is not None:
        return bool(powered)
    return player.get("power_control") == "none"
