"""Data CDs and DVDs holding music files (MP3, FLAC, WAV...).

The filesystem (ISO 9660 with Joliet or Rock Ridge, or UDF) is read in
Python with pycdlib straight from the drive, without mounting it (an add-on
cannot mount). Each audio file's header is read with mutagen to get its
format, sample rate, bit depth and bitrate.
"""

import hashlib
import os
import time

AUDIO_TYPES = {
    ".mp3": "MP3", ".flac": "FLAC", ".wav": "WAV", ".ogg": "Ogg Vorbis",
    ".oga": "Ogg Vorbis", ".opus": "Opus", ".m4a": "AAC/ALAC", ".aac": "AAC",
    ".wma": "WMA", ".aif": "AIFF", ".aiff": "AIFF", ".ape": "APE", ".wv": "WavPack",
    ".dsf": "DSD", ".dff": "DSD",
}
LOSSLESS = {"FLAC", "WAV", "AIFF", "APE", "WavPack", "ALAC", "DSD"}
IMAGE_TYPES = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp"}
COPY_EXTRA = IMAGE_TYPES | {".cue", ".log", ".m3u", ".m3u8", ".nfo", ".txt", ".pdf"}
MAX_ANALYSED = 400  # files whose header is read; more would keep the drive busy
ANALYSE_SECONDS = 90


class DataDiscError(RuntimeError):
    pass


def _open_iso(device):
    try:
        import pycdlib
    except ImportError as exc:
        raise DataDiscError("pycdlib n'est pas installé.") from exc
    handle = open(device, "rb")
    iso = pycdlib.PyCdlib()
    try:
        iso.open_fp(handle)
    except Exception as exc:  # pycdlib raises its own exception types
        handle.close()
        raise DataDiscError(f"Système de fichiers du disque illisible : {exc}") from exc
    if iso.has_rock_ridge():
        facade = "rr_path"
    elif iso.has_joliet():
        facade = "joliet_path"
    elif iso.has_udf():
        facade = "udf_path"
    else:
        facade = "iso_path"
    return iso, handle, facade


def _clean(name, facade):
    """ISO 9660 names end with ';1' and may keep a trailing dot."""
    if facade == "iso_path":
        name = name.split(";", 1)[0].rstrip(".")
    return name


class DiscFiles:
    """Open filesystem of the inserted data disc."""

    def __init__(self, device):
        self.iso, self._handle, self.facade = _open_iso(device)

    def close(self):
        try:
            self.iso.close()
        finally:
            self._handle.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def volume_label(self):
        try:
            label = self.iso.pvd.volume_identifier.decode("ascii", "replace").strip()
        except AttributeError:
            label = ""
        if self.facade == "joliet_path":
            try:
                label = (self.iso.joliet_vd.volume_identifier
                         .decode("utf-16-be", "replace").strip()) or label
            except AttributeError:
                pass
        return label.strip("\x00 ") or None

    def walk(self):
        """[(path, size)] of every file on the disc, sorted by path."""
        files = []
        for dirpath, _dirs, names in self.iso.walk(**{self.facade: "/"}):
            for raw in names:
                name = _clean(raw, self.facade)
                path = (dirpath.rstrip("/") + "/" + raw)
                try:
                    record = self.iso.get_record(**{self.facade: path})
                    size = record.get_data_length()
                except Exception:  # noqa: BLE001 - an odd entry is skipped
                    continue
                display = (dirpath.rstrip("/") + "/" + name).lstrip("/")
                files.append({"path": display, "iso_path": path, "size": size})
        files.sort(key=lambda f: f["path"].lower())
        return files

    def open(self, iso_path):
        return self.iso.open_file_from_iso(**{self.facade: iso_path})


