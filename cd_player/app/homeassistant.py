"""Add-on options and calls to Home Assistant through the Supervisor API."""

import json
import os
import urllib.error
import urllib.request

OPTIONS_FILE = os.environ.get("OPTIONS_FILE", "/data/options.json")
SUPERVISOR_URL = os.environ.get("SUPERVISOR_URL", "http://supervisor")

DEFAULT_OPTIONS = {
    "music_assistant_player": "",
    "auto_play": False,
    "stream_base_url": "",
    "paranoia": False,
}


def load_options():
    options = dict(DEFAULT_OPTIONS)
    try:
        with open(OPTIONS_FILE, encoding="utf-8") as handle:
            options.update(json.load(handle))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        print(f"[CD Player] Cannot read {OPTIONS_FILE}: {exc}", flush=True)
    return options


def _token():
    return os.environ.get("SUPERVISOR_TOKEN")


def _request(method, path, payload=None, timeout=15):
    token = _token()
    if not token:
        raise RuntimeError("SUPERVISOR_TOKEN absent : API Home Assistant indisponible.")
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        SUPERVISOR_URL + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"Home Assistant a répondu HTTP {exc.code} : {detail}")
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError(f"API Home Assistant inaccessible : {exc}")
    return json.loads(body) if body else None


def host_ip():
    """Primary IPv4 address of the Home Assistant host, or None."""
    try:
        info = _request("GET", "/network/info")
    except RuntimeError as exc:
        print(f"[CD Player] Network info unavailable: {exc}", flush=True)
        return None
    interfaces = (info or {}).get("data", {}).get("interfaces", [])
    interfaces.sort(key=lambda item: not item.get("primary"))
    for interface in interfaces:
        for address in (interface.get("ipv4") or {}).get("address") or []:
            return address.split("/")[0]
    return None


def stream_base_url(options, port):
    """URL that Music Assistant uses to fetch the CD stream."""
    configured = (options.get("stream_base_url") or "").strip().rstrip("/")
    if configured:
        return configured
    # GUESS: Music Assistant runs on the same host and can reach the port
    # published by this add-on on the host's LAN address.
    address = host_ip() or "127.0.0.1"
    return f"http://{address}:{port}"


def music_assistant_players():
    """media_player entities provided by the Music Assistant integration."""
    states = _request("GET", "/core/api/states") or []
    players = []
    for state in states:
        entity_id = state.get("entity_id", "")
        attributes = state.get("attributes", {})
        if not entity_id.startswith("media_player."):
            continue
        # GUESS: MA players carry the `mass_player_type` attribute.
        if "mass_player_type" not in attributes:
            continue
        players.append({
            "entity_id": entity_id,
            "name": attributes.get("friendly_name") or entity_id,
            "state": state.get("state"),
        })
    players.sort(key=lambda item: item["name"].lower())
    return players


def play_on_music_assistant(entity_id, urls):
    """Replace the player's queue with the given track URLs and play."""
    return _request("POST", "/core/api/services/music_assistant/play_media", {
        "entity_id": entity_id,
        "media_id": urls,
        "media_type": "track",
        "enqueue": "replace",
    }, timeout=60)


def stop_player(entity_id):
    return _request("POST", "/core/api/services/media_player/media_stop", {
        "entity_id": entity_id,
    })
