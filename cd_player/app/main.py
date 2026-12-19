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
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cdaudio
import datadisc
import discstore
import ha_entities
import musicassistant
import readahead
import ripper
import subsonic

DEVICE = os.environ.get("CD_DEVICE", "/dev/sr0")
PORT = int(os.environ.get("PORT", "8099"))
SUBSONIC_PORT = int(os.environ.get("SUBSONIC_PORT", "4040"))
INGRESS_PROXY_IP = "172.30.32.2"
VERSION = "0.12.2"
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
        "ha_entities": True,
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
        "reading": False,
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
                if disc.get("analysis"):
                    result["analysis"] = dict(disc["analysis"])
            except NoDiscError:
                # An empty drive is a normal state; the UI polls for insertion.
                forget_disc()
            except DiscReading as exc:
                result["disc_present"] = True
                result["reading"] = True
                result["disc_error"] = str(exc)
            except RuntimeError as exc:
                # A disc is in the drive but its TOC could not be read right
                # now (spin-up, busy drive). Do not report it as removed.
                result["disc_present"] = True
                result["disc_error"] = str(exc)
            result["drive_status"] = DRIVE_STATUS_NAMES.get(_last_drive_status)
    result["streaming"] = READER.busy or _active_streams[0] > 0
    result["read_ahead_mode"] = SETTINGS.get("read_ahead_mode")
    result["read_ahead"] = CACHE.status() if read_ahead_on() else None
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


class DiscReading(RuntimeError):
    """A new disc is in the drive and is being read in the background."""


TOC_WAIT_SECONDS = 3  # an audio TOC usually comes back within this
_toc_job = {"thread": None, "result": None, "generation": 0, "for": None}


def _drop_disc():
    """The disc in the drive changed: forget the old one at once (page, HA)."""
    global _disc_cache
    if _disc_cache is not None or _state["disc_id"] is not None:
        _disc_cache = None
        forget_disc()


def _read_toc_job(generation):
    started = time.monotonic()
    try:
        result = read_disc_toc()
    except Exception as exc:  # noqa: BLE001 - handed to get_disc()
        result = exc
    print(f"[CD Player] Disc read in {time.monotonic() - started:.1f} s"
          f"{' (failed)' if isinstance(result, Exception) else ''}.", flush=True)
    _toc_job["result"] = (generation, result)


def get_disc():
    """Return the current disc's TOC, reading the drive only when needed.

    The UI polls every few seconds; reading the TOC each time keeps the drive
    busy and makes concurrent reads time out. The TOC is cached while the
    drive reports the same disc, and drive access is serialized.

    A new disc is read in a background thread (a data disc can take a minute):
    meanwhile DiscReading is raised, so callers show "reading" right away.
    """
    global _disc_cache, _last_drive_status
    with _disc_lock:
        status, changed = read_drive_status()
        _last_drive_status = status
        if status in (CDS_NO_DISC, CDS_TRAY_OPEN):
            _toc_job["generation"] += 1  # A read in progress is for a gone disc.
            _drop_disc()
            raise NoDiscError("Aucun disque dans le lecteur.")
        if changed and status is not None:
            # (Without ioctl support every call says "changed": the TOC is
            # read again and current_disc() compares disc IDs instead.)
            _toc_job["generation"] += 1
            _drop_disc()
        if status == CDS_DRIVE_NOT_READY:
            if _disc_cache is not None:
                return _disc_cache
            raise DiscReading("Le lecteur n'est pas encore prêt.")
        if _disc_cache is not None and status == CDS_DISC_OK:
            return _disc_cache

        job = _toc_job
        thread = job["thread"]
        if thread is None or (not thread.is_alive() and job["result"] is None):
            job["result"] = None
            job["for"] = job["generation"]
            thread = threading.Thread(target=_read_toc_job, args=(job["generation"],),
                                      daemon=True)
            job["thread"] = thread
            thread.start()
        thread.join(TOC_WAIT_SECONDS)
        if thread.is_alive():
            raise DiscReading("Lecture du disque en cours…")
        generation, result = job["result"]
        job["thread"] = None
        job["result"] = None
        if generation != job["generation"]:
            raise DiscReading("Lecture du disque en cours…")  # Read again next time.
        if isinstance(result, Exception):
            _disc_cache = None
            if status is None:
                # No ioctl support: cannot tell an empty drive from an error.
                raise NoDiscError("Aucun disque lisible.")
            if isinstance(result, RuntimeError):
                raise result
            raise RuntimeError(f"Lecture du disque impossible : {result}")
        _disc_cache = result
        return _disc_cache


# MusicBrainz disc IDs use offsets that include the 2-second (150-frame)
# lead-in. On Enhanced CDs the trailing data session starts 11400 frames
# after the audio session lead-out, which MusicBrainz uses as the lead-out.
LEAD_IN_FRAMES = 150
DATA_SESSION_GAP_FRAMES = 11400
CD_INFO_TRACK_RE = re.compile(
    r"^\s*(\d+):\s+\d+:\d+:\d+\s+(\d+)\s+(\S+)", re.MULTILINE
)
CD_INFO_FLAGS_RE = re.compile(
    r"^\s*(\d+):\s+\d+:\d+:\d+\s+\d+\s+audio\s+(\S+)\s+(\S+)\s+(\d+)\s+(\S+)",
    re.MULTILINE,
)


class NotAudioDisc(RuntimeError):
    """The disc has no audio track: a data CD or DVD."""


def parse_track_flags(output):
    """Per audio track: copy permitted, channel count, pre-emphasis."""
    flags = {}
    for number, _green, copy, channels, preemphasis in CD_INFO_FLAGS_RE.findall(output):
        flags[int(number)] = {
            "copy_permitted": copy.lower() in ("yes", "true"),
            "channels": int(channels),
            "preemphasis": preemphasis.lower() in ("yes", "true"),
        }
    return flags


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


CD_TEXT_HEADER_RE = re.compile(r"CD-TEXT for (?:Disc|Track\s+(\d+))\s*:")
CD_TEXT_FIELD_RE = re.compile(r"^\s+(TITLE|PERFORMER)\s*:\s*(.*?)\s*$")


