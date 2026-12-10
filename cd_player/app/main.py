#!/usr/bin/env python3
"""CD Player: disc identification, CD streaming and Music Assistant playback."""

import base64
import fcntl
import hashlib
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
import discstore
import musicassistant
import readahead
import ripper
import subsonic

DEVICE = os.environ.get("CD_DEVICE", "/dev/sr0")
PORT = int(os.environ.get("PORT", "8099"))
SUBSONIC_PORT = int(os.environ.get("SUBSONIC_PORT", "4040"))
INGRESS_PROXY_IP = "172.30.32.2"
VERSION = "0.6.0"
USER_AGENT = f"HA-CD-Player/{VERSION} (https://github.com/5645646will/ha-cd-player)"

OPTIONS_FILE = os.environ.get("OPTIONS_FILE", "/data/options.json")


def load_options():
    options = {
        "subsonic_username": "",
        "subsonic_password": "",
        "paranoia": False,
        "music_assistant_url": "",
        "music_assistant_token": "",
        "read_ahead": True,
        "rip_format": "flac",
        "rip_mode": "secure",
        "rip_folder": "/media/music",
        "rip_flac_level": 5,
        "rip_mp3_quality": "V0",
        "rip_opus_bitrate": 160,
    }
    try:
        with open(OPTIONS_FILE, encoding="utf-8") as handle:
            options.update(json.load(handle))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        print(f"[CD Player] Cannot read {OPTIONS_FILE}: {exc}", flush=True)
    return options


OPTIONS = load_options()
READER = cdaudio.DriveReader(DEVICE, paranoia=bool(OPTIONS.get("paranoia")))
RIPPER = ripper.Ripper(DEVICE)
CACHE = readahead.DiscCache(
    DEVICE,
    root=os.environ.get("READ_AHEAD_DIR", "/tmp/cd-cache"),
    paranoia=bool(OPTIONS.get("paranoia")),
)

# Playback state for the inserted disc (track list, MusicBrainz result,
# cover), so the drive is not queried again while it streams audio.
_state_lock = threading.Lock()
_state = {"disc_id": None, "toc": None, "tracks": None, "identity": None,
               "identity_at": 0.0, "cover": None}
IDENTIFY_RETRY_SECONDS = 600

MUSICBRAINZ_MIN_INTERVAL = 1.1  # seconds; MusicBrainz allows 1 request/second
MUSICBRAINZ_ATTEMPTS = 4
MUSICBRAINZ_MAX_RETRY_DELAY = 10
_identify_lock = threading.Lock()
_identify_cache = {}
_last_musicbrainz_request = 0.0
TOC_READ_TIMEOUT = 30  # seconds; a USB drive can take a while to spin up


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
                forget_disc()
            except RuntimeError as exc:
                # A disc is in the drive but its TOC could not be read right
                # now (spin-up, busy drive). Do not report it as removed.
                result["disc_present"] = True
                result["disc_error"] = str(exc)
            result["drive_status"] = DRIVE_STATUS_NAMES.get(_last_drive_status)
    result["streaming"] = READER.busy or CACHE.busy
    result["read_ahead"] = CACHE.status() if OPTIONS.get("read_ahead") else None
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


def forget_disc():
    if CACHE.disc_id:
        CACHE.clear()
    with _state_lock:
        _state.update(disc_id=None, toc=None, tracks=None, identity=None,
                           identity_at=0.0, cover=None)


def tracks_from_toc(toc):
    """Sector-exact track list from the TOC already read by get_disc().

    Offsets and lead-out are MusicBrainz frames (LBA + 150 lead-in), so a
    track's length is the next offset (or the lead-out) minus its own.
    """
    offsets = toc["offsets"]
    ends = offsets[1:] + [toc["leadout"]]
    return [
        {
            "number": toc["first_track"] + i,
            "sectors": end - start,
            "begin": start - LEAD_IN_FRAMES,
            "duration_s": round((end - start) / cdaudio.SECTORS_PER_SECOND, 2),
        }
        for i, (start, end) in enumerate(zip(offsets, ends))
    ]


