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


FACADES = ("rr_path", "joliet_path", "udf_path", "iso_path")  # preference on a tie
CDROMMULTISESSION = 0x5310
CDROM_LBA = 0x01
SECTOR = 2048


def last_session_start(handle):
    """LBA where the last session of a multisession disc starts, else 0."""
    try:
        import fcntl
        import struct
        buf = bytearray(struct.pack("iBB2x", 0, CDROM_LBA, 0))
        fcntl.ioctl(handle.fileno(), CDROMMULTISESSION, buf, True)
        lba, _fmt, xa = struct.unpack("iBB2x", bytes(buf))
    except (OSError, ImportError, ValueError):
        return 0
    return lba if xa and lba > 0 else 0


class SessionReader:
    """File object that reads the volume descriptors of a later session.

    On a multisession disc each session writes a full filesystem whose
    extents are absolute sector numbers, but its volume descriptors sit at
    sector 16 of that session, not of the disc. pycdlib always reads them at
    sector 16, so only that area is redirected.
    """

    def __init__(self, raw, session_start):
        self._raw = raw
        self._shift = session_start * SECTOR
        self._pos = 0
        count = 0
        while count < 64:  # the descriptor set and the first sector after it
            raw.seek(self._shift + (16 + count) * SECTOR)
            head = raw.read(6)
            count += 1
            if head[1:6] not in (b"CD001", b"CDW02", b"BEA01", b"NSR02", b"NSR03",
                                 b"TEA01", b"BOOT2"):
                break
        self._area = (16 * SECTOR, (16 + count) * SECTOR)

    def seek(self, offset, whence=0):
        if whence == 0:
            self._pos = offset
        elif whence == 1:
            self._pos += offset
        else:
            self._pos = self._raw.seek(offset, 2)
        return self._pos

    def tell(self):
        return self._pos

    def read(self, size=-1):
        start, end = self._area
        if size is None or size < 0:
            size = max(end - self._pos, 0) if start <= self._pos < end else -1
        if start <= self._pos < end:
            size = min(size, end - self._pos) if size >= 0 else end - self._pos
            self._raw.seek(self._pos + self._shift)
        else:
            self._raw.seek(self._pos)
        data = self._raw.read(size)
        self._pos += len(data)
        return data

    def readinto(self, buf):
        data = self.read(len(buf))
        buf[:len(data)] = data
        return len(data)

    def fileno(self):
        return self._raw.fileno()

    def close(self):
        self._raw.close()


def _new_iso(fp):
    import pycdlib
    iso = pycdlib.PyCdlib()
    iso.open_fp(fp)
    return iso


def _open_iso(device):
    """(iso, handle, session start); the last session is tried first."""
    try:
        import pycdlib  # noqa: F401
    except ImportError as exc:
        raise DataDiscError("pycdlib n'est pas installé.") from exc
    handle = open(device, "rb")
    session = last_session_start(handle)
    starts = [session, 0] if session else [0]
    error = None
    for start in starts:
        fp = SessionReader(handle, start) if start else handle
        try:
            return _new_iso(fp), fp, start
        except Exception as exc:  # noqa: BLE001 - pycdlib raises its own types
            error = exc
    handle.close()
    raise DataDiscError(f"Système de fichiers du disque illisible : {error}") from error


def _available_facades(iso):
    found = []
    for facade, test in (("rr_path", iso.has_rock_ridge), ("joliet_path", iso.has_joliet),
                         ("udf_path", iso.has_udf)):
        try:
            if test():
                found.append(facade)
        except Exception:  # noqa: BLE001
            pass
    found.append("iso_path")
    return found


def _clean(name, facade):
    """Drop the ';1' version that ISO 9660 and most Joliet names carry."""
    if facade != "udf_path":
        base, sep, version = name.rpartition(";")
        if sep and base and version.isdigit():
            name = base
    if facade == "iso_path":
        name = name.rstrip(".")
    return name


def _is_audio(path):
    return os.path.splitext(path)[1].lower() in AUDIO_TYPES