def parse_cd_text(output):
    """CD-Text from cd-info output: {'album','artist','tracks': {n: {...}}}.

    Only the first language block is used. Returns None without CD-Text.
    """
    album = {}
    tracks = {}
    current = None
    seen_disc = False
    for line in output.splitlines():
        header = CD_TEXT_HEADER_RE.search(line)
        if header:
            if header.group(1) is None:
                if seen_disc:
                    break  # Second language: keep the first one.
                seen_disc = True
                current = album
            else:
                current = tracks.setdefault(int(header.group(1)), {})
            continue
        field = CD_TEXT_FIELD_RE.match(line)
        if field and current is not None and field.group(2):
            key = "title" if field.group(1) == "TITLE" else "artist"
            current.setdefault(key, field.group(2))
        elif line.strip() and not line.startswith((" ", "\t")):
            current = None  # Any other section ends the CD-Text block.
    tracks = {n: t for n, t in tracks.items() if t}
    if not album and not tracks:
        return None
    return {"album": album.get("title"), "artist": album.get("artist"), "tracks": tracks}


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

    disc = toc_from_tracks(tracks, leadout_lsn, "cd-info")
    disc["cd_text"] = parse_cd_text(output)
    disc["track_flags"] = parse_track_flags(output)
    return disc


def toc_from_tracks(tracks, leadout_lsn, source):
    """[(number, lsn, is_audio)] and the lead-out LSN -> TOC with disc ID."""
    data_tracks_skipped = 0
    tracks = list(tracks)
    # Enhanced CD: drop trailing data track(s), the audio session ends earlier.
    while len(tracks) > 1 and not tracks[-1][2]:
        leadout_lsn = tracks[-1][1] - DATA_SESSION_GAP_FRAMES
        tracks.pop()
        data_tracks_skipped += 1
    if not any(is_audio for _, _, is_audio in tracks):
        raise NotAudioDisc("Ce disque ne contient aucune piste audio.")

    disc = build_disc(
        tracks[0][0],
        [lsn + LEAD_IN_FRAMES for _, lsn, _ in tracks],
        leadout_lsn + LEAD_IN_FRAMES,
        source,
    )
    disc["data_tracks_skipped"] = data_tracks_skipped
    disc["kind"] = "audio"
    return disc


CDROMREADTOCHDR = 0x5305
CDROMREADTOCENTRY = 0x5306
CDROM_LEADOUT = 0xAA
CDROM_LBA = 0x01


def read_toc_ioctl(device=None):
    """TOC straight from the drive's table (milliseconds, unlike cd-info).

    cd-info also reads CD-Text and each track's ISRC, which takes 30 s on
    some drives; the TOC alone is all the disc ID needs. CD-Text is read
    later, only for discs MusicBrainz doesn't know.
    """
    import struct
    try:
        fd = os.open(device or DEVICE, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as exc:
        raise RuntimeError(f"Lecteur inaccessible : {exc}") from exc
    try:
        header = bytearray(2)
        fcntl.ioctl(fd, CDROMREADTOCHDR, header, True)
        first, last = header[0], header[1]
        if not 1 <= first <= last <= 99:
            raise RuntimeError("Table des matières du CD illisible.")
        entries = []
        for number in list(range(first, last + 1)) + [CDROM_LEADOUT]:
            buf = bytearray(struct.pack("BBBxiB3x", number, 0, CDROM_LBA, 0, 0))
            fcntl.ioctl(fd, CDROMREADTOCENTRY, buf, True)
            _track, adr_ctrl, _fmt, lba, _mode = struct.unpack("BBBxiB3x", bytes(buf))
            entries.append((number, lba, adr_ctrl >> 4))
    except OSError as exc:
        raise RuntimeError(f"Lecture de la TOC impossible : {exc}") from exc
    finally:
        os.close(fd)
    leadout = entries.pop()[1]
    tracks = [(number, lba, not ctrl & 0x04) for number, lba, ctrl in entries]
    disc = toc_from_tracks(tracks, leadout, "ioctl")
    disc["track_flags"] = {
        number: {"copy_permitted": bool(ctrl & 0x02), "channels": 4 if ctrl & 0x08 else 2,
                 "preemphasis": bool(ctrl & 0x01)}
        for number, _lba, ctrl in entries if not ctrl & 0x04}
    return disc


def read_cd_text(toc):
    """CD-Text for a TOC read without it (cd-info is slow: only when needed)."""
    if "cd_text" in toc:
        return toc["cd_text"]
    try:
        output = run_tool(["cd-info", "--no-header", "--no-device-info", "--no-disc-mode",
                           "--no-cddb", "--no-analyze", "--no-vcd", "--no-ioctl",
                           f"--cdrom-device={DEVICE}"])
        toc["cd_text"] = parse_cd_text(output)
    except RuntimeError as exc:
        print(f"[CD Player] CD-Text not read: {exc}", flush=True)
        toc["cd_text"] = None
    return toc["cd_text"]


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

    The drive's TOC is read with ioctls (instant, with track types for
    Enhanced CDs); cd-info (libcdio) and `cd-discid --musicbrainz` are the
    fallbacks.
    """
    try:
        return read_toc_ioctl()
    except NotAudioDisc:
        return read_data_disc()
    except RuntimeError as exc:
        print(f"[CD Player] TOC ioctl failed, using cd-info: {exc}", flush=True)
    try:
        return parse_cd_info_output(run_tool([
            "cd-info", "--no-header", "--no-device-info", "--no-disc-mode",
            "--no-cddb", "--no-analyze", "--no-vcd", "--no-ioctl",
            f"--cdrom-device={DEVICE}",
        ]))
    except NotAudioDisc:
        return read_data_disc()
    except RuntimeError as exc:
        first_error = exc
    try:
        return parse_discid_musicbrainz_output(
            run_tool(["cd-discid", "--musicbrainz", DEVICE])
        )
    except RuntimeError:
        pass
    try:
        return read_data_disc()  # cd-info may not read some DVDs.
    except RuntimeError:
        raise first_error


def read_data_disc():
    print("[CD Player] Data disc: reading its files.", flush=True)
    started = time.monotonic()
    disc = datadisc.read_data_disc(DEVICE, analyse=False)
    fs = disc.get("filesystem") or {}
    print(f"[CD Player] Data disc: {len(disc['audio_files'])} audio file(s) among "
          f"{disc['file_count']} file(s) in {time.monotonic() - started:.1f} s "
          f"(names: {fs.get('names')}, session start: {fs.get('session_start')}).",
          flush=True)
    if not disc["audio_files"]:
        sample = ", ".join(fs.get("first_files") or []) or "none"
        print(f"[CD Player] Data disc: first files: {sample}", flush=True)
    for problem in fs.get("problems") or []:
        print(f"[CD Player] Data disc: skipped {problem}", flush=True)
    running = _analysis.get("disc")
    if running is not None and running["disc_id"] == disc["disc_id"] \
            and running["analysis"]["running"]:
        return running  # Read again while its files are being analysed.
    if disc["audio_files"] and not datadisc.apply_known(
            disc, discstore.load_files(disc["disc_id"])):
        disc["analysis"].update(running=True, done=0)
        _analysis["disc"] = disc
        threading.Thread(target=_analyse_data_disc, args=(disc,), daemon=True).start()
    return disc


_analysis = {"disc": None}


def _analyse_data_disc(disc):
    """Read the audio files' headers in the background, then tell MA."""
    started = time.monotonic()

    def gone():
        current = _disc_cache
        return (_last_drive_status in (CDS_NO_DISC, CDS_TRAY_OPEN)
                or (current is not None and current.get("disc_id") != disc["disc_id"]))

    try:
        complete = datadisc.analyse(DEVICE, disc, stop=gone)
    except Exception as exc:  # noqa: BLE001 - the files stay listed, without details
        disc["analysis"]["running"] = False
        print(f"[CD Player] Data disc: file analysis failed: {exc}", flush=True)
        return
    print(f"[CD Player] Data disc: {disc['analysis']['total']} file(s) analysed in "
          f"{time.monotonic() - started:.0f} s.", flush=True)
    if not complete:
        return
    try:
        discstore.save_files(disc["disc_id"], datadisc.known_info(disc))
    except (OSError, ValueError) as exc:
        print(f"[CD Player] Data disc: info not saved: {exc}", flush=True)
    if _data_library["disc_id"] == disc["disc_id"]:
        _data_library["disc_id"] = None  # Albums now come from the tags.


