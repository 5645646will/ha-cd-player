#!/usr/bin/env python3
"""CD Player diagnostic UI and MusicBrainz disc identification."""

import base64
import fcntl
import hashlib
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

DEVICE = os.environ.get("CD_DEVICE", "/dev/sr0")
PORT = int(os.environ.get("PORT", "8099"))
INGRESS_PROXY_IP = "172.30.32.2"
MUSICBRAINZ_MIN_INTERVAL = 1.1  # seconds; MusicBrainz allows 1 request/second
MUSICBRAINZ_ATTEMPTS = 4
MUSICBRAINZ_MAX_RETRY_DELAY = 10
_identify_lock = threading.Lock()
_identify_cache = {}
_last_musicbrainz_request = 0.0
TOC_READ_TIMEOUT = 30  # seconds; a USB drive can take a while to spin up
USER_AGENT = "HA-CD-Player/0.3.4 (https://github.com/5645646will/ha-cd-player)"


def device_status():
    result = {
        "device": DEVICE,
        "exists": os.path.exists(DEVICE),
        "architecture": platform.machine(),
        "readable": False,
        "open_error": None,
        "drive_status": None,
        "disc_present": False,
        "disc_id": None,
        "track_count": None,
        "disc_error": None,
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
                disc = get_disc()
                result["disc_present"] = True
                result["disc_id"] = disc["disc_id"]
                result["track_count"] = disc["track_count"]
            except NoDiscError:
                # An empty drive is a normal state; the UI polls for insertion.
                pass
            except RuntimeError as exc:
                # A disc is in the drive but its TOC could not be read right
                # now (spin-up, busy drive). Do not report it as removed.
                result["disc_present"] = True
                result["disc_error"] = str(exc)
            result["drive_status"] = DRIVE_STATUS_NAMES.get(_last_drive_status)
    return result


class NoDiscError(RuntimeError):
    """The drive reports no disc, an open tray or no audio disc."""


# Linux CD-ROM ioctls (linux/cdrom.h).
CDROM_MEDIA_CHANGED = 0x5325
CDROM_DRIVE_STATUS = 0x5326
CDSL_CURRENT = 2**31 - 1
CDS_NO_DISC, CDS_TRAY_OPEN, CDS_DRIVE_NOT_READY, CDS_DISC_OK = 1, 2, 3, 4
DRIVE_STATUS_NAMES = {
    0: "no_info", CDS_NO_DISC: "no_disc", CDS_TRAY_OPEN: "tray_open",
    CDS_DRIVE_NOT_READY: "not_ready", CDS_DISC_OK: "disc_ok",
}
_disc_lock = threading.Lock()
_disc_cache = None
_last_drive_status = None


def read_drive_status():
    """Return (drive status, media changed) via ioctl, or (None, True)."""
    try:
        fd = os.open(DEVICE, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None, True
    try:
        try:
            status = fcntl.ioctl(fd, CDROM_DRIVE_STATUS, CDSL_CURRENT)
        except OSError:
            return None, True
        try:
            changed = fcntl.ioctl(fd, CDROM_MEDIA_CHANGED, CDSL_CURRENT) == 1
        except OSError:
            changed = False
        return status, changed
    finally:
        os.close(fd)


def get_disc():
    """Return the current disc's TOC, reading the drive only when needed.

    The UI polls every few seconds; reading the TOC each time keeps the drive
    busy and makes concurrent reads time out. The TOC is cached while the
    drive reports the same disc, and drive access is serialized.
    """
    global _disc_cache, _last_drive_status
    with _disc_lock:
        status, changed = read_drive_status()
        _last_drive_status = status
        if status in (CDS_NO_DISC, CDS_TRAY_OPEN):
            _disc_cache = None
            raise NoDiscError("Aucun disque dans le lecteur.")
        if status == CDS_DRIVE_NOT_READY:
            if _disc_cache is not None and not changed:
                return _disc_cache
            raise RuntimeError("Le lecteur n'est pas encore prêt.")
        if _disc_cache is not None and not changed and status == CDS_DISC_OK:
            return _disc_cache
        try:
            _disc_cache = read_disc_toc()
        except RuntimeError:
            _disc_cache = None
            if status is None:
                # No ioctl support: cannot tell an empty drive from an error.
                raise NoDiscError("Aucun disque lisible.")
            raise
        return _disc_cache


# MusicBrainz disc IDs use offsets that include the 2-second (150-frame)
# lead-in. On Enhanced CDs the trailing data session starts 11400 frames
# after the audio session lead-out, which MusicBrainz uses as the lead-out.
LEAD_IN_FRAMES = 150
DATA_SESSION_GAP_FRAMES = 11400
CD_INFO_TRACK_RE = re.compile(
    r"^\s*(\d+):\s+\d+:\d+:\d+\s+(\d+)\s+(\S+)", re.MULTILINE
)


def musicbrainz_disc_id(first_track, last_track, leadout, offsets):
    """Compute a MusicBrainz disc ID (SHA-1 of the TOC, MusicBrainz base64)."""
    frames = [leadout] + list(offsets) + [0] * (99 - len(offsets))
    data = f"{first_track:02X}{last_track:02X}" + "".join(
        f"{frame:08X}" for frame in frames
    )
    digest = hashlib.sha1(data.encode("ascii")).digest()
    return (
        base64.b64encode(digest).decode("ascii")
        .replace("+", ".").replace("/", "_").replace("=", "-")
    )


def build_disc(first_track, offsets, leadout, source):
    last_track = first_track + len(offsets) - 1
    if not offsets or last_track > 99 or leadout <= offsets[-1]:
        raise RuntimeError("Table des matières du CD incohérente.")
    if any(b <= a for a, b in zip(offsets, offsets[1:])):
        raise RuntimeError("Table des matières du CD incohérente (offsets).")
    return {
        "disc_id": musicbrainz_disc_id(first_track, last_track, leadout, offsets),
        "first_track": first_track,
        "last_track": last_track,
        "track_count": len(offsets),
        "leadout": leadout,
        "offsets": offsets,
        "toc": " ".join(map(str, [first_track, last_track, leadout] + offsets)),
        "source": source,
    }


def parse_cd_info_output(output):
    """Build the MusicBrainz TOC from the cd-info track list (LSN values)."""
    tracks = []
    leadout_lsn = None
    for number, lsn, kind in CD_INFO_TRACK_RE.findall(output):
        if kind == "leadout" or int(number) == 170:
            leadout_lsn = int(lsn)
        else:
            tracks.append((int(number), int(lsn), kind == "audio"))
    if not tracks or leadout_lsn is None:
        raise RuntimeError("Aucune piste trouvée dans la sortie de cd-info.")

    data_tracks_skipped = 0
    # Enhanced CD: drop trailing data track(s), the audio session ends earlier.
    while len(tracks) > 1 and not tracks[-1][2]:
        leadout_lsn = tracks[-1][1] - DATA_SESSION_GAP_FRAMES
        tracks.pop()
        data_tracks_skipped += 1
    if not any(is_audio for _, _, is_audio in tracks):
        raise RuntimeError("Ce disque ne contient aucune piste audio.")

    disc = build_disc(
        tracks[0][0],
        [lsn + LEAD_IN_FRAMES for _, lsn, _ in tracks],
        leadout_lsn + LEAD_IN_FRAMES,
        "cd-info",
    )
    disc["data_tracks_skipped"] = data_tracks_skipped
    return disc


def parse_discid_musicbrainz_output(output):
    """Parse `cd-discid --musicbrainz`: track count, offsets, lead-out (frames)."""
    values = output.strip().split()
    try:
        numbers = [int(value) for value in values]
    except ValueError as exc:
        raise RuntimeError(f"Réponse cd-discid inattendue : {output.strip()}") from exc
    if len(numbers) < 3 or len(numbers) != numbers[0] + 2:
        raise RuntimeError(f"Réponse cd-discid inattendue : {output.strip()}")
    return build_disc(1, numbers[1:-1], numbers[-1], "cd-discid")


def run_tool(command):
    try:
        completed = subprocess.run(
            command, check=True, capture_output=True, text=True, timeout=TOC_READ_TIMEOUT,
        )
    except FileNotFoundError:
        raise RuntimeError(f"La commande {command[0]} n'est pas installée.")
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        raise RuntimeError(f"Impossible de lire la TOC du CD : {detail}")
    except subprocess.TimeoutExpired:
        raise RuntimeError("Délai dépassé pendant la lecture du CD.")
    return completed.stdout


def read_disc_toc():
    """Calculate the MusicBrainz disc ID and table of contents.

    cd-info (libcdio) is preferred because it reports track types, which is
    needed for Enhanced CDs. `cd-discid --musicbrainz` is the fallback.
    """
    try:
        return parse_cd_info_output(run_tool([
            "cd-info", "--no-header", "--no-device-info", "--no-disc-mode",
            "--no-cddb", "--no-analyze", "--no-vcd", "--no-ioctl",
            f"--cdrom-device={DEVICE}",
        ]))
    except RuntimeError as exc:
        first_error = exc
    try:
        return parse_discid_musicbrainz_output(
            run_tool(["cd-discid", "--musicbrainz", DEVICE])
        )
    except RuntimeError:
        raise first_error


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
    disc = get_disc()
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
    with _identify_lock:
        cached = _identify_cache.get(disc["disc_id"])
        if cached is not None:
            print("[CD Player] MusicBrainz: résultat en cache.", flush=True)
            return cached
        print(f"[CD Player] MusicBrainz URL: {url}", flush=True)
        data = musicbrainz_get(url)
        if data is None:
            result = {
                "identified": False,
                "message": "Aucune correspondance MusicBrainz pour ce CD.",
                "disc": disc,
                "releases": [],
            }
        else:
            result = build_identify_result(disc, data)
        if result["identified"]:
            _identify_cache[disc["disc_id"]] = result
        return result


def musicbrainz_get(url):
    """GET a MusicBrainz WS/2 URL, respecting the 1 request/second rule.

    MusicBrainz answers 503 when a client is rate limited or the service is
    busy; retry a few times with backoff, honouring Retry-After.
    Returns the decoded JSON, or None on 404.
    """
    global _last_musicbrainz_request
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    for attempt in range(1, MUSICBRAINZ_ATTEMPTS + 1):
        wait = _last_musicbrainz_request + MUSICBRAINZ_MIN_INTERVAL - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_musicbrainz_request = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                print(f"[CD Player] MusicBrainz HTTP: {response.status}", flush=True)
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                print("[CD Player] MusicBrainz HTTP: 404", flush=True)
                return None
            body = ""
            try:
                body = exc.read(300).decode("utf-8", "replace").strip()
            except Exception:  # noqa: BLE001 - diagnostics only
                pass
            print(
                f"[CD Player] MusicBrainz HTTP {exc.code} "
                f"(tentative {attempt}/{MUSICBRAINZ_ATTEMPTS}) : {body}",
                flush=True,
            )
            if exc.code not in (429, 502, 503, 504) or attempt == MUSICBRAINZ_ATTEMPTS:
                if exc.code in (429, 503):
                    raise RuntimeError(
                        "MusicBrainz est surchargé ou limite les requêtes "
                        f"(HTTP {exc.code}). Réessayez dans quelques instants."
                    )
                raise RuntimeError(f"MusicBrainz a répondu HTTP {exc.code}.")
            delay = 2 ** attempt
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            if retry_after and retry_after.strip().isdigit():
                delay = int(retry_after.strip())
            time.sleep(min(delay, MUSICBRAINZ_MAX_RETRY_DELAY))
        except (urllib.error.URLError, TimeoutError) as exc:
            raise RuntimeError(f"Service MusicBrainz inaccessible : {exc}")
    raise RuntimeError("MusicBrainz n'a pas répondu.")


def build_identify_result(disc, data):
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
