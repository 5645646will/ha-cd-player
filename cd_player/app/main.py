#!/usr/bin/env python3
"""CD Player: disc identification, CD streaming and Music Assistant playback."""

import ipaddress
import json
import os
import platform
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cdaudio
import homeassistant

DEVICE = os.environ.get("CD_DEVICE", "/dev/sr0")
PORT = int(os.environ.get("PORT", "8099"))
STREAM_PORT = int(os.environ.get("STREAM_PORT", "8098"))
INGRESS_PROXY_IP = "172.30.32.2"
VERSION = "0.4.0"
USER_AGENT = f"HA-CD-Player/{VERSION} (https://github.com/5645646will/ha-cd-player)"

OPTIONS = homeassistant.load_options()
READER = cdaudio.DriveReader(DEVICE, paranoia=bool(OPTIONS.get("paranoia")))

# Everything we know about the inserted disc, keyed by its disc id, so that
# the drive is not queried again while it is busy streaming audio.
_disc_lock = threading.Lock()
_disc_cache = {"disc_id": None, "toc": None, "tracks": None, "identity": None}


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
            if READER.busy and _disc_cache["disc_id"]:
                # Querying the drive now would interrupt playback.
                result["disc_present"] = True
                result["disc_id"] = _disc_cache["disc_id"]
                result["track_count"] = len(_disc_cache["tracks"] or [])
            else:
                try:
                    disc = read_disc_toc()
                    result["disc_present"] = True
                    result["disc_id"] = disc["disc_id"]
                    result["track_count"] = disc["track_count"]
                except RuntimeError:
                    # An empty drive is a normal state; the UI polls for insertion.
                    forget_disc()
    result["streaming"] = READER.busy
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


def forget_disc():
    with _disc_lock:
        _disc_cache.update(disc_id=None, toc=None, tracks=None, identity=None)


def current_disc(use_cache_only=False):
    """TOC and sector-exact track list of the inserted disc (cached)."""
    if use_cache_only or READER.busy:
        with _disc_lock:
            if _disc_cache["disc_id"] and _disc_cache["tracks"]:
                return dict(_disc_cache)
        if use_cache_only:
            raise RuntimeError("Aucun CD en mémoire : rechargez la page du lecteur.")
    toc = read_disc_toc()
    with _disc_lock:
        if _disc_cache["disc_id"] == toc["disc_id"] and _disc_cache["tracks"]:
            return dict(_disc_cache)
    tracks = cdaudio.read_tracks(DEVICE)
    with _disc_lock:
        if _disc_cache["disc_id"] != toc["disc_id"]:
            _disc_cache.update(identity=None)
        _disc_cache.update(disc_id=toc["disc_id"], toc=toc, tracks=tracks)
        return dict(_disc_cache)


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




def identify_cached():
    """MusicBrainz identification, looked up once per disc."""
    disc = current_disc()
    if disc["identity"] is not None:
        return disc["identity"]
    identity = identify_with_musicbrainz()
    with _disc_lock:
        if _disc_cache["disc_id"] == disc["disc_id"]:
            _disc_cache["identity"] = identity
    return identity


def track_metadata(disc, number):
    """Title/artist/album for a track from the cached MusicBrainz result."""
    release = ((disc.get("identity") or {}).get("releases") or [None])[0]
    meta = {"title": f"Piste {number}", "artist": None, "album": "CD audio"}
    if not release:
        return meta
    meta["album"] = release.get("title") or meta["album"]
    meta["artist"] = release.get("artist")
    for track in release.get("tracks", []):
        if str(track.get("position")) == str(number):
            meta["title"] = track.get("title") or meta["title"]
            meta["artist"] = track.get("artist") or meta["artist"]
    meta["cover_art_url"] = release.get("cover_art_url")
    return meta


def track_urls(disc, base_url):
    # The disc id in the URL keeps Music Assistant from reusing metadata it
    # cached for the same track number of a previous disc.
    disc_id = urllib.parse.quote(disc["disc_id"], safe="")
    return [
        f"{base_url}/cd/track/{track['number']}.wav?disc={disc_id}"
        for track in disc["tracks"]
    ]