def wait_for_analysis(disc_id, timeout=150):
    """Until the data disc's files are analysed, so MA gets albums from tags."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = _disc_cache
        if not current or current.get("disc_id") != disc_id:
            return
        if not (current.get("analysis") or {}).get("running"):
            return
        time.sleep(1)


def is_data(disc):
    """True for a data disc: `disc` is a TOC or the disc state holding one."""
    toc = disc.get("toc")
    return (toc if isinstance(toc, dict) else disc).get("kind") == "data"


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
            _state.update(disc_id=toc["disc_id"], toc=toc,
                          tracks=[] if is_data(toc) else tracks_from_toc(toc),
                          identity=None, identity_at=0.0, cover=None)
        disc = dict(_state)
    if (read_ahead_on() and not is_data(disc) and CACHE.disc_id != disc["disc_id"]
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
        "inc": "artists+recordings+labels",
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
        if cached is not None and "selected" in cached:
            print("[CD Player] MusicBrainz: résultat en cache.", flush=True)
            return cached
        # Saved before 0.7.0 (no edition choice, disc of a set picked by track
        # count only): ask again, keeping the old answer if MusicBrainz fails.
        stale = cached
        print(f"[CD Player] MusicBrainz URL: {url}", flush=True)
        try:
            data = musicbrainz_get(url)
        except RuntimeError:
            if stale is not None:
                return stale
            raise
        if data is None:
            result = unidentified_result(disc)
        else:
            result = build_identify_result(disc, data)
        if not result["identified"] and stale is not None:
            return stale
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


def pick_medium(media_list, disc):
    """The medium of a release that is this disc.

    MusicBrainz lists the disc IDs attached to each medium: that is the sure
    match (a double album has two media, often with the same track count).
    Fall back to the track count, then to the first medium.
    """
    for media in media_list:
        if any(d.get("id") == disc["disc_id"] for d in media.get("discs") or []):
            return media, True
    for media in media_list:
        if len(media.get("tracks") or []) == disc["track_count"]:
            return media, False
    return (media_list[0] if media_list else {}), False


def build_identify_result(disc, data):
    releases = []
    for release in data.get("releases", []):
        artist = artist_credit_to_string(release.get("artist-credit"))
        media_list = release.get("media", [])
        matching_media, exact = pick_medium(media_list, disc)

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
                "recording_id": recording.get("id"),
            })

        label_info = next(iter(release.get("label-info") or []), {}) or {}
        releases.append({
            "id": release.get("id"),
            "source": "musicbrainz",
            "title": release.get("title"),
            "artist": artist,
            "date": release.get("date"),
            "country": release.get("country"),
            "barcode": release.get("barcode"),
            "label": (label_info.get("label") or {}).get("name"),
            "catalog_number": label_info.get("catalog-number"),
            "format": matching_media.get("format"),
            "disc_number": matching_media.get("position"),
            "disc_count": len(media_list) or None,
            "disc_title": matching_media.get("title") or None,
            "exact_match": exact,
            "cover_art_url": (
                f"https://coverartarchive.org/release/{release.get('id')}/front-500"
                if release.get("id") else None
            ),
            "track_count": len(tracks),
            "tracks": tracks,
        })
    # Editions that really carry this disc first, keeping MusicBrainz' order.
    releases.sort(key=lambda r: not r["exact_match"])

    if not releases:
        return unidentified_result(disc)
    return {
        "identified": True,
        "message": f"{len(releases)} édition(s) trouvée(s) dans MusicBrainz.",
        "disc": disc,
        "releases": releases,
        "selected": releases[0]["id"],
    }


def cd_text_release(disc):
    """A release built from the disc's CD-Text (`disc` = its TOC), or None."""
    cd_text = disc.get("cd_text")
    if not cd_text:
        return None
    tracks = []
    for number in range(disc["first_track"], disc["last_track"] + 1):
        info = cd_text["tracks"].get(number) or cd_text["tracks"].get(str(number)) or {}
        tracks.append({"position": number, "title": info.get("title"),
                       "artist": info.get("artist") or cd_text.get("artist")})
    return {"id": "cdtext", "source": "cdtext", "title": cd_text.get("album"),
            "artist": cd_text.get("artist"), "date": None, "cover_art_url": None,
            "track_count": len(tracks), "tracks": tracks}


def unidentified_result(disc):
    read_cd_text(disc)
    release = cd_text_release(disc)
    return {
        "identified": False,
        "message": "Aucune correspondance MusicBrainz pour ce CD."
                   + (" Titres lus dans le CD-Text." if release else ""),
        "disc": disc,
        "releases": [release] if release else [],
        "selected": "cdtext" if release else None,
    }


def manual_release(disc, entry):  # `disc` = its TOC
    """A release typed in on the page for a disc MusicBrainz doesn't know."""
    def text(value, limit=200):
        return str(value or "").strip()[:limit] or None

    titles = entry.get("tracks") if isinstance(entry.get("tracks"), list) else []
    year = text(entry.get("year"), 10)
    tracks = []
    for i, number in enumerate(range(disc["first_track"], disc["last_track"] + 1)):
        title = text(titles[i]) if i < len(titles) else None
        tracks.append({"position": number, "title": title, "artist": text(entry.get("artist"))})
    return {"id": "manual", "source": "manual", "title": text(entry.get("album")),
            "artist": text(entry.get("artist")), "date": year, "cover_art_url": None,
            "track_count": len(tracks), "tracks": tracks}


