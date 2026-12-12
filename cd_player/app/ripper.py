"""Rip the inserted CD to files under /media.

Each track is read as raw PCM (cdparanoia, or the read-ahead cache in fast
mode) and piped into an encoder: flac, lame (MP3), opusenc (Opus), or written
as WAV. Files are tagged from MusicBrainz and get the front cover.

Layout: <folder>/<album artist>/<album> (<year>)/[CD <n>/]<NN> - <title>.<ext>
"""

import os
import re
import subprocess
import threading
import time

import cdaudio

FORMATS = ("flac", "mp3", "opus", "wav")
MEDIA_ROOT = os.environ.get("MEDIA_ROOT", "/media")
CHUNK = cdaudio.SECTOR_BYTES * 32


def safe_name(text, fallback):
    """A file/folder name without characters that break paths or Samba."""
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(text or "")).strip(" .")
    return text[:120] or fallback


def output_folder(folder):
    """Resolve the configured folder; it must stay inside /media."""
    root = os.path.realpath(MEDIA_ROOT)
    folder = (folder or "/media/music").strip()
    if folder == "/media" or folder.startswith("/media/"):
        folder = folder[len("/media"):].lstrip("/")
    path = os.path.realpath(os.path.join(root, folder))
    if path != root and not path.startswith(root + os.sep):
        raise RuntimeError("Le dossier d'extraction doit être dans /media.")
    return path


def encoder_command(settings, tags, cover_path, out_path):
    """Command that reads raw CD PCM on stdin and writes `out_path`."""
    fmt = settings["format"]
    if fmt == "flac":
        cmd = ["flac", "--silent", "--force", "--force-raw-format", "--endian=little",
               "--sign=signed", "--channels=2", "--bps=16", "--sample-rate=44100",
               f"-{int(settings.get('flac_level', 5))}"]
        for key, value in tags.items():
            if value:
                cmd.append(f"--tag={key.upper()}={value}")
        if cover_path:
            cmd.append(f"--picture={cover_path}")
        return cmd + ["-o", out_path, "-"]
    if fmt == "mp3":
        quality = str(settings.get("mp3_quality", "V0"))
        cmd = ["lame", "--quiet", "-r", "-s", "44.1", "--bitwidth", "16",
               "--little-endian", "--signed", "-m", "j"]
        cmd += ["-V", quality[1:]] if quality.upper().startswith("V") else \
            ["-b", quality.rstrip("kK"), "--cbr"]
        cmd += ["--add-id3v2", "--id3v2-utf16"]
        for flag, key in (("--tt", "title"), ("--ta", "artist"), ("--tl", "album"),
                          ("--ty", "date"), ("--tn", "tracknumber")):
            if tags.get(key):
                cmd += [flag, str(tags[key])]
        if tags.get("albumartist"):
            cmd += ["--tv", f"TPE2={tags['albumartist']}"]
        if tags.get("discnumber"):
            cmd += ["--tv", f"TPOS={tags['discnumber']}"]
        if cover_path:
            cmd += ["--ti", cover_path]
        return cmd + ["-", out_path]
    if fmt == "opus":
        cmd = ["opusenc", "--quiet", "--raw", "--raw-bits", "16", "--raw-rate", "44100",
               "--raw-chan", "2", "--raw-endianness", "0",
               "--bitrate", str(int(settings.get("opus_bitrate", 160)))]
        for key, value in tags.items():
            if value:
                cmd += ["--comment", f"{key.upper()}={value}"]
        if cover_path:
            cmd += ["--picture", cover_path]
        return cmd + ["-", out_path]
    raise ValueError(f"format inconnu : {fmt}")


