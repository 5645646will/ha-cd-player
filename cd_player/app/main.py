#!/usr/bin/env python3
"""CD Player diagnostic UI and MusicBrainz disc identification."""

import json
import os
import platform
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEVICE = os.environ.get("CD_DEVICE", "/dev/sr0")
PORT = int(os.environ.get("PORT", "8099"))
INGRESS_PROXY_IP = "172.30.32.2"
USER_AGENT = "HA-CD-Player/0.2.0 (https://github.com/5645646will/ha-cd-player)"


def device_status():
    result = {
        "device": DEVICE,
        "exists": os.path.exists(DEVICE),
        "architecture": platform.machine(),
        "readable": False,
        "open_error": None,
    }
    if result["exists"]:
        try:
            fd = os.open(DEVICE, os.O_RDONLY | os.O_NONBLOCK)
            os.close(fd)
            result["readable"] = True
        except OSError as exc:
            result["open_error"] = f"{exc.__class__.__name__}: {exc}"
    return result


def read_disc_toc():
    """Calculate the MusicBrainz disc ID and table of contents."""
    try:
        completed = subprocess.run(
            ["cd-discid", DEVICE],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except FileNotFoundError:
        raise RuntimeError("La commande cd-discid n'est pas installée.")
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        raise RuntimeError(f"Impossible de lire la TOC du CD : {detail}")
    except subprocess.TimeoutExpired:
        raise RuntimeError("Délai dépassé pendant la lecture du CD.")

    values = completed.stdout.strip().split()
    if len(values) < 4:
        raise RuntimeError(f"Réponse cd-discid inattendue : {completed.stdout.strip()}")

    disc_id = values[0]
    first_track, last_track, leadout = map(int, values[1:4])
    offsets = [int(value) for value in values[4:]]
    if len(offsets) != last_track - first_track + 1:
        raise RuntimeError("La table des matières retournée est incomplète.")

    toc = " ".join(map(str, [first_track, last_track, leadout] + offsets))
    return {
        "disc_id": disc_id,
        "first_track": first_track,
        "last_track": last_track,
        "track_count": last_track - first_track + 1,
        "leadout": leadout,
        "offsets": offsets,
        "toc": toc,
    }


def artist_credit_to_string(credit):
    """Flatten MusicBrainz artist-credit entries, including join phrases."""
    parts = []
    for item in credit or []:
        if isinstance(item, dict):
            parts.append(item.get("name") or item.get("artist", {}).get("name", ""))
            parts.append(item.get("joinphrase", ""))
        else:
            parts.append(str(item))
    return "".join(parts).strip()


def identify_with_musicbrainz():
    disc = read_disc_toc()
    query = urllib.parse.urlencode({
        "toc": disc["toc"],
        "inc": "artists+recordings",
        "fmt": "json",
        "cdstubs": "no",
    })
    url = (
        "https://musicbrainz.org/ws/2/discid/"
        + urllib.parse.quote(disc["disc_id"], safe="")
        + "?"
        + query
    )
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )

    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {
                "identified": False,
                "message": "Aucune correspondance MusicBrainz pour ce CD.",
                "disc": disc,
                "releases": [],
            }
        raise RuntimeError(f"MusicBrainz a répondu HTTP {exc.code}.")
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError(f"Service MusicBrainz inaccessible : {exc}")

    releases = []
    for release in data.get("releases", []):
        artist = artist_credit_to_string(release.get("artist-credit"))
        media_list = release.get("media", [])
        matching_media = next(
            (
                media for media in media_list
                if len(media.get("tracks", [])) == disc["track_count"]
            ),
            media_list[0] if media_list else {},
        )

        tracks = []
        for track in matching_media.get("tracks", []):
            recording = track.get("recording", {})
            track_artist = artist_credit_to_string(
                recording.get("artist-credit")
            )
            tracks.append({
                "position": track.get("position"),
                "number": track.get("number"),
                "title": track.get("title") or recording.get("title"),
                "artist": track_artist or artist,
                "length_ms": track.get("length") or recording.get("length"),
            })

        releases.append({
            "id": release.get("id"),
            "title": release.get("title"),
            "artist": artist,
            "date": release.get("date"),
            "country": release.get("country"),
            "barcode": release.get("barcode"),
            "track_count": len(tracks),
            "tracks": tracks,
        })

    return {
        "identified": bool(releases),
        "message": (
            f"{len(releases)} édition(s) trouvée(s) dans MusicBrainz."
            if releases else "Aucune édition trouvée dans MusicBrainz."
        ),
        "disc": disc,
        "releases": releases,
    }


def send_json(handler, payload, status=200):
    body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        # Keep the add-on accessible only through Home Assistant Ingress.
        if self.client_address[0] != INGRESS_PROXY_IP:
            self.send_error(403, "Ingress access only")
            return

        if self.path in ("/api/status", "/api/status/"):
            send_json(self, device_status())
            return

        if self.path in ("/api/identify", "/api/identify/"):
            try:
                send_json(self, identify_with_musicbrainz())
            except RuntimeError as exc:
                send_json(self, {"error": str(exc)}, 502)
            except Exception as exc:
                print(f"[CD Player] Identification error: {exc}", flush=True)
                send_json(
                    self,
                    {"error": "Erreur inattendue pendant l'identification."},
                    500,
                )
            return

        body = """<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CD Player</title>
<style>
body{font:16px system-ui;max-width:850px;margin:3rem auto;padding:0 1rem;background:#111827;color:#f9fafb}
main{background:#1f2937;padding:1.5rem;border-radius:12px}
button{background:#2563eb;color:white;border:0;border-radius:8px;padding:.8rem 1rem;font-size:1rem;cursor:pointer}
button:disabled{opacity:.6;cursor:wait}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#111827;padding:1rem;border-radius:8px}
</style>
</head>
<body><main>
<h1>CD Audio Player</h1>
<p>Étape 2 — Identification du CD avec MusicBrainz.</p>
<h2>Lecteur</h2>
<pre id="status">Chargement…</pre>
<button id="identify">Identifier le CD</button>
<h2>Résultat MusicBrainz</h2>
<pre id="result">En attente d'une identification.</pre>
</main>
<script>
fetch('./api/status').then(r=>r.json()).then(v=>{
 document.getElementById('status').textContent=JSON.stringify(v,null,2);
}).catch(e=>{
 document.getElementById('status').textContent='Erreur : '+e;
});
document.getElementById('identify').addEventListener('click',async()=>{
 const output=document.getElementById('result');
 const button=document.getElementById('identify');
 button.disabled=true;
 output.textContent='Lecture du CD et interrogation de MusicBrainz…';
 try{
  const response=await fetch('./api/identify');
  const data=await response.json();
  output.textContent=JSON.stringify(data,null,2);
 }catch(e){
  output.textContent='Erreur : '+e;
 }finally{
  button.disabled=false;
 }
});
</script></body></html>""".encode("utf-8")

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print("[HTTP] " + fmt % args, flush=True)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"[CD Player] Listening on 0.0.0.0:{PORT}", flush=True)
    server.serve_forever()
