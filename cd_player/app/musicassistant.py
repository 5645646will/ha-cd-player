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