def current_disc():
    """TOC, track list and cached metadata of the inserted disc."""
    toc = get_disc()
    with _state_lock:
        if _state["disc_id"] != toc["disc_id"]:
            _state.update(disc_id=toc["disc_id"], toc=toc, tracks=tracks_from_toc(toc),
                          identity=None, identity_at=0.0, cover=None)
        disc = dict(_state)
    if (OPTIONS.get("read_ahead") and CACHE.disc_id != disc["disc_id"]
            and not RIPPER.uses_drive):
        start_read_ahead(disc)
    return disc


def start_read_ahead(disc):
    try:
        if not CACHE.has_room(disc["tracks"]):
            print("[CD Player] Not enough space for read-ahead: direct reading.", flush=True)
            return
        CACHE.start(disc["disc_id"], disc["tracks"])
        print(f"[CD Player] Read-ahead started for {disc['disc_id']}", flush=True)
    except OSError as exc:
        print(f"[CD Player] Read-ahead unavailable: {exc}", flush=True)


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
        if cached is None:
            cached = discstore.load_identity(disc["disc_id"])
            if cached is not None:
                _identify_cache[disc["disc_id"]] = cached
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
            try:
                discstore.save_identity(disc["disc_id"], result)
            except (OSError, ValueError) as exc:
                print(f"[CD Player] Cannot save disc info: {exc}", flush=True)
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




def identify_cached():
    """MusicBrainz identification, looked up once per disc.

    An unknown disc is looked up again after IDENTIFY_RETRY_SECONDS, so that
    Music Assistant's many API calls don't each wait on MusicBrainz.
    """
    disc = current_disc()
    identity = disc["identity"]
    if identity is not None and (
        identity.get("identified")
        or time.time() - disc["identity_at"] < IDENTIFY_RETRY_SECONDS
    ):
        return identity
    identity = identify_with_musicbrainz()
    with _state_lock:
        if _state["disc_id"] == disc["disc_id"]:
            _state.update(identity=identity, identity_at=time.time())
    return identity


def release_of(disc):
    return ((disc.get("identity") or {}).get("releases") or [None])[0]


def album_metadata(disc):
    release = release_of(disc) or {}
    return {
        "album": release.get("title"),
        "artist": release.get("artist"),
        "date": release.get("date"),
        "release_id": release.get("id"),
        "cover_art_url": release.get("cover_art_url"),
    }


def track_metadata(disc, number):
    """Title/artist/album for a track from the cached MusicBrainz result."""
    release = release_of(disc)
    meta = {"title": f"Piste {number}", "artist": None, "album": "CD audio"}
    if not release:
        return meta
    meta["album"] = release.get("title") or meta["album"]
    meta["artist"] = release.get("artist")
    for track in release.get("tracks", []):
        if str(track.get("position")) == str(number):
            meta["title"] = track.get("title") or meta["title"]
            meta["artist"] = track.get("artist") or meta["artist"]
    return meta


def disc_with_identity():
    """Current disc with MusicBrainz metadata when it can be had."""
    try:
        identify_cached()
    except RuntimeError as exc:
        print(f"[CD Player] No metadata: {exc}", flush=True)
    return current_disc()


def cover_art(disc):
    """Front cover bytes from the Cover Art Archive, cached per disc."""
    if disc.get("cover"):
        return disc["cover"]
    cover = discstore.load_cover(disc["disc_id"])
    if cover:
        with _state_lock:
            if _state["disc_id"] == disc["disc_id"]:
                _state["cover"] = cover
        return cover
    url = album_metadata(disc).get("cover_art_url")
    if not url:
        return None
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            cover = (response.headers.get("Content-Type", "image/jpeg"), response.read())
    except (urllib.error.URLError, TimeoutError) as exc:
        print(f"[CD Player] Cover art unavailable: {exc}", flush=True)
        return None
    try:
        discstore.save_cover(disc["disc_id"], *cover)
    except (OSError, ValueError) as exc:
        print(f"[CD Player] Cannot save cover: {exc}", flush=True)
    with _state_lock:
        if _state["disc_id"] == disc["disc_id"]:
            _state["cover"] = cover
    return cover