def save_disc_identity(disc_id, identity):
    with _identify_lock:
        _identify_cache[disc_id] = identity
    with _state_lock:
        if _state["disc_id"] == disc_id:
            _state.update(identity=identity, identity_at=time.time(), cover=None)
    try:
        discstore.save_identity(disc_id, identity)
    except (OSError, ValueError) as exc:
        print(f"[CD Player] Cannot save disc info: {exc}", flush=True)


def select_release(release_id):
    """Use another edition (or the typed-in entry) for the inserted disc."""
    identity = dict(identify_cached())
    disc = current_disc()
    if not any(r.get("id") == release_id for r in identity.get("releases") or []):
        raise RuntimeError("Édition inconnue pour ce disque.")
    if identity.get("selected") != release_id:
        identity["selected"] = release_id
        discstore.delete_cover(disc["disc_id"])
        save_disc_identity(disc["disc_id"], identity)
    return identity


def save_manual_entry(entry):
    """Store titles typed in on the page and use them for this disc."""
    disc = current_disc()
    identity = dict(identify_cached())
    release = manual_release(disc["toc"], entry)
    releases = [r for r in identity.get("releases") or [] if r.get("id") != "manual"]
    identity.update(releases=[release] + releases, selected="manual", identified=True,
                    message="Titres saisis à la main.")
    discstore.delete_cover(disc["disc_id"])
    save_disc_identity(disc["disc_id"], identity)
    return identity


def refresh_identity():
    """Ask MusicBrainz again, keeping a typed-in entry and the chosen edition."""
    disc = current_disc()
    previous = disc.get("identity") or discstore.load_identity(disc["disc_id"]) or {}
    with _identify_lock:
        _identify_cache.pop(disc["disc_id"], None)
    discstore.delete_identity(disc["disc_id"])
    with _state_lock:
        if _state["disc_id"] == disc["disc_id"]:
            _state.update(identity=None, identity_at=0.0)
    identity = dict(identify_with_musicbrainz())
    manual = [r for r in previous.get("releases") or [] if r.get("id") == "manual"]
    if manual:
        identity["releases"] = manual + [
            r for r in identity.get("releases") or [] if r.get("id") != "cdtext"]
        identity["identified"] = True
    ids = [r.get("id") for r in identity.get("releases") or []]
    if previous.get("selected") in ids:
        identity["selected"] = previous["selected"]
    if identity.get("identified"):
        save_disc_identity(disc["disc_id"], identity)
    else:
        with _state_lock:
            if _state["disc_id"] == disc["disc_id"]:
                _state.update(identity=identity, identity_at=time.time())
    return identity


def identify_cached():
    """MusicBrainz identification, looked up once per disc.

    An unknown disc is looked up again after IDENTIFY_RETRY_SECONDS, so that
    Music Assistant's many API calls don't each wait on MusicBrainz.
    """
    disc = current_disc()
    if is_data(disc):
        return {"identified": False, "kind": "data", "releases": [], "selected": None,
                "message": "CD de données : pas de recherche MusicBrainz."}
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
    """The edition in use: the one chosen on the page, else the best match."""
    identity = disc.get("identity") or {}
    releases = identity.get("releases") or []
    selected = identity.get("selected")
    for release in releases:
        if release.get("id") == selected:
            return release
    return releases[0] if releases else cd_text_release(disc.get("toc") or disc)


