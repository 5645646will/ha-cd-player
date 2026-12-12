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
        """[{id, name, available, powered, state}] of Music Assistant's players."""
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
        instances = self.subsonic_instances()
        if not instances:
            raise RuntimeError("Aucun provider Open Subsonic trouvé dans Music Assistant.")
        uris = [f"{instances[0]}://album/{item}" for item in album_item_ids]
        self.command("player_queues/play_media", queue_id=player_id,
                     media=uris if len(uris) > 1 else uris[0], option="replace")
        return uris


def player_is_on(player):
    """True when the player can be reached and is not switched off.

    Players without power control report `powered` as None: count them as on.
    """
    return bool(player.get("available")) and player.get("powered") is not False