def rip_settings(overrides=None):
    """Rip settings from the add-on options, optionally overridden by the page."""
    settings = {
        "format": OPTIONS.get("rip_format", "flac"),
        "mode": OPTIONS.get("rip_mode", "secure"),
        "folder": OPTIONS.get("rip_folder", "/media/music"),
        "flac_level": OPTIONS.get("rip_flac_level", 5),
        "mp3_quality": OPTIONS.get("rip_mp3_quality", "V0"),
        "opus_bitrate": OPTIONS.get("rip_opus_bitrate", 160),
    }
    for key, value in (overrides or {}).items():
        if key in settings and value not in (None, ""):
            settings[key] = value
    return settings


def start_rip(overrides=None):
    settings = rip_settings(overrides)
    disc = disc_with_identity()
    cover = cover_art(disc)
    use_cache = (settings["mode"] != "secure" and OPTIONS.get("read_ahead")
                 and CACHE.disc_id == disc["disc_id"])
    if settings["mode"] == "secure" and CACHE.disc_id:
        CACHE.clear()  # Secure mode reads the drive itself, slowly and carefully.
    return RIPPER.start(
        disc, album_metadata(disc), lambda n: track_metadata(disc, n), cover, settings,
        cache=CACHE if use_cache else None,
    )


def purge_disc_store():
    """Forget every saved disc (titles, covers), on disk and in memory."""
    discstore.purge()
    with _identify_lock:
        _identify_cache.clear()
    with _state_lock:
        _state.update(identity=None, identity_at=0.0, cover=None)
    print("[CD Player] Saved disc information purged.", flush=True)


_sync_status = {"at": None, "ok": None, "message": "Pas encore de synchronisation."}


def sync_music_assistant(reason):
    """Ask Music Assistant to resync the Open Subsonic source."""
    token = (OPTIONS.get("music_assistant_token") or "").strip()
    if not token:
        _sync_status.update(
            at=time.time(), ok=False,
            message="Jeton Music Assistant non configuré : synchronisation manuelle.",
        )
        return _sync_status
    client = musicassistant.MusicAssistant(OPTIONS.get("music_assistant_url"), token)
    try:
        instances = client.sync_subsonic()
        _sync_status.update(at=time.time(), ok=True,
                            message=f"Synchronisation demandée ({reason}).")
        print(f"[CD Player] Music Assistant sync started ({reason}): {instances}", flush=True)
    except RuntimeError as exc:
        _sync_status.update(at=time.time(), ok=False, message=str(exc))
        print(f"[CD Player] Music Assistant sync failed: {exc}", flush=True)
    return _sync_status


def library_watcher():
    """Resync Music Assistant when a disc is inserted or removed."""
    def current_id():
        try:
            return get_disc()["disc_id"]
        except NoDiscError:
            forget_disc()
            return None

    try:
        last = current_id()
    except RuntimeError:
        last = None
    while True:
        time.sleep(5)
        try:
            disc_id = current_id()
        except RuntimeError:
            continue  # Drive busy or spinning up: try again later.
        if disc_id == last:
            continue
        last = disc_id
        if disc_id:
            try:
                current_disc()  # Starts the read-ahead right away.
                identify_cached()  # So the sync picks up the real titles.
                cover_art(current_disc())
            except RuntimeError as exc:
                print(f"[CD Player] No metadata before sync: {exc}", flush=True)
        sync_music_assistant("CD inséré" if disc_id else "CD retiré")