def play_disc(first_track=None):
    """Send the inserted disc to the configured Music Assistant player."""
    player = (OPTIONS.get("music_assistant_player") or "").strip()
    if not player:
        raise RuntimeError(
            "Aucun lecteur Music Assistant configuré "
            "(option music_assistant_player de l'add-on)."
        )
    try:
        identify_cached()  # Track titles in the WAV tags, best effort.
    except RuntimeError as exc:
        print(f"[CD Player] Playing without metadata: {exc}", flush=True)
    disc = current_disc()
    urls = track_urls(disc, homeassistant.stream_base_url(OPTIONS, STREAM_PORT))
    numbers = [track["number"] for track in disc["tracks"]]
    if first_track is not None:
        if first_track not in numbers:
            raise RuntimeError(f"La piste {first_track} n'existe pas sur ce CD.")
        urls = urls[numbers.index(first_track):]
    print(f"[CD Player] Playing {len(urls)} track(s) on {player}: {urls[0]}", flush=True)
    homeassistant.play_on_music_assistant(player, urls)
    return {"player": player, "tracks": len(urls), "first_url": urls[0]}


def auto_play_watcher():
    """Start playback on the configured player when a new disc is inserted."""
    # A disc already in the drive when the add-on starts (e.g. after a
    # reboot) is not played automatically.
    try:
        last_disc = read_disc_toc()["disc_id"]
    except RuntimeError:
        last_disc = None
    while True:
        time.sleep(5)
        if READER.busy:
            continue
        try:
            disc_id = read_disc_toc()["disc_id"]
        except RuntimeError:
            last_disc = None
            continue
        if disc_id == last_disc:
            continue
        last_disc = disc_id
        try:
            play_disc()
        except Exception as exc:
            print(f"[CD Player] Auto play failed: {exc}", flush=True)


def send_json(handler, payload, status=200):
    body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def read_json_body(handler):
    length = int(handler.headers.get("Content-Length") or 0)
    if not length:
        return {}
    try:
        return json.loads(handler.rfile.read(min(length, 65536)).decode("utf-8"))
    except ValueError:
        return {}