def audio_info(fileobj, ext):
    """{'codec','sample_rate','bits','channels','bitrate','duration','tags'} or None."""
    try:
        from mutagen import aiff, asf, flac, monkeysaudio, mp3, mp4
        from mutagen import oggopus, oggvorbis, wave, wavpack
    except ImportError:
        return None
    classes = {
        ".mp3": mp3.EasyMP3, ".flac": flac.FLAC, ".wav": wave.WAVE,
        ".ogg": oggvorbis.OggVorbis, ".oga": oggvorbis.OggVorbis, ".opus": oggopus.OggOpus,
        ".m4a": mp4.MP4, ".aac": mp4.MP4, ".wma": asf.ASF, ".aif": aiff.AIFF,
        ".aiff": aiff.AIFF, ".ape": monkeysaudio.MonkeysAudio, ".wv": wavpack.WavPack,
    }
    cls = classes.get(ext)
    if cls is None:
        return None
    try:
        audio = cls(fileobj)
    except Exception:  # noqa: BLE001 - mutagen raises many kinds of errors
        return None
    info = audio.info
    codec = AUDIO_TYPES.get(ext)
    if ext == ".m4a":
        codec = "ALAC" if "alac" in str(getattr(info, "codec", "")).lower() else "AAC"
    bitrate = getattr(info, "bitrate", 0) or 0
    tags = {}
    try:
        raw = audio.tags or {}
        for key, names in (("artist", ("artist", "\xa9ART", "Author", "ARTIST")),
                           ("album", ("album", "\xa9alb", "WM/AlbumTitle", "ALBUM")),
                           ("title", ("title", "\xa9nam", "Title", "TITLE")),
                           ("albumartist", ("albumartist", "aART", "WM/AlbumArtist",
                                            "ALBUMARTIST", "album artist")),
                           ("tracknumber", ("tracknumber", "trkn", "WM/TrackNumber",
                                            "TRACKNUMBER")),
                           ("discnumber", ("discnumber", "disk", "WM/PartOfSet", "DISCNUMBER")),
                           ("date", ("date", "\xa9day", "WM/Year", "DATE", "year")),
                           ("genre", ("genre", "\xa9gen", "WM/Genre", "GENRE"))):
            for name in names:
                value = raw.get(name) if hasattr(raw, "get") else None
                if value:
                    value = value[0] if isinstance(value, list) else value
                    if isinstance(value, tuple):  # MP4 track/disc: (number, total)
                        value = value[0]
                    tags[key] = str(value)
                    break
    except Exception:  # noqa: BLE001 - tags are a bonus
        pass
    return {
        "codec": codec,
        "lossless": codec in LOSSLESS,
        "sample_rate": getattr(info, "sample_rate", None),
        "bits": getattr(info, "bits_per_sample", None),
        "channels": getattr(info, "channels", None),
        "bitrate": round(bitrate / 1000) if bitrate else None,
        "bitrate_mode": _bitrate_mode(info),
        "duration": round(getattr(info, "length", 0) or 0, 1),
        "tags": tags,
    }


def _bitrate_mode(info):
    mode = getattr(info, "bitrate_mode", None)
    name = getattr(mode, "name", None) or (str(mode) if mode is not None else "")
    name = name.upper()
    if "VBR" in name:
        return "VBR"
    if "CBR" in name:
        return "CBR"
    if "ABR" in name:
        return "ABR"
    return None


def read_data_disc(device):
    """Describe the inserted data disc: label, audio files and their format."""
    with DiscFiles(device) as disc:
        label = disc.volume_label()
        files = disc.walk()
        audio = []
        extras = []
        started = time.monotonic()
        for entry in files:
            ext = os.path.splitext(entry["path"])[1].lower()
            if ext in AUDIO_TYPES:
                item = dict(entry, ext=ext, codec=AUDIO_TYPES[ext],
                            lossless=AUDIO_TYPES[ext] in LOSSLESS)
                if len(audio) < MAX_ANALYSED and time.monotonic() - started < ANALYSE_SECONDS:
                    try:
                        with disc.open(entry["iso_path"]) as handle:
                            info = audio_info(handle, ext)
                    except Exception:  # noqa: BLE001 - keep the file, without details
                        info = None
                    if info:
                        item.update(info)
                audio.append(item)
            elif ext in COPY_EXTRA:
                extras.append(dict(entry, ext=ext))
    digest = hashlib.sha1(
        ("|".join([label or ""] + [f"{f['path']}:{f['size']}" for f in files]))
        .encode("utf-8")
    ).hexdigest()[:20]
    return {
        "kind": "data",
        "disc_id": f"data-{digest}",
        "volume": label,
        "file_count": len(files),
        "audio_files": audio,
        "extra_files": extras,
        "audio_bytes": sum(f["size"] for f in audio),
        "summary": summarize(audio),
        "track_count": len(audio),
        "tracks": [],
    }


def summarize(audio):
    """Per codec: file count, sample rates, bit depths and bitrate range."""
    groups = {}
    for item in audio:
        group = groups.setdefault(item["codec"], {
            "codec": item["codec"], "lossless": item.get("lossless", False), "files": 0,
            "sample_rates": set(), "bits": set(), "bitrates": [], "modes": set(),
            "duration": 0.0})
        group["files"] += 1
        if item.get("sample_rate"):
            group["sample_rates"].add(item["sample_rate"])
        if item.get("bits"):
            group["bits"].add(item["bits"])
        if item.get("bitrate"):
            group["bitrates"].append(item["bitrate"])
        if item.get("bitrate_mode"):
            group["modes"].add(item["bitrate_mode"])
        group["duration"] += item.get("duration") or 0
    result = []
    for group in groups.values():
        rates = group.pop("bitrates")
        result.append(dict(
            group,
            sample_rates=sorted(group["sample_rates"]),
            bits=sorted(group["bits"]),
            modes=sorted(group["modes"]),
            bitrate_min=min(rates) if rates else None,
            bitrate_max=max(rates) if rates else None,
            duration=round(group["duration"]),
        ))
    result.sort(key=lambda g: -g["files"])
    return result


def album_folder(disc):
    """(artist, album) shared by every tagged file, else (None, volume label)."""
    artists = {f.get("tags", {}).get("artist") for f in disc["audio_files"]}
    albums = {f.get("tags", {}).get("album") for f in disc["audio_files"]}
    if len(albums) == 1 and None not in albums and len(artists) == 1 and None not in artists:
        return artists.pop(), albums.pop()
    return None, disc.get("volume") or "CD de données"