class Ripper:
    def __init__(self, device):
        self.device = device
        self._lock = threading.Lock()
        self._thread = None
        self._cancel = threading.Event()
        self._processes = []
        self._priority = []  # tracks wanted by playback, ripped first
        self.status = {"state": "idle", "message": "Aucune extraction en cours."}

    def prioritize(self, *numbers):
        """Rip these tracks next (playback during a secure rip)."""
        with self._lock:
            self._priority = [n for n in numbers] + [
                n for n in self._priority if n not in numbers]

    @property
    def running(self):
        thread = self._thread
        return thread is not None and thread.is_alive()

    @property
    def uses_drive(self):
        """True while cdparanoia reads the drive for the rip."""
        return self.running and bool(self.status.get("uses_drive"))

    def start(self, disc, album, track_meta, cover, settings, cache=None, tee=None):
        """Start ripping in the background. `cover` is (type, bytes) or None."""
        if settings["format"] not in FORMATS:
            raise RuntimeError(f"Format non pris en charge : {settings['format']}")
        with self._lock:
            if self.running:
                raise RuntimeError("Une extraction est déjà en cours.")
            base = output_folder(settings.get("folder"))
            year = str(album.get("date") or "")[:4]
            artist = safe_name(album.get("artist"), "Artiste inconnu")
            title = album.get("album") or f"CD {disc['disc_id'][:8]}"
            folder = os.path.join(
                base, artist, safe_name(f"{title} ({year})" if year.isdigit() else title, "Album")
            )
            if (album.get("disc_count") or 1) > 1 and album.get("disc_number"):
                folder = os.path.join(folder, f"CD {album['disc_number']}")
            self._cancel.clear()
            self.status = {
                "state": "running", "mode": settings.get("mode", "secure"),
                "uses_drive": cache is None or settings.get("mode") == "secure",
                "format": settings["format"], "folder": folder,
                "track": None, "tracks_done": 0, "track_count": len(disc["tracks"]),
                "percent": 0, "message": "Extraction en cours…", "started": time.time(),
            }
            self._priority = []
            self._thread = threading.Thread(
                target=self._run,
                args=(disc, album, track_meta, cover, settings, folder, cache, tee),
                daemon=True,
            )
            self._thread.start()
        return self.status

    def start_copy(self, device, disc, settings, opener=None):
        """Copy the music files of a data disc as they are (no re-encoding)."""
        import datadisc

        with self._lock:
            if self.running:
                raise RuntimeError("Une extraction est déjà en cours.")
            files = disc["audio_files"] + disc.get("extra_files", [])
            if not disc["audio_files"]:
                raise RuntimeError("Aucun fichier audio sur ce disque.")
            artist, album = datadisc.album_folder(disc)
            base = output_folder(settings.get("folder"))
            folder = os.path.join(base, safe_name(artist, "Artiste inconnu"),
                                  safe_name(album, "CD de données")) if artist \
                else os.path.join(base, safe_name(album, "CD de données"))
            self._cancel.clear()
            self.status = {
                "state": "running", "mode": "copy", "uses_drive": True, "format": "copie",
                "folder": folder, "track": None, "tracks_done": 0,
                "track_count": len(disc["audio_files"]), "percent": 0,
                "message": "Copie des fichiers…", "started": time.time(),
            }
            self._thread = threading.Thread(
                target=self._run_copy,
                args=(opener or (lambda: datadisc.DiscFiles(device)), files, folder),
                daemon=True,
            )
            self._thread.start()
        return self.status

    def _run_copy(self, opener, files, folder):
        total = sum(f["size"] for f in files) or 1
        done = 0
        current = None
        try:
            with opener() as disc:
                for index, item in enumerate(files, start=1):
                    if self._cancel.is_set():
                        break
                    parts = [safe_name(p, "_") for p in item["path"].split("/") if p]
                    current = os.path.join(folder, *parts)
                    if not os.path.realpath(current).startswith(
                            os.path.realpath(folder) + os.sep):
                        raise RuntimeError(f"Chemin refusé : {item['path']}")
                    os.makedirs(os.path.dirname(current), exist_ok=True)
                    self.status.update(message=f"Fichier {index}/{len(files)} : {parts[-1]}")
                    with disc.open(item["iso_path"], item.get("facade")) as source, open(current, "wb") as sink:
                        while True:
                            if self._cancel.is_set():
                                break
                            chunk = source.read(1 << 20)
                            if not chunk:
                                break
                            sink.write(chunk)
                            done += len(chunk)
                            self.status["percent"] = int(100 * done / total)
                    if self._cancel.is_set():
                        break
                    if item.get("codec"):
                        self.status["tracks_done"] += 1
                    current = None
            if self._cancel.is_set():
                self.status.update(state="cancelled", message="Copie annulée.")
            else:
                self.status.update(state="done", percent=100,
                                   message=f"Copie terminée : {folder}")
                print(f"[CD Player] Copy finished: {folder}", flush=True)
        except Exception as exc:  # Report anything to the page and the log.
            self.status.update(state="error", message=f"Erreur de copie : {exc}")
            print(f"[CD Player] Copy failed: {exc}", flush=True)
        finally:
            if current and os.path.exists(current) and self.status["state"] != "done":
                os.remove(current)

    def cancel(self):
        self._cancel.set()
        for process in list(self._processes):
            if process.poll() is None:
                process.terminate()

    def _next_track(self, remaining):
        with self._lock:
            for number in self._priority:
                track = next((t for t in remaining if t["number"] == number), None)
                if track:
                    return track
        return remaining[0]

    def _run(self, disc, album, track_meta, cover, settings, folder, cache, tee=None):
        current = None
        try:
            os.makedirs(folder, exist_ok=True)
            cover_path = None
            if cover:
                cover_path = os.path.join(folder, "cover.png" if "png" in cover[0] else "cover.jpg")
                with open(cover_path, "wb") as handle:
                    handle.write(cover[1])
            tracks = disc["tracks"]
            total_bytes = sum(t["sectors"] for t in tracks) * cdaudio.SECTOR_BYTES
            done_bytes = 0
            ext = settings["format"]
            remaining = list(tracks)
            while remaining:
                if self._cancel.is_set():
                    break
                track = self._next_track(remaining)
                remaining.remove(track)
                number = track["number"]
                meta = track_meta(number)
                name = f"{number:02d} - {safe_name(meta.get('title'), f'Piste {number}')}.{ext}"
                current = os.path.join(folder, name)
                self.status.update(track=number, message=f"Piste {number}/{len(tracks)}")
                tags = {
                    "title": meta.get("title"),
                    "artist": meta.get("artist") or album.get("artist"),
                    "album": album.get("album"),
                    "albumartist": album.get("artist"),
                    "date": album.get("date"),
                    "tracknumber": f"{number}/{len(tracks)}" if ext == "mp3" else str(number),
                    "tracktotal": None if ext == "mp3" else str(len(tracks)),
                    "musicbrainz_albumid": album.get("release_id"),
                }
                if (album.get("disc_count") or 1) > 1 and album.get("disc_number"):
                    tags["discnumber"] = str(album["disc_number"])
                    tags["disctotal"] = None if ext == "mp3" else str(album["disc_count"])
                size = track["sectors"] * cdaudio.SECTOR_BYTES

                def progress(n, base=done_bytes):
                    self.status["percent"] = int(100 * (base + n) / total_bytes)

                self._rip_track(track, size, settings, tags, cover_path, current, cache,
                                progress, tee)
                if self._cancel.is_set():
                    break  # `current` is half written: removed below.
                done_bytes += size
                self.status["tracks_done"] = self.status["tracks_done"] + 1
                current = None
            if self._cancel.is_set():
                self.status.update(state="cancelled", message="Extraction annulée.")
            else:
                self.status.update(state="done", percent=100, track=None,
                                   message=f"Extraction terminée : {folder}")
                print(f"[CD Player] Rip finished: {folder}", flush=True)
        except Exception as exc:  # Report anything to the page and the log.
            self.status.update(state="error", message=f"Erreur d'extraction : {exc}")
            print(f"[CD Player] Rip failed: {exc}", flush=True)
        finally:
            if current and os.path.exists(current) and self.status["state"] != "done":
                os.remove(current)  # No half-written file left behind.
            self._processes = []

    def _source(self, track, settings):
        cmd = ["cdparanoia", "-d", self.device, "-q", "-r"]
        if settings.get("mode") != "secure":
            cmd.append("-Z")
        cmd += [f"{track['number']}-{track['number']}", "-"]
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def _rip_track(self, track, size, settings, tags, cover_path, out_path, cache, progress,
                   tee=None):
        if settings["format"] == "wav":
            sink = open(out_path, "wb")
            sink.write(cdaudio.wav_header(size, tags.get("title"), tags.get("artist"),
                                          tags.get("album"), str(track["number"])))
            encoder = None
            write = sink.write
        else:
            encoder = subprocess.Popen(
                encoder_command(settings, tags, cover_path, out_path),
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )
            self._processes.append(encoder)
            sink = encoder.stdin
            write = sink.write
        written = [0]

        from_drive = cache is None or settings.get("mode") == "secure"

        def feed(chunk):
            if self._cancel.is_set():
                raise InterruptedError
            write(chunk)
            if tee and from_drive:
                tee(track["number"], written[0], chunk)  # Playable while ripping.
            written[0] += len(chunk)
            progress(written[0])

        try:
            if cache is not None and settings.get("mode") != "secure":
                cache.read(track["number"], 0, size, feed, timeout=120)
            else:
                source = self._source(track, settings)
                self._processes.append(source)
                while True:
                    chunk = source.stdout.read(CHUNK)
                    if not chunk:
                        break
                    feed(chunk)
                source.stdout.close()
                if source.wait() != 0 and not self._cancel.is_set():
                    detail = source.stderr.read().decode("utf-8", "replace").strip()[-200:]
                    raise RuntimeError(f"cdparanoia a échoué sur la piste {track['number']} {detail}")
                source.stderr.close()
        except InterruptedError:
            pass
        finally:
            sink.close()
            if encoder:
                code = encoder.wait()
                err = encoder.stderr.read().decode("utf-8", "replace").strip()
                encoder.stderr.close()
                if code != 0 and not self._cancel.is_set():
                    raise RuntimeError(f"encodeur {settings['format']} : {err[-200:]}")
        if written[0] < size and not self._cancel.is_set():
            raise RuntimeError(f"piste {track['number']} incomplète ({written[0]}/{size} octets)")