class DiscFiles:
    """Open filesystem of the inserted data disc.

    Every name tree the disc carries (Rock Ridge, Joliet, UDF, plain ISO 9660)
    is listed and the one showing the most audio files is used: burning
    software does not always fill them all.
    """

    def __init__(self, device):
        self.iso, self._handle, self.session = _open_iso(device)
        self.facades = _available_facades(self.iso)
        self.facade = self.facades[0]
        self._files = None
        self.problems = []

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

    def _walk_facade(self, facade):
        files = []
        for dirpath, _dirs, names in self.iso.walk(**{facade: "/"}):
            for raw in names:
                name = _clean(raw, facade)
                path = (dirpath.rstrip("/") + "/" + raw)
                try:
                    record = self.iso.get_record(**{facade: path})
                    size = record.get_data_length()
                except Exception as exc:  # noqa: BLE001 - an odd entry is skipped
                    if len(self.problems) < 5:
                        self.problems.append(f"{facade} {path}: {exc}")
                    continue
                display = (dirpath.rstrip("/") + "/" + name).lstrip("/")
                files.append({"path": display, "iso_path": path, "size": size,
                              "facade": facade})
        files.sort(key=lambda f: f["path"].lower())
        return files

    def walk(self):
        """[(path, size)] of every file on the disc, sorted by path."""
        if self._files is not None:
            return self._files
        best = None
        for facade in self.facades:
            try:
                files = self._walk_facade(facade)
            except Exception as exc:  # noqa: BLE001 - try the next name tree
                self.problems.append(f"{facade}: {exc}")
                continue
            score = (sum(1 for f in files if _is_audio(f["path"])), len(files))
            if best is None or score > best[0]:
                best = (score, facade, files)
        if best is None:
            raise DataDiscError("Aucune arborescence lisible sur le disque.")
        _score, self.facade, self._files = best
        return self._files

    def open(self, iso_path, facade=None):
        return self.iso.open_file_from_iso(**{facade or self.facade: iso_path})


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


INFO_KEYS = ("codec", "lossless", "sample_rate", "bits", "channels", "bitrate",
             "bitrate_mode", "duration", "tags")


def read_data_disc(device, analyse=True):
    """Describe the inserted data disc: label, audio files and their format.

    With analyse=False only the file list is read (seconds): each audio
    file's header is read later by analyse(), which needs a seek per file
    and takes a minute on a full MP3 CD.
    """
    with DiscFiles(device) as disc:
        files = disc.walk()
        label = disc.volume_label()
        audio = []
        extras = []
        for entry in files:
            ext = os.path.splitext(entry["path"])[1].lower()
            if ext in AUDIO_TYPES:
                audio.append(dict(entry, ext=ext, codec=AUDIO_TYPES[ext],
                                  lossless=AUDIO_TYPES[ext] in LOSSLESS))
            elif ext in COPY_EXTRA:
                extras.append(dict(entry, ext=ext))
        facade, session, problems = disc.facade, disc.session, disc.problems
        names = ", ".join(disc.facades)
        if analyse:
            _analyse_open(disc, audio)
    digest = hashlib.sha1(
        ("|".join([label or ""] + [f"{f['path']}:{f['size']}" for f in files]))
        .encode("utf-8")
    ).hexdigest()[:20]
    result = {
        "kind": "data",
        "disc_id": f"data-{digest}",
        "volume": label,
        "filesystem": {"names": facade.replace("_path", ""), "session_start": session,
                       "available": names, "problems": problems,
                       "first_files": [f["path"] for f in files[:10]]},
        "file_count": len(files),
        "audio_files": audio,
        "extra_files": extras,
        "audio_bytes": sum(f["size"] for f in audio),
        "summary": summarize(audio),
        "track_count": len(audio),
        "tracks": [],
        "analysis": {"done": len(audio) if analyse else 0, "total": len(audio),
                     "running": False},
    }
    return result


def _analyse_open(disc, audio, progress=None, stop=None):
    started = time.monotonic()
    for index, item in enumerate(audio):
        if stop is not None and stop():
            return False
        if index < MAX_ANALYSED and time.monotonic() - started < ANALYSE_SECONDS \
                and "duration" not in item:
            try:
                with disc.open(item["iso_path"], item.get("facade")) as handle:
                    info = audio_info(handle, item["ext"])
            except Exception:  # noqa: BLE001 - keep the file, without details
                info = None
            if info:
                item.update(info)
        if progress is not None:
            progress(index + 1)
    return True


def apply_known(result, known):
    """Copy saved header info ({path: info}) onto the files. True if all known."""
    missing = 0
    for item in result["audio_files"]:
        info = (known or {}).get(item["path"])
        if info:
            item.update({k: info[k] for k in INFO_KEYS if k in info})
        else:
            missing += 1
    finish(result)
    return missing == 0


def known_info(result):
    """{path: info} of the analysed files, to save."""
    return {item["path"]: {k: item[k] for k in INFO_KEYS if k in item}
            for item in result["audio_files"] if "duration" in item}


def analyse(device, result, stop=None):
    """Read every audio file's header, updating `result` as it goes."""
    analysis = result["analysis"]
    analysis.update(running=True, done=0)

    def progress(done):
        analysis["done"] = done

    try:
        with DiscFiles(device) as disc:
            complete = _analyse_open(disc, result["audio_files"], progress, stop)
    finally:
        analysis["running"] = False
    finish(result)
    return complete


def finish(result):
    result["summary"] = summarize(result["audio_files"])
    result["analysis"]["done"] = result["analysis"]["total"]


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