def album_metadata(disc):
    release = release_of(disc) or {}
    musicbrainz = release.get("source", "musicbrainz") == "musicbrainz"
    return {
        "album": release.get("title"),
        "artist": release.get("artist"),
        "date": release.get("date"),
        "release_id": release.get("id") if musicbrainz else None,
        "cover_art_url": release.get("cover_art_url"),
        "disc_number": release.get("disc_number"),
        "disc_count": release.get("disc_count"),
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
    if is_data(disc):  # The picture next to the first album's files.
        albums = data_library(disc).all_albums()
        return data_cover(disc, albums[0]["id"]) if albums else None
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
    # Format and mode chosen from Home Assistant win over the add-on options.
    if SETTINGS.get("rip_format"):
        settings["format"] = SETTINGS["rip_format"]
    if SETTINGS.get("rip_secure") is not None:
        settings["mode"] = "secure" if SETTINGS["rip_secure"] else "fast"
    for key, value in (overrides or {}).items():
        if key in settings and value not in (None, ""):
            settings[key] = value
    return settings


def start_rip(overrides=None):
    settings = rip_settings(overrides)
    disc = disc_with_identity()
    if is_data(disc):
        return RIPPER.start_copy(DEVICE, disc["toc"], settings)
    cover = cover_art(disc)
    use_cache = (settings["mode"] != "secure" and read_ahead_on()
                 and CACHE.disc_id == disc["disc_id"])
    tee = None
    if settings["mode"] == "secure":
        # Secure mode reads the drive itself, slowly and carefully. What it
        # reads goes into the cache too, so playback goes on during the rip.
        try:
            if CACHE.disc_id == disc["disc_id"] or CACHE.has_room(disc["tracks"]):
                CACHE.start_external(disc["disc_id"], disc["tracks"])
                tee = CACHE.put
            elif CACHE.disc_id:
                CACHE.clear()
        except OSError as exc:
            print(f"[CD Player] No playback during the rip: {exc}", flush=True)
            if CACHE.disc_id:
                CACHE.clear()
    status = RIPPER.start(
        disc, album_metadata(disc), lambda n: track_metadata(disc, n), cover, settings,
        cache=CACHE if use_cache else None, tee=tee,
    )
    if tee:
        def after_rip(thread=RIPPER._thread):
            thread.join()
            CACHE.end_external(resume=read_ahead_on())
        threading.Thread(target=after_rip, daemon=True).start()
    return status


def purge_disc_store():
    """Forget every saved disc (titles, covers), on disk and in memory."""
    discstore.purge()
    with _identify_lock:
        _identify_cache.clear()
    with _state_lock:
        _state.update(identity=None, identity_at=0.0, cover=None)
    print("[CD Player] Saved disc information purged.", flush=True)


CDROMEJECT = 0x5309
CDROM_LOCKDOOR = 0x5329


CDROMCLOSETRAY = 0x5319


def insert_disc():
    """Close the tray (drives with a motorised tray only)."""
    with _disc_lock:
        try:
            subprocess.run(["eject", "-t", DEVICE], check=True, capture_output=True,
                           text=True, timeout=20)
        except (FileNotFoundError, subprocess.CalledProcessError,
                subprocess.TimeoutExpired) as exc:
            print(f"[CD Player] eject -t failed ({exc}), trying ioctl.", flush=True)
            try:
                fd = os.open(DEVICE, os.O_RDONLY | os.O_NONBLOCK)
                try:
                    fcntl.ioctl(fd, CDROMCLOSETRAY)
                finally:
                    os.close(fd)
            except OSError as err:
                raise RuntimeError(
                    "Impossible de refermer le tiroir : ce lecteur ne le permet peut-être "
                    f"pas ({err})."
                )
    print("[CD Player] Tray closed.", flush=True)
    return {"ok": True, "message": "Tiroir refermé : lecture du disque…"}


def eject_disc():
    """Stop every read of the drive and open the tray."""
    if RIPPER.running:
        raise RuntimeError("Extraction en cours : annulez-la avant d'éjecter le disque.")
    READER.stop()
    forget_disc()  # Also stops the read-ahead and deletes its cache.
    with _disc_lock:
        try:
            subprocess.run(["eject", DEVICE], check=True, capture_output=True,
                           text=True, timeout=20)
        except (FileNotFoundError, subprocess.CalledProcessError,
                subprocess.TimeoutExpired) as exc:
            print(f"[CD Player] eject command failed ({exc}), trying ioctl.", flush=True)
            try:
                fd = os.open(DEVICE, os.O_RDONLY | os.O_NONBLOCK)
                try:
                    try:
                        fcntl.ioctl(fd, CDROM_LOCKDOOR, 0)
                    except OSError:
                        pass
                    fcntl.ioctl(fd, CDROMEJECT)
                finally:
                    os.close(fd)
            except OSError as err:
                raise RuntimeError(f"Impossible d'éjecter le disque : {err}")
    print("[CD Player] Disc ejected.", flush=True)
    return {"ok": True, "message": "Disque éjecté."}


READ_AHEAD_MODES = ("off", "track", "disc")
SETTINGS = {"autoplay": False, "autoplay_player": "", "autoplay_only_if_on": True,
            "rip_format": None, "rip_secure": None,
            "read_ahead_mode": "track" if OPTIONS.get("read_ahead", True) else "off"}
SETTINGS.update({k: v for k, v in discstore.load_settings().items() if k in SETTINGS})
if SETTINGS["read_ahead_mode"] not in READ_AHEAD_MODES:
    SETTINGS["read_ahead_mode"] = "track"
CACHE.set_scope(SETTINGS["read_ahead_mode"])


def read_ahead_on():
    return SETTINGS.get("read_ahead_mode", "track") != "off"


def set_read_ahead_mode(mode):
    """off, track (played track and the next) or disc (whole disc at insertion)."""
    if mode not in READ_AHEAD_MODES:
        raise ValueError(f"mode de lecture anticipée inconnu : {mode}")
    SETTINGS["read_ahead_mode"] = mode
    if mode == "off":
        if CACHE.disc_id:
            CACHE.clear()
        return
    CACHE.set_scope(mode)
    try:
        current_disc()  # Starts the cache for the disc in the drive.
    except RuntimeError:
        pass


def update_settings(changes):
    if "autoplay" in changes:
        SETTINGS["autoplay"] = bool(changes["autoplay"])
    if "autoplay_only_if_on" in changes:
        SETTINGS["autoplay_only_if_on"] = bool(changes["autoplay_only_if_on"])
    if "autoplay_player" in changes:
        SETTINGS["autoplay_player"] = str(changes["autoplay_player"] or "")[:200]
    if changes.get("rip_format") in ripper.FORMATS:
        SETTINGS["rip_format"] = changes["rip_format"]
    if "rip_secure" in changes:
        SETTINGS["rip_secure"] = bool(changes["rip_secure"])
    if "read_ahead_mode" in changes:
        set_read_ahead_mode(changes["read_ahead_mode"])
    discstore.save_settings(SETTINGS)
    return SETTINGS


def music_assistant_client():
    token = (OPTIONS.get("music_assistant_token") or "").strip()
    if not token:
        raise RuntimeError("Jeton Music Assistant non configuré (option music_assistant_token).")
    return musicassistant.MusicAssistant(OPTIONS.get("music_assistant_url"), token)


def audio_library(disc):
    """Subsonic view of an audio CD with the titles in use."""
    return subsonic.Library(disc, album_metadata(disc), lambda n: track_metadata(disc, n))


def disc_album_ids(disc_id):
    """Subsonic album ids of the disc in the drive."""
    if disc_id.startswith("data-"):
        return [a["id"] for a in data_library(current_disc()).all_albums()]
    return [audio_library(current_disc()).album_id]


def tracks_from(disc, value):
    """Song ids from a track number (audio CD) or file index (data disc) to
    the end of its album."""
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ValueError("piste inconnue")
    disc_id = disc["disc_id"]
    if is_data(disc):
        song = f"df-{disc_id}-{value}"
        songs = data_library(disc).all_songs()
        album = next((s["albumId"] for s in songs if s["id"] == song), None)
        if album is None:
            raise ValueError("fichier inconnu")
        ids = [s["id"] for s in songs if s["albumId"] == album]
        return ids[ids.index(song):]
    numbers = [t["number"] for t in disc["tracks"]]
    if value not in numbers:
        raise ValueError("piste inconnue")
    library = audio_library(disc)
    return [library.track_id(n) for n in numbers[numbers.index(value):]]


def _find_player(client, player_id):
    player = next((p for p in client.players() if p["id"] == player_id), None)
    if player is None:
        raise RuntimeError("Lecteur introuvable dans Music Assistant.")
    return player


def playback(player_id):
    """Now playing on a Music Assistant player, for the page's remote."""
    client = music_assistant_client()
    player = _find_player(client, player_id)
    try:
        queue = client.queue(player_id)
    except RuntimeError:
        queue = None
    return musicassistant.now_playing(player, queue)


def playback_control(body):
    player_id = str(body.get("player") or "")
    action = str(body.get("action") or "")
    if not player_id:
        raise ValueError("Choisissez un lecteur.")
    client = music_assistant_client()
    if action == "play_disc":
        disc = current_disc()
        client.play_album(player_id, disc_album_ids(disc["disc_id"]))
    elif action == "play_track":
        client.play_tracks(player_id, tracks_from(current_disc(), body.get("value")))
    else:
        client.control(player_id, action, body.get("value"))
    time.sleep(0.4)  # let MA apply it before the page reads the new state
    return playback(player_id)


_autoplay_status = {"at": None, "ok": None, "message": ""}


def autoplay(disc_id):
    """Play the new disc on the default player, if the page asks for it."""
    if not SETTINGS.get("autoplay") or not SETTINGS.get("autoplay_player"):
        return
    if RIPPER.uses_drive:
        _autoplay_status.update(at=time.time(), ok=False,
                                message="Lecture auto ignorée : extraction en cours.")
        return
    try:
        client = music_assistant_client()
        player_id = SETTINGS["autoplay_player"]
        player = next((p for p in client.players() if p["id"] == player_id), None)
        if player is None:
            raise RuntimeError("Lecteur par défaut introuvable dans Music Assistant.")
        if SETTINGS.get("autoplay_only_if_on") and not musicassistant.player_is_on(player):
            _autoplay_status.update(
                at=time.time(), ok=None,
                message=f"Lecture auto ignorée : {player['name']} est éteint.")
            print(f"[CD Player] Autoplay skipped: {player['name']} is off "
                  f"(powered={player.get('powered')}, "
                  f"power_control={player.get('power_control')}).", flush=True)
            return
        client.play_album(player_id, disc_album_ids(disc_id))
        _autoplay_status.update(at=time.time(), ok=True,
                                message=f"Lecture lancée sur {player['name']}.")
        print(f"[CD Player] Autoplay on {player['name']} "
              f"(only if on: {bool(SETTINGS.get('autoplay_only_if_on'))}, "
              f"powered={player.get('powered')}, "
              f"power_control={player.get('power_control')}).", flush=True)
    except RuntimeError as exc:
        _autoplay_status.update(at=time.time(), ok=False, message=f"Lecture auto : {exc}")
        print(f"[CD Player] Autoplay failed: {exc}", flush=True)


MA_ADDON_SLUGS = ("d5369777_music_assistant", "d5369777_music_assistant_beta",
                  "d5369777_music_assistant_dev")
_ma_link = {}


def supervisor_get(path):
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return None
    request = urllib.request.Request(f"http://supervisor{path}",
                                     headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read().decode("utf-8")).get("data")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None


def music_assistant_link_cached():
    """The link without waiting: the Supervisor is asked in the background."""
    if _ma_link.get("until", 0) <= time.time() and not _ma_link.get("asking"):
        _ma_link["asking"] = True

        def ask():
            try:
                music_assistant_link()
            finally:
                _ma_link["asking"] = False

        threading.Thread(target=ask, daemon=True).start()
    return _ma_link.get("path") or f"/{MA_ADDON_SLUGS[0]}"


def music_assistant_link():
    """Home Assistant path of Music Assistant's sidebar page.

    An add-on's Ingress page lives at /<slug> in the frontend (the old
    /hassio/ingress/<slug> now sends you to the home page). The Supervisor
    tells which Music Assistant add-on (stable, beta or dev) is installed.
    """
    now = time.time()
    if _ma_link.get("until", 0) > now:
        return _ma_link["path"]
    found = None
    for slug in MA_ADDON_SLUGS:
        info = supervisor_get(f"/addons/{slug}/info")
        if isinstance(info, dict) and info.get("version"):
            found = slug
            if info.get("state") == "started":
                break
    _ma_link["path"] = f"/{found or MA_ADDON_SLUGS[0]}"
    _ma_link["until"] = now + (3600 if found else 60)
    if found is None and not _ma_link.get("warned"):
        _ma_link["warned"] = True
        print("[CD Player] Music Assistant add-on not found through the Supervisor.", flush=True)
    return _ma_link["path"]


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
        time.sleep(2)
        try:
            disc_id = current_id()
        except RuntimeError:
            continue  # Drive busy or spinning up: try again later.
        if disc_id == last:
            continue
        last = disc_id
        seen = time.monotonic()
        if disc_id and disc_id.startswith("data-"):
            wait_for_analysis(disc_id)
        if disc_id:
            try:
                current_disc()  # Starts the read-ahead right away.
                identify_cached()  # So the sync picks up the real titles.
                cover_art(current_disc())
            except RuntimeError as exc:
                print(f"[CD Player] No metadata before sync: {exc}", flush=True)
        sync_music_assistant("CD inséré" if disc_id else "CD retiré")
        if disc_id:
            print(f"[CD Player] Disc {disc_id}: titles, cover and MA sync took "
                  f"{time.monotonic() - seen:.1f} s.", flush=True)
            autoplay(disc_id)


HA_BRIDGE = None
_active_streams = [0]
_streams_lock = threading.Lock()


def _streams_changed(delta):
    with _streams_lock:
        _active_streams[0] = max(0, _active_streams[0] + delta)


def ha_state():
    """What the Home Assistant entities show (read from memory, no lookups)."""
    status = device_status()
    present = bool(status["disc_present"])
    if present and status["disc_id"] and _state["disc_id"] != status["disc_id"]:
        try:
            disc_with_identity()  # Disc already in the drive when the add-on started.
        except RuntimeError:
            pass
    with _state_lock:
        disc = dict(_state)
    if not present or disc["disc_id"] != status["disc_id"]:
        disc = {"identity": None, "toc": None, "tracks": None, "disc_id": None}
    release = release_of(disc) if disc["disc_id"] else None
    release = release or {}
    rip = RIPPER.status
    ripping = rip.get("state") == "running"
    playing = _active_streams[0] > 0
    identity = disc.get("identity")
    if not status["exists"]:
        label = "Lecteur introuvable"
    elif ripping:
        label = "Extraction"
    elif not present:
        label = "Tiroir ouvert" if status.get("drive_status") == "tray_open" else "Aucun disque"
    elif not status.get("disc_id"):
        label = "Lecture du disque…"
    elif disc.get("toc") and is_data(disc):
        label = "CD de données"
    elif playing:
        label = "Lecture"
    elif identity is not None and not identity.get("identified") and not release:
        label = "Non reconnu"
    else:
        label = "Prêt"
    ra = status.get("read_ahead") or {}
    tracks = disc.get("tracks") or []
    data = bool(disc.get("toc")) and is_data(disc)
    if data:
        artist, album = datadisc.album_folder(disc["toc"])
        release = {"artist": artist, "title": album, "source": "data"}
    titles = [track_metadata(disc, t["number"])["title"] for t in tracks]
    settings = rip_settings()
    return {
        "disc_label": label,
        "disc_present": present,
        "playing": playing,
        "artist": release.get("artist"),
        "album": release.get("title") or ("CD audio" if present else None),
        "track_count": len(disc["toc"]["audio_files"]) if data else len(tracks),
        "rip_percent": rip.get("percent", 0) if ripping or rip.get("state") == "done" else 0,
        "rip_message": rip.get("message"),
        "read_ahead_percent": (int(100 * ra["cached_bytes"] / ra["total_bytes"])
                               if ra.get("total_bytes") else 0),
        "read_ahead_mode": SETTINGS.get("read_ahead_mode"),
        "autoplay": SETTINGS.get("autoplay"),
        "autoplay_only_if_on": SETTINGS.get("autoplay_only_if_on"),
        "autoplay_player": SETTINGS.get("autoplay_player"),
        "rip_format": settings["format"],
        "rip_secure": settings["mode"] == "secure",
        "cover_key": (f"{disc['disc_id']}:{(identity or {}).get('selected')}"
                      if disc["disc_id"] else None),
        "attributes": {
            "disc_id": disc["disc_id"],
            "artist": release.get("artist"),
            "album": release.get("title"),
            "year": (release.get("date") or "")[:4] or None,
            "label": release.get("label"),
            "disc_number": release.get("disc_number"),
            "disc_count": release.get("disc_count"),
            "source": release.get("source"),
            "duration_s": round(sum(t["duration_s"] for t in tracks)),
            "tracks": titles,
            "kind": "data" if data else ("audio" if disc["disc_id"] else None),
            "formats": ([f"{g['files']} {g['codec']}" for g in disc["toc"]["summary"]]
                        if data else (["PCM 16 bits 44,1 kHz"] if disc["disc_id"] else [])),
        },
    }


def disc_details(disc):
    """Tracks (audio CD) or files (data disc), with their audio format."""
    toc = disc["toc"]
    if is_data(disc):
        keys = ("path", "size", "codec", "lossless", "sample_rate", "bits", "channels",
                "bitrate", "bitrate_mode", "duration")
        return {
            "disc_id": disc["disc_id"], "kind": "data", "volume": toc.get("volume"),
            "summary": toc["summary"], "audio_bytes": toc["audio_bytes"],
            "analysis": dict(toc.get("analysis") or {}),
            "file_count": toc["file_count"], "tracks": [],
            "files": [dict({k: f.get(k) for k in keys},
                           title=(f.get("tags") or {}).get("title"),
                           artist=(f.get("tags") or {}).get("artist"),
                           album=(f.get("tags") or {}).get("album"))
                      for f in toc["audio_files"]],
        }
    flags = toc.get("track_flags") or {}
    return {
        "disc_id": disc["disc_id"], "kind": "audio",
        "format": {
            "codec": "PCM", "bits": 16, "sample_rate": 44100,
            "channels": max([f["channels"] for f in flags.values()] or [2]),
            "bitrate": 1411,
            "preemphasis_tracks": sorted(n for n, f in flags.items() if f["preemphasis"]),
            "data_tracks": toc.get("data_tracks_skipped", 0),
            "cd_text": bool(toc.get("cd_text")),
        },
        "tracks": [
            dict(track, **track_metadata(disc, track["number"]),
                 preemphasis=(flags.get(track["number"]) or {}).get("preemphasis", False))
            for track in disc["tracks"]
        ],
    }


_data_library = {"disc_id": None, "library": None, "covers": {}}


def data_library(disc):
    """Subsonic view of the data disc in the drive, built once per disc."""
    if _data_library["disc_id"] != disc["disc_id"]:
        _data_library.update(disc_id=disc["disc_id"], covers={},
                             library=subsonic.DataLibrary(disc["toc"]))
    return _data_library["library"]


def data_cover(disc, item_id):
    """(type, bytes) of the picture next to an album's files, cached."""
    library = data_library(disc)
    album_id = item_id
    if item_id and item_id.startswith("dar-"):
        album_id = next((a["id"] for a in library.all_albums() if a["artistId"] == item_id),
                        None)
    covers = _data_library["covers"]
    if album_id in covers:
        return covers[album_id]
    image = library.cover_file(album_id)
    cover = None
    if image and image["size"] < 10 * 1024 * 1024:
        try:
            with datadisc.DiscFiles(DEVICE) as files, files.open(image["iso_path"], image.get("facade")) as source:
                data = source.read()
            cover = ("image/png" if image["ext"] == ".png" else "image/jpeg", data)
        except Exception as exc:  # noqa: BLE001 - no cover then
            print(f"[CD Player] Cover file unreadable: {exc}", flush=True)
    covers[album_id] = cover
    return cover


def ha_cover():
    try:
        return cover_art(current_disc())
    except RuntimeError:
        return None


def ha_action(action, value):
    """A button, switch or select changed in Home Assistant."""
    if action == "eject":
        eject_disc()
    elif action == "insert":
        insert_disc()
    elif action == "rip":
        start_rip()
    elif action == "rip_cancel":
        RIPPER.cancel()
    elif action == "ma_sync":
        sync_music_assistant("demande depuis Home Assistant")
    elif action in ("autoplay", "autoplay_only_if_on", "autoplay_player",
                    "rip_format", "rip_secure", "read_ahead_mode"):
        update_settings({action: value})


def ha_players():
    return music_assistant_client().players()


def start_ha_entities():
    if not OPTIONS.get("ha_entities", True):
        return None
    broker = ha_entities.supervisor_mqtt()
    if broker is None:
        print("[CD Player] No MQTT broker: Home Assistant entities disabled "
              "(install the Mosquitto broker add-on).", flush=True)
        return None
    bridge = ha_entities.HaBridge(VERSION, ha_state, ha_action, ha_players, ha_cover)
    try:
        bridge.start(broker)
    except Exception as exc:  # noqa: BLE001 - the add-on works without it
        print(f"[CD Player] MQTT unavailable: {exc}", flush=True)
        return None
    return bridge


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
            if is_data(disc):
                library = data_library(disc)
            else:
                library = audio_library(disc)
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
        if disc and is_data(disc):
            cover = data_cover(disc, item_id)
        elif disc and subsonic.disc_of(item_id) in (
                f"al-{disc['disc_id']}", f"ar-{disc['disc_id']}"):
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

    def send_file(self, song_id, head):
        """A music file of a data disc, as it is on the disc (with Range)."""
        try:
            disc = current_disc()
        except RuntimeError as exc:
            self.send_error(404, str(exc))
            return
        if not is_data(disc):
            self.send_error(404, "Ce disque n'est plus dans le lecteur")
            return
        library = data_library(disc)
        item = library.file_of(song_id)
        if item is None:
            self.send_error(404, "Fichier inconnu")
            return
        song = next(s for s in library.all_songs() if s["id"] == song_id)
        total = item["size"]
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
        self.send_header("Content-Type", song["contentType"])
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if byte_range:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.end_headers()
        if head:
            return
        _streams_changed(+1)
        try:
            with datadisc.DiscFiles(DEVICE) as files, files.open(item["iso_path"], item.get("facade")) as source:
                source.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = source.read(min(remaining, 1 << 16))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001 - log and close the stream
            print(f"[CD Player] File stream stopped: {exc}", flush=True)
        finally:
            _streams_changed(-1)
        self.close_connection = True

    def send_stream(self, song_id, head):
        if song_id and song_id.startswith("df-"):
            self.send_file(song_id, head)
            return
        if RIPPER.uses_drive and not CACHE.external:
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
        _streams_changed(+1)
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

            if CACHE.external and CACHE.disc_id == disc["disc_id"]:
                # Secure rip in progress: rip this track (and the next) first.
                RIPPER.prioritize(*[n for n in (number, number + 1)
                                     if not CACHE.is_complete(n)])
                CACHE.read(number, offset, remaining, self.wfile.write, timeout=600)
            elif read_ahead_on() and CACHE.disc_id == disc["disc_id"]:
                CACHE.read(number, offset, remaining, self.wfile.write)
            else:
                READER.stream(number, sector, remaining + skip, write)
        except RuntimeError as exc:
            print(f"[CD Player] Stream stopped: {exc}", flush=True)
        except (BrokenPipeError, ConnectionResetError):
            pass  # The player closed the connection (seek, stop, next track).
        finally:
            _streams_changed(-1)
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
        actions = {
            "/api/eject": lambda body: eject_disc(),
            "/api/insert": lambda body: insert_disc(),
            "/api/release": lambda body: self.after_change(
                select_release(str(body.get("id") or ""))),
            "/api/manual": lambda body: self.after_change(save_manual_entry(body)),
            "/api/identify/refresh": lambda body: self.after_change(refresh_identity()),
            "/api/settings": lambda body: update_settings(body),
            "/api/playback": playback_control,
        }
        action = actions.get(self.path.rstrip("/"))
        if action is None:
            self.send_error(404)
            return
        try:
            length = min(int(self.headers.get("Content-Length") or 0), 1 << 16)
            body = json.loads(self.rfile.read(length) or b"{}") if length else {}
            if not isinstance(body, dict):
                raise ValueError("JSON object expected")
            send_json(self, action(body))
        except (RuntimeError, ValueError, OSError) as exc:
            send_json(self, {"ok": False, "message": str(exc)}, 409)

    @staticmethod
    def after_change(identity):
        """New titles for the disc: let Music Assistant pick them up."""
        threading.Thread(
            target=sync_music_assistant, args=("titres modifiés",), daemon=True
        ).start()
        return identity

    def do_GET(self):
        # Keep the add-on UI accessible only through Home Assistant Ingress.
        if self.client_address[0] != INGRESS_PROXY_IP:
            self.send_error(403, "Ingress access only")
            return

        if self.path in ("/api/status", "/api/status/"):
            status = device_status()
            status["subsonic_port"] = SUBSONIC_PORT
            status["music_assistant_link"] = music_assistant_link_cached()
            status["subsonic_password_set"] = bool(OPTIONS.get("subsonic_password"))
            status["disc_store"] = discstore.usage()
            status["rip"] = dict(RIPPER.status, settings=rip_settings())
            status["music_assistant_sync"] = dict(
                _sync_status, token_set=bool(OPTIONS.get("music_assistant_token"))
            )
            status["settings"] = SETTINGS
            status["autoplay"] = _autoplay_status
            status["version"] = VERSION
            status["ha_entities"] = (
                {"enabled": True, "connected": HA_BRIDGE.connected, "error": HA_BRIDGE.error}
                if HA_BRIDGE else {"enabled": False}
            )
            send_json(self, status)
            return

        if self.path.startswith("/api/playback"):
            query = dict(urllib.parse.parse_qsl(self.path.partition("?")[2]))
            try:
                send_json(self, playback(query.get("player", "")))
            except RuntimeError as exc:
                send_json(self, {"error": str(exc)}, 200)
            return

        if self.path in ("/api/players", "/api/players/"):
            try:
                send_json(self, {"players": music_assistant_client().players()})
            except RuntimeError as exc:
                send_json(self, {"players": [], "error": str(exc)}, 200)
            return

        if self.path.startswith("/api/cover"):
            try:
                cover = cover_art(disc_with_identity())
            except RuntimeError:
                cover = None
            if not cover:
                self.send_error(404, "No cover art")
                return
            self.send_response(200)
            self.send_header("Content-Type", cover[0])
            self.send_header("Content-Length", str(len(cover[1])))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(cover[1])
            return

        if self.path in ("/api/tracks", "/api/tracks/"):
            try:
                disc = current_disc()
                send_json(self, disc_details(disc))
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


with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html"),
          encoding="utf-8") as _page:
    INDEX_HTML = _page.read()