def send_json(handler, payload, status=200):
    body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def is_local_client(address):
    """Subsonic port: only loopback, the Docker networks and the private LAN."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_private or ip.is_loopback or ip.is_link_local


class SubsonicHandler(BaseHTTPRequestHandler):
    """OpenSubsonic API for Music Assistant, on SUBSONIC_PORT."""

    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.handle_api(head=False)

    def do_HEAD(self):
        self.handle_api(head=True)

    def do_POST(self):
        self.handle_api(head=False)

    def read_params(self):
        path, _, query = self.path.partition("?")
        pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
        if self.command == "POST":
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(min(length, 1 << 20)).decode("utf-8", "replace")
            pairs += urllib.parse.parse_qsl(body, keep_blank_values=True)
        return path, dict(pairs)

    def reply(self, payload, status=200):
        self.close_connection = False
        send_json(self, payload, status)

    def handle_api(self, head):
        if not is_local_client(self.client_address[0]):
            self.send_error(403, "Local network only")
            return
        path, params = self.read_params()
        match = re.fullmatch(r"(?:/.*)?/rest/([A-Za-z0-9]+)(?:\.view)?/?", path)
        if not match:
            self.send_error(404)
            return
        method = match.group(1)
        if not subsonic.check_auth(
            params, OPTIONS.get("subsonic_username"), OPTIONS.get("subsonic_password")
        ):
            self.reply(subsonic.error(40, "Wrong username or password", VERSION))
            return

        if method in ("stream", "download"):
            self.send_stream(params.get("id"), head)
            return
        if method == "getCoverArt":
            self.send_cover(params.get("id"), head)
            return

        library = None
        try:
            disc = disc_with_identity()
            library = subsonic.Library(
                disc, album_metadata(disc), lambda n: track_metadata(disc, n)
            )
        except RuntimeError:
            pass  # No disc: empty library.
        payload, failure = subsonic.answer(method, params, library)
        if failure:
            if failure[0] == 70 and "not supported" in failure[1]:
                print(f"[CD Player] Subsonic call not supported: {method}", flush=True)
            self.reply(subsonic.error(failure[0], failure[1], VERSION))
            return
        self.reply(subsonic.envelope(payload, VERSION))

    def send_cover(self, item_id, head):
        try:
            disc = current_disc()
        except RuntimeError:
            disc = None
        cover = None
        if disc and item_id in (f"al-{disc['disc_id']}", f"ar-{disc['disc_id']}"):
            cover = cover_art(disc)
        if not cover:
            self.send_error(404, "No cover art")
            return
        content_type, data = cover
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if not head:
            self.wfile.write(data)

    def send_stream(self, song_id, head):
        if RIPPER.uses_drive:
            self.send_error(503, "Extraction en cours : lecture indisponible")
            return
        parsed = subsonic.parse_track_id(song_id)
        try:
            disc = disc_with_identity()  # Tags in the WAV header.
        except RuntimeError as exc:
            self.send_error(404, str(exc))
            return
        if not parsed or parsed[0] != disc["disc_id"]:
            self.send_error(404, "Ce CD n'est plus dans le lecteur")
            return
        number = parsed[1]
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

            if OPTIONS.get("read_ahead") and CACHE.disc_id == disc["disc_id"]:
                CACHE.read(number, offset, remaining, self.wfile.write)
            else:
                READER.stream(number, sector, remaining + skip, write)
        except RuntimeError as exc:
            print(f"[CD Player] Stream stopped: {exc}", flush=True)
        except (BrokenPipeError, ConnectionResetError):
            pass  # The player closed the connection (seek, stop, next track).
        self.close_connection = True

    def log_message(self, fmt, *args):
        print("[SUBSONIC] " + fmt % args, flush=True)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.client_address[0] != INGRESS_PROXY_IP:
            self.send_error(403, "Ingress access only")
            return
        if self.path.rstrip("/") == "/api/sync":
            send_json(self, sync_music_assistant("demande manuelle"))
            return
        if self.path.rstrip("/") == "/api/rip":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                overrides = json.loads(self.rfile.read(length) or b"{}") if length else {}
                send_json(self, start_rip(overrides if isinstance(overrides, dict) else {}))
            except (RuntimeError, ValueError) as exc:
                send_json(self, {"state": "error", "message": str(exc)}, 409)
            return
        if self.path.rstrip("/") == "/api/rip/cancel":
            RIPPER.cancel()
            send_json(self, RIPPER.status)
            return
        if self.path.rstrip("/") == "/api/store/purge":
            purge_disc_store()
            send_json(self, discstore.usage())
            return
        self.send_error(404)

    def do_GET(self):
        # Keep the add-on UI accessible only through Home Assistant Ingress.
        if self.client_address[0] != INGRESS_PROXY_IP:
            self.send_error(403, "Ingress access only")
            return

        if self.path in ("/api/status", "/api/status/"):
            status = device_status()
            status["subsonic_port"] = SUBSONIC_PORT
            status["subsonic_password_set"] = bool(OPTIONS.get("subsonic_password"))
            status["disc_store"] = discstore.usage()
            status["rip"] = dict(RIPPER.status, settings=rip_settings())
            status["music_assistant_sync"] = dict(
                _sync_status, token_set=bool(OPTIONS.get("music_assistant_token"))
            )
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
button{background:#374151;color:white;border:0;border-radius:8px;padding:.8rem 1rem;font-size:1rem;cursor:pointer}
button:disabled{opacity:.6;cursor:wait}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#111827;padding:1rem;border-radius:8px}
table{width:100%;border-collapse:collapse;margin:1rem 0}
td{padding:.4rem;border-bottom:1px solid #374151}
td.num,td.dur{color:#9ca3af;width:3.5rem}
code{background:#111827;padding:.1rem .3rem;border-radius:4px}
details{margin-top:1.5rem}
</style>
</head>
<body><main>
<h1>CD Audio Player</h1>
<div id="album" style="display:none;align-items:flex-start;gap:1rem;margin:1rem 0">
<img id="cover" alt="Pochette de l'album" style="width:180px;max-width:40%;border-radius:8px">
<div id="album-info"></div>
</div>
<p id="hint">En attente d'un CD audio.</p>
<table id="tracks"></table>
<details id="setup"><summary>Ajouter le CD comme source dans Music Assistant</summary>
<ol>
<li>Dans Music Assistant : <b>Paramètres → Providers → Ajouter → Open Subsonic</b>.</li>
<li>URL de base : <code>http://127.0.0.1</code> (Music Assistant sur le même Home Assistant), port : <code id="port">4040</code>, chemin : vide.</li>
<li>Utilisateur et mot de passe : <span id="auth"></span></li>
<li>Le CD apparaît comme un album : choisissez-le et vos enceintes dans Music Assistant.</li>
<li>Pour que Music Assistant se mette à jour tout seul quand vous changez de CD :
créez un jeton dans Music Assistant (<b>Paramètres → Profil → Jetons d'accès longue durée</b>)
et collez-le dans l'option <code>music_assistant_token</code> de l'add-on.</li>
</ol>
</details>
<p id="sync"></p>
<button id="resync">Mettre à jour Music Assistant</button>
<p id="cache"></p>
<h2>Extraction</h2>
<div class="row" style="display:flex;gap:.5rem;flex-wrap:wrap;align-items:center">
<select id="rip-format"><option value="flac">FLAC</option><option value="mp3">MP3</option><option value="opus">Opus</option><option value="wav">WAV</option></select>
<select id="rip-mode"><option value="secure">Sécurisée (vérifiée, plus lente)</option><option value="fast">Rapide</option></select>
<button id="rip">Extraire le CD</button>
<button id="rip-cancel">Annuler</button>
</div>
<p id="rip-status"></p>
<h2>Disques enregistrés</h2>
<p id="store">…</p>
<button id="purge">Purger les disques enregistrés</button>
<button id="identify">Identifier le CD</button>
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
let lastDiscId=null,identifying=false,ripInit=false;

function mb(b){return (b/1048576).toFixed(b<10485760?1:0)+' Mo';}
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
  }
 }catch(e){table.innerHTML='';}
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
  $('port').textContent=data.subsonic_port;
  $('auth').textContent=data.subsonic_password_set
   ?'ceux des options de l’add-on.'
   :'n’importe lesquels, mais les deux champs doivent être remplis (par exemple ma / ma).';
  const store=data.disc_store||{discs:0,bytes:0};
  $('store').textContent=store.discs+' disque(s), '+mb(store.bytes)+' (titres et pochettes).';
  const ra=data.read_ahead;
  $('cache').textContent=ra&&ra.total_bytes
   ?'Lecture anticipée : '+Math.floor(100*ra.cached_bytes/ra.total_bytes)+' % du disque en mémoire tampon'
    +(ra.complete?' (terminé).':(ra.reading_track?' (piste '+ra.reading_track+' en cours).':'.'))
    +(ra.error?' Erreur : '+ra.error:'')
   :'';
  const rip=data.rip||{};
  if(!ripInit&&rip.settings){$('rip-format').value=rip.settings.format;$('rip-mode').value=rip.settings.mode;ripInit=true;}
  $('rip-status').textContent=rip.state==='running'
   ?rip.message+' — '+rip.percent+' % ('+rip.format.toUpperCase()+', '+(rip.mode==='secure'?'sécurisée':'rapide')+')'
   :(rip.message||'')+(rip.settings&&rip.state!=='running'?' Destination : '+rip.settings.folder:'');
  $('rip').disabled=!data.disc_present||rip.state==='running';
  $('rip-cancel').disabled=rip.state!=='running';
  const sync=data.music_assistant_sync||{};
  $('sync').textContent='Music Assistant : '+(sync.message||'');
  $('hint').textContent=data.disc_present
   ?(data.streaming?'Lecture en cours depuis Music Assistant.':'CD prêt : lancez la lecture depuis Music Assistant.')
   :'En attente d’un CD audio.';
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
$('rip').addEventListener('click',async()=>{
 $('rip-status').textContent='Démarrage de l’extraction…';
 const r=await fetch('./api/rip',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({format:$('rip-format').value,mode:$('rip-mode').value})});
 const d=await r.json();$('rip-status').textContent=d.message;
});
$('rip-cancel').addEventListener('click',()=>fetch('./api/rip/cancel',{method:'POST'}));
$('purge').addEventListener('click',async()=>{
 const r=await fetch('./api/store/purge',{method:'POST'});const d=await r.json();
 $('store').textContent=d.discs+' disque(s), '+mb(d.bytes)+' (titres et pochettes).';
});
$('resync').addEventListener('click',async()=>{
 $('sync').textContent='Music Assistant : demande en cours…';
 try{const r=await fetch('./api/sync',{method:'POST'});const d=await r.json();
  $('sync').textContent='Music Assistant : '+d.message;}
 catch(e){$('sync').textContent='Music Assistant : '+e.message;}
});
pollStatus();
setInterval(pollStatus,4000);
</script></body></html>"""


def serve(port, handler):
    server = ThreadingHTTPServer(("0.0.0.0", port), handler)
    server.daemon_threads = True
    print(f"[CD Player] {handler.__name__} listening on 0.0.0.0:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    threading.Thread(
        target=serve, args=(SUBSONIC_PORT, SubsonicHandler), daemon=True
    ).start()
    threading.Thread(target=library_watcher, daemon=True).start()
    serve(PORT, Handler)
