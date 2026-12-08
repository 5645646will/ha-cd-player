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
USER_AGENT = "HA-CD-Player/0.3.1 (https://github.com/5645646will/ha-cd-player)"


def device_status():
    result = {
        "device": DEVICE,
        "exists": os.path.exists(DEVICE),
        "architecture": platform.machine(),
        "readable": False,
        "open_error": None,
        "disc_present": False,
        "disc_id": None,
        "track_count": None,
    }
    if result["exists"]:
        try:
            fd = os.open(DEVICE, os.O_RDONLY | os.O_NONBLOCK)
            os.close(fd)
            result["readable"] = True
        except OSError as exc:
            result["open_error"] = f"{exc.__class__.__name__}: {exc}"

        if result["readable"]:
            try:
                disc = read_disc_toc()
                result["disc_present"] = True
                result["disc_id"] = disc["disc_id"]
                result["track_count"] = disc["track_count"]
            except RuntimeError:
                # An empty drive is a normal state; the UI polls for insertion.
                pass
    return result


def parse_discid_output(output):
    """Parse cd-discid output: id, track count, offsets, lead-out."""
    values = output.strip().split()
    if len(values) < 4:
        raise RuntimeError(f"Réponse cd-discid inattendue : {output.strip()}")

    disc_id = values[0]
    try:
        track_count = int(values[1])
        offsets = [int(value) for value in values[2:-1]]
        leadout = int(values[-1])
    except ValueError as exc:
        raise RuntimeError("Réponse cd-discid invalide : valeur numérique attendue.") from exc

    if track_count < 1 or len(offsets) != track_count:
        raise RuntimeError(
            f"Table des matières incomplète : {track_count} piste(s) annoncée(s), "
            f"{len(offsets)} offset(s) reçu(s)."
        )

    return {
        "disc_id": disc_id,
        "first_track": 1,
        "last_track": track_count,
        "track_count": track_count,
        "leadout": leadout,
        "offsets": offsets,
        "toc": " ".join(map(str, [1, track_count, leadout] + offsets)),
    }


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

    return parse_discid_output(completed.stdout)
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

    print(f"[CD Player] MusicBrainz URL: {url}", flush=True)

    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            print(f"[CD Player] MusicBrainz HTTP: {response.status}", flush=True)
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
            "cover_art_url": (
                f"https://coverartarchive.org/release/{release.get('id')}/front-500"
                if release.get("id") else None
            ),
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
                print(f"[CD Player] Identification error: {exc}", flush=True)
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
<h2>Album détecté</h2>
<div id="album" style="display:none;align-items:flex-start;gap:1rem;margin:1rem 0">
<img id="cover" alt="Pochette de l'album" style="width:180px;max-width:40%;border-radius:8px">
<div id="album-info"></div>
</div>
<pre id="result">En attente d'un CD audio.</pre>
</main>
<script>
fetch('./api/status').then(r=>r.json()).then(v=>{
 document.getElementById('status').textContent=JSON.stringify(v,null,2);
}).catch(e=>{
 document.getElementById('status').textContent='Erreur : '+e;
});
const output=document.getElementById('result');
const button=document.getElementById('identify');
const album=document.getElementById('album');
const cover=document.getElementById('cover');
const albumInfo=document.getElementById('album-info');
let lastDiscId=null;
let identifying=false;

async function identifyDisc(){
 if(identifying)return;
 identifying=true;
 button.disabled=true;
 output.textContent='Lecture du CD et interrogation de MusicBrainz…';
 try{
  const response=await fetch('./api/identify');
  const data=await response.json();
  if(!response.ok)throw new Error(data.error||'Erreur d’identification');
  output.textContent=JSON.stringify(data,null,2);
  const release=(data.releases||[])[0];
  if(release){
   albumInfo.textContent=[release.title,release.artist,release.date,release.country].filter(Boolean).join(' — ');
   if(release.cover_art_url){
    cover.onload=()=>{album.style.display='flex';};
    cover.onerror=()=>{album.style.display='none';};
    cover.src=release.cover_art_url;
   }
  }else{
   album.style.display='none';
  }
 }catch(e){
  output.textContent='Erreur : '+e.message;
 }finally{
  identifying=false;
  button.disabled=false;
 }
}

async function pollStatus(){
 try{
  const response=await fetch('./api/status',{cache:'no-store'});
  const data=await response.json();
  document.getElementById('status').textContent=JSON.stringify(data,null,2);
  if(data.disc_present&&data.disc_id&&data.disc_id!==lastDiscId){
   lastDiscId=data.disc_id;
   identifyDisc();
  }else if(!data.disc_present){
   lastDiscId=null;
   album.style.display='none';
   output.textContent='En attente d’un CD audio.';
  }
 }catch(e){
  document.getElementById('status').textContent='Erreur : '+e.message;
 }
}
button.addEventListener('click',identifyDisc);
pollStatus();
setInterval(pollStatus,4000);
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