def serve(port, handler):
    server = ThreadingHTTPServer(("0.0.0.0", port), handler)
    server.daemon_threads = True
    print(f"[CD Player] {handler.__name__} listening on 0.0.0.0:{port}", flush=True)
    server.serve_forever()


class TimestampedStream:
    """Puts the local date and time in front of every log line.

    Home Assistant gives add-ons the TZ variable; tzdata turns it into the
    local time.
    """

    def __init__(self, stream):
        self._stream = stream
        self._lock = threading.Lock()
        self._at_line_start = True

    def write(self, text):
        with self._lock:
            out = []
            for part in text.splitlines(keepends=True):
                if self._at_line_start and part.strip():
                    out.append(time.strftime("%Y-%m-%d %H:%M:%S "))
                out.append(part)
                self._at_line_start = part.endswith("\n")
            self._stream.write("".join(out))
        return len(text)

    def flush(self):
        self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


if __name__ == "__main__":
    sys.stdout = TimestampedStream(sys.stdout)
    sys.stderr = TimestampedStream(sys.stderr)
    threading.Thread(
        target=serve, args=(SUBSONIC_PORT, SubsonicHandler), daemon=True
    ).start()
    threading.Thread(target=library_watcher, daemon=True).start()
    HA_BRIDGE = start_ha_entities()
    serve(PORT, Handler)