def is_local_client(address):
    """Stream port: only loopback, the Docker networks and the private LAN."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_private or ip.is_loopback or ip.is_link_local


class StreamHandler(BaseHTTPRequestHandler):
    """Unauthenticated audio stream for Music Assistant, on STREAM_PORT."""

    protocol_version = "HTTP/1.1"

    def do_HEAD(self):
        self.handle_stream(head=True)

    def do_GET(self):
        self.handle_stream(head=False)

    def handle_stream(self, head):
        if not is_local_client(self.client_address[0]):
            self.send_error(403, "Local network only")
            return
        path, _, query = self.path.partition("?")
        params = urllib.parse.parse_qs(query)

        if path == "/cd/disc.json":
            try:
                disc = current_disc()
            except RuntimeError as exc:
                send_json(self, {"error": str(exc)}, 404)
                return
            base = homeassistant.stream_base_url(OPTIONS, STREAM_PORT)
            send_json(self, {
                "disc_id": disc["disc_id"],
                "tracks": [
                    dict(track, url=url, **track_metadata(disc, track["number"]))
                    for track, url in zip(disc["tracks"], track_urls(disc, base))
                ],
            })
            return

        if path == "/cd/playlist.m3u":
            self.send_playlist(head)
            return

        match = re.fullmatch(r"/cd/track/(\d+)\.wav", path)
        if not match:
            self.send_error(404)
            return
        self.send_track(int(match.group(1)), params.get("disc", [None])[0], head)

    def send_playlist(self, head):
        try:
            disc = current_disc()
        except RuntimeError as exc:
            self.send_error(404, str(exc))
            return
        base = homeassistant.stream_base_url(OPTIONS, STREAM_PORT)
        lines = ["#EXTM3U"]
        for track, url in zip(disc["tracks"], track_urls(disc, base)):
            meta = track_metadata(disc, track["number"])
            label = " - ".join(filter(None, [meta["artist"], meta["title"]]))
            lines += [f"#EXTINF:{int(track['duration_s'])},{label}", url]
        body = ("\n".join(lines) + "\n").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "audio/x-mpegurl; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def send_track(self, number, wanted_disc, head):
        try:
            disc = current_disc()
        except RuntimeError as exc:
            self.send_error(404, str(exc))
            return
        if wanted_disc and wanted_disc != disc["disc_id"]:
            self.send_error(404, "Ce CD n'est plus dans le lecteur")
            return
        track = next((t for t in disc["tracks"] if t["number"] == number), None)
        if track is None:
            self.send_error(404, "Piste inconnue")
            return

        meta = track_metadata(disc, number)
        data_bytes = track["sectors"] * cdaudio.SECTOR_BYTES
        header = cdaudio.wav_header(
            data_bytes, meta["title"], meta["artist"], meta["album"], str(number)
        )
        total = len(header) + data_bytes
        try:
            byte_range = cdaudio.parse_range(self.headers.get("Range"), total)
        except ValueError:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{total}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        start, end = byte_range or (0, total - 1)

        self.send_response(206 if byte_range else 200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if byte_range:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if head:
            return

        remaining = end - start + 1
        try:
            if start < len(header):
                part = header[start:start + remaining]
                self.wfile.write(part)
                remaining -= len(part)
                start = len(header)
            if remaining <= 0:
                return
            offset = start - len(header)
            sector, skip = divmod(offset, cdaudio.SECTOR_BYTES)
            pending_skip = [skip]

            def write(chunk):
                if pending_skip[0]:
                    cut = min(pending_skip[0], len(chunk))
                    chunk = chunk[cut:]
                    pending_skip[0] -= cut
                if chunk:
                    self.wfile.write(chunk)

            READER.stream(number, sector, remaining + skip, write)
        except (BrokenPipeError, ConnectionResetError):
            pass  # The player closed the connection (seek, stop, next track).
        self.close_connection = True

    def log_message(self, fmt, *args):
        print("[STREAM] " + fmt % args, flush=True)


class Handler(BaseHTTPRequestHandler):
    def ingress_only(self):
        # Keep the add-on UI accessible only through Home Assistant Ingress.
        if self.client_address[0] != INGRESS_PROXY_IP:
            self.send_error(403, "Ingress access only")
            return False
        return True

    def do_POST(self):
        if not self.ingress_only():
            return
        path = self.path.rstrip("/")
        if path == "/api/play":
            body = read_json_body(self)
            track = body.get("track")
            try:
                send_json(self, play_disc(int(track) if track else None))
            except (RuntimeError, ValueError) as exc:
                print(f"[CD Player] Play error: {exc}", flush=True)
                send_json(self, {"error": str(exc)}, 502)
            return
        if path == "/api/stop":
            player = (OPTIONS.get("music_assistant_player") or "").strip()
            error = None
            if player:
                try:
                    homeassistant.stop_player(player)
                except RuntimeError as exc:
                    error = str(exc)
            READER.stop()
            send_json(self, {"stopped": True, "error": error})
            return
        self.send_error(404)

    def do_GET(self):
        if not self.ingress_only():
            return

        if self.path in ("/api/status", "/api/status/"):
            status = device_status()
            status["music_assistant_player"] = OPTIONS.get("music_assistant_player")
            send_json(self, status)
            return

        if self.path in ("/api/tracks", "/api/tracks/"):
            try:
                disc = current_disc()
                send_json(self, {
                    "disc_id": disc["disc_id"],
                    "tracks": [
                        dict(track, **track_metadata(disc, track["number"]))
                        for track in disc["tracks"]
                    ],
                })
            except RuntimeError as exc:
                send_json(self, {"error": str(exc)}, 404)
            return

        if self.path in ("/api/players", "/api/players/"):
            try:
                send_json(self, {"players": homeassistant.music_assistant_players()})
            except RuntimeError as exc:
                send_json(self, {"error": str(exc)}, 502)
            return

        if self.path in ("/api/identify", "/api/identify/"):
            try:
                send_json(self, identify_cached())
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

        body = INDEX_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print("[HTTP] " + fmt % args, flush=True)


INDEX_HTML = """<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CD Player</title>
<style>
body{font:16px system-ui;max-width:850px;margin:3rem auto;padding:0 1rem;background:#111827;color:#f9fafb}
main{background:#1f2937;padding:1.5rem;border-radius:12px}
button{background:#2563eb;color:white;border:0;border-radius:8px;padding:.8rem 1rem;font-size:1rem;cursor:pointer}
button.small{padding:.3rem .6rem;font-size:.9rem}
button.secondary{background:#374151}
button:disabled{opacity:.6;cursor:wait}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#111827;padding:1rem;border-radius:8px}
table{width:100%;border-collapse:collapse;margin:1rem 0}
td{padding:.4rem;border-bottom:1px solid #374151}
td.num,td.dur{color:#9ca3af;width:3.5rem}
.row{display:flex;gap:.5rem;flex-wrap:wrap;align-items:center}
#message{color:#93c5fd}
details{margin-top:1.5rem}
</style>
</head>
<body><main>
<h1>CD Audio Player</h1>
<div id="album" style="display:none;align-items:flex-start;gap:1rem;margin:1rem 0">
<img id="cover" alt="Pochette de l'album" style="width:180px;max-width:40%;border-radius:8px">
<div id="album-info"></div>
</div>
<div class="row">
<button id="play">Lire le CD dans Music Assistant</button>
<button id="stop" class="secondary">Arrêter</button>
<button id="identify" class="secondary">Identifier le CD</button>
</div>
<p id="player"></p>
<p id="message"></p>
<table id="tracks"></table>
<details><summary>Diagnostic</summary>
<h2>Lecteur</h2>
<pre id="status">Chargement…</pre>
<h2>MusicBrainz</h2>
<pre id="result">En attente d'un CD audio.</pre>
</details>
</main>
<script>
const $=id=>document.getElementById(id);
const output=$('result'),button=$('identify'),album=$('album'),cover=$('cover'),albumInfo=$('album-info');
let lastDiscId=null,identifying=false;

function fmt(s){s=Math.round(s);return Math.floor(s/60)+':'+String(s%60).padStart(2,'0');}

async function loadTracks(){
 const table=$('tracks');
 try{
  const r=await fetch('./api/tracks',{cache:'no-store'});
  const data=await r.json();
  if(!r.ok)throw new Error(data.error);
  table.innerHTML='';
  for(const t of data.tracks){
   const tr=table.insertRow();
   tr.insertCell().textContent=t.number;tr.cells[0].className='num';
   tr.insertCell().textContent=[t.title,t.artist].filter(Boolean).join(' — ');
   tr.insertCell().textContent=fmt(t.duration_s);tr.cells[2].className='dur';
   const b=document.createElement('button');b.className='small';b.textContent='▶';
   b.title='Lire à partir de cette piste';b.onclick=()=>play(t.number);
   tr.insertCell().appendChild(b);
  }
 }catch(e){table.innerHTML='';}
}

async function play(track){
 $('message').textContent='Envoi du CD à Music Assistant…';
 try{
  const r=await fetch('./api/play',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(track?{track}:{})});
  const data=await r.json();
  if(!r.ok)throw new Error(data.error);
  $('message').textContent=data.tracks+' piste(s) envoyée(s) à '+data.player+'.';
 }catch(e){$('message').textContent='Erreur : '+e.message;}
}

async function identifyDisc(){
 if(identifying)return;
 identifying=true;button.disabled=true;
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
  }else{album.style.display='none';}
 }catch(e){output.textContent='Erreur : '+e.message;}
 finally{identifying=false;button.disabled=false;loadTracks();}
}

async function pollStatus(){
 try{
  const response=await fetch('./api/status',{cache:'no-store'});
  const data=await response.json();
  $('status').textContent=JSON.stringify(data,null,2);
  $('player').textContent=data.music_assistant_player
   ?'Lecteur Music Assistant : '+data.music_assistant_player
   :'Aucun lecteur Music Assistant configuré : renseignez l’option music_assistant_player de l’add-on.';
  $('play').disabled=!data.disc_present||!data.music_assistant_player;
  if(data.disc_present&&data.disc_id&&data.disc_id!==lastDiscId){
   lastDiscId=data.disc_id;
   loadTracks();
   identifyDisc();
  }else if(!data.disc_present){
   lastDiscId=null;album.style.display='none';$('tracks').innerHTML='';
   output.textContent='En attente d’un CD audio.';
  }
 }catch(e){$('status').textContent='Erreur : '+e.message;}
}
button.addEventListener('click',identifyDisc);
$('play').addEventListener('click',()=>play());
$('stop').addEventListener('click',()=>fetch('./api/stop',{method:'POST'}));
pollStatus();
setInterval(pollStatus,4000);
</script></body></html>"""


def serve(server_class, port, handler):
    server = server_class(("0.0.0.0", port), handler)
    server.daemon_threads = True
    print(f"[CD Player] {handler.__name__} listening on 0.0.0.0:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    threading.Thread(
        target=serve, args=(ThreadingHTTPServer, STREAM_PORT, StreamHandler),
        daemon=True,
    ).start()
    if OPTIONS.get("auto_play"):
        threading.Thread(target=auto_play_watcher, daemon=True).start()
    serve(ThreadingHTTPServer, PORT, Handler)
