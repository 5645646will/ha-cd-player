"""Read the whole disc ahead of playback into a temporary cache.

As soon as a disc is known, one cdparanoia process reads the audio
continuously from the first missing sector to the end of the disc, splitting
the raw PCM into one file per track. Streams are served from those files and
wait for data only when they get ahead of the drive.

This is what a hi-fi player does: the drive reads in one go instead of
starting a new process, re-initialising the drive and seeking for every
request. Seeking inside cached audio is free, and several players or
probes can read at once without stopping each other.

When a stream needs a track the reader hasn't reached, the reader jumps
there, then fills the gaps it left once it reaches the end of the disc.
"""

import os
import shutil
import subprocess
import threading
import time

from cdaudio import SECTOR_BYTES, msf

CHUNK = SECTOR_BYTES * 32  # ~75 KB, ~0.4 s of audio


class TrackState:
    def __init__(self, number, sectors, path):
        self.number = number
        self.size = sectors * SECTOR_BYTES
        self.path = path
        self.done = 0  # bytes written, always from the start of the track

    @property
    def complete(self):
        return self.done >= self.size


class DiscCache:
    def __init__(self, device, root="/tmp/cd-cache", paranoia=False):
        self.device = device
        self.root = root
        self.paranoia = paranoia
        self._cond = threading.Condition()
        self._disc_id = None
        self._tracks = []
        self._thread = None
        self._process = None
        self._priority = None
        self._stopped = True
        self._reading = None  # track number being read now
        self.error = None
        # "disc": the whole disc in one pass from insertion.
        # "track": only the tracks being played, and the one after each.
        self.scope = "disc"
        self._wanted = set()
        # True while a secure rip owns the drive and fills the cache itself.
        self._external = False

    # ---- lifecycle -------------------------------------------------------

    @property
    def disc_id(self):
        return self._disc_id

    @property
    def busy(self):
        thread = self._thread
        return thread is not None and thread.is_alive()

    def has_room(self, tracks):
        need = sum(t["sectors"] for t in tracks) * SECTOR_BYTES + 200 * 1024 * 1024
        os.makedirs(self.root, exist_ok=True)
        return shutil.disk_usage(self.root).free >= need

    def start(self, disc_id, tracks):
        """Start caching `tracks` (dicts with number and sectors) of a disc."""
        with self._cond:
            if self._disc_id == disc_id and not self._stopped:
                return
        self.clear()
        folder = os.path.join(self.root, "disc")
        os.makedirs(folder, exist_ok=True)
        states = []
        for track in tracks:
            path = os.path.join(folder, f"{track['number']:02d}.pcm")
            open(path, "wb").close()
            states.append(TrackState(track["number"], track["sectors"], path))
        with self._cond:
            self._disc_id = disc_id
            self._tracks = states
            self._stopped = False
            self._priority = None
            self._wanted = set()
            self.error = None
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    # ---- filled by a secure rip ---------------------------------------------

    def start_external(self, disc_id, tracks):
        """A secure rip takes the drive: stop reading, keep what is cached,
        and let the rip fill the cache (put) so playback goes on."""
        with self._cond:
            same = self._disc_id == disc_id and self._tracks
        if same:
            with self._cond:
                self._stopped = True
                self._kill_locked()
                thread = self._thread
                self._cond.notify_all()
            if thread and thread is not threading.current_thread():
                thread.join(timeout=10)
        else:
            self.clear()
            folder = os.path.join(self.root, "disc")
            os.makedirs(folder, exist_ok=True)
            states = []
            for track in tracks:
                path = os.path.join(folder, f"{track['number']:02d}.pcm")
                open(path, "wb").close()
                states.append(TrackState(track["number"], track["sectors"], path))
            with self._cond:
                self._disc_id = disc_id
                self._tracks = states
        with self._cond:
            self._thread = None
            self._reading = None
            self._external = True
            self.error = None
            self._cond.notify_all()

    def is_complete(self, number):
        with self._cond:
            return any(t.number == number and t.complete for t in self._tracks)

    @property
    def external(self):
        return self._external

    def put(self, number, offset, data):
        """PCM read by the rip for track `number`, at byte `offset`."""
        with self._cond:
            track = next((t for t in self._tracks if t.number == number), None)
            if track is None or offset > track.done or not self._external:
                return
        with open(track.path, "r+b") as handle:
            handle.seek(offset)
            handle.write(data[:max(0, track.size - offset)])
        with self._cond:
            track.done = max(track.done, min(offset + len(data), track.size))
            self._reading = number
            self._cond.notify_all()

    def end_external(self, resume):
        """The rip is over: go back to reading the drive if `resume`."""
        with self._cond:
            if not self._external:
                return
            self._external = False
            self._reading = None
            self._cond.notify_all()
            if resume and self._tracks and not all(t.complete for t in self._tracks):
                self._stopped = False
                self._priority = None
                self._thread = threading.Thread(target=self._run, daemon=True)
                self._thread.start()

    def clear(self):
        """Stop reading and delete the cached audio."""
        with self._cond:
            self._stopped = True
            self._kill_locked()
            thread = self._thread
            self._cond.notify_all()
        if thread and thread is not threading.current_thread():
            thread.join(timeout=10)
        with self._cond:
            self._thread = None
            self._disc_id = None
            self._tracks = []
            self._external = False
        shutil.rmtree(os.path.join(self.root, "disc"), ignore_errors=True)

    def status(self):
        with self._cond:
            total = sum(t.size for t in self._tracks)
            done = sum(min(t.done, t.size) for t in self._tracks)
            return {
                "disc_id": self._disc_id,
                "reading_track": self._reading if (self.busy or self._external) else None,
                "filled_by_rip": self._external,
                "cached_bytes": done,
                "total_bytes": total,
                "complete": bool(self._tracks) and done >= total,
                "tracks_cached": [t.number for t in self._tracks if t.complete],
                "error": self.error,
            }

    # ---- reading from the drive -----------------------------------------

    def _kill_locked(self):
        process = self._process
        if process and process.poll() is None:
            process.terminate()

    def _command(self, number, start_sector, last_number):
        cmd = ["cdparanoia", "-d", self.device, "-q", "-r"]
        if not self.paranoia:
            cmd.append("-Z")
        cmd += [f"{number}[{msf(start_sector)}]-{last_number}", "-"]
        return cmd

    def set_scope(self, scope):
        with self._cond:
            self.scope = "track" if scope == "track" else "disc"
            self._cond.notify_all()

    @property
    def reading(self):
        """True while the drive is being read for the cache."""
        return (self.busy or self._external) and self._reading is not None

    def _want(self, number):
        """Track mode: cache this track and the next one."""
        self._wanted.update({number, number + 1})

    def _is_wanted(self, track):
        return self.scope != "track" or track.number in self._wanted

    def _next_index(self):
        """Index of the track to read next: the priority one, else the first gap."""
        if self._priority is not None:
            for i, track in enumerate(self._tracks):
                if track.number == self._priority and not track.complete:
                    return i
            self._priority = None
        for i, track in enumerate(self._tracks):
            if not track.complete and self._is_wanted(track):
                return i
        return None

    def _run(self):
        failures = 0
        while True:
            with self._cond:
                if self._stopped:
                    return
                index = self._next_index()
                if index is None:
                    self._reading = None
                    self._cond.notify_all()
                    if self.scope == "track" and not all(t.complete for t in self._tracks):
                        self._cond.wait(1)  # Idle until a track is played.
                        continue
                    return
                track = self._tracks[index]
                # Restart on a sector boundary.
                track.done -= track.done % SECTOR_BYTES
                priority_at_start = self._priority
                process = subprocess.Popen(
                    self._command(track.number, track.done // SECTOR_BYTES,
                                  self._tracks[-1].number),
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                )
                self._process = process
                self._reading = track.number
            progressed = self._pump(process, index, priority_at_start)
            process.stdout.close()
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            with self._cond:
                self._process = None
                if self._stopped:
                    return
                if progressed:
                    failures = 0
                else:
                    failures += 1
                    if failures >= 3:
                        self.error = "Lecture du CD impossible (cdparanoia s'arrête)."
                        print(f"[CD Player] Read-ahead stopped: {self.error}", flush=True)
                        self._reading = None
                        self._cond.notify_all()
                        return
            if not progressed:
                time.sleep(1)

    def _pump(self, process, index, priority_at_start):
        """Copy cdparanoia output into the track files. True if data came."""
        progressed = False
        handle = open(self._tracks[index].path, "r+b")
        try:
            handle.seek(self._tracks[index].done)
            while True:
                chunk = process.stdout.read(CHUNK)
                if not chunk:
                    return progressed
                progressed = True
                while chunk:
                    track = self._tracks[index]
                    take = min(len(chunk), track.size - track.done)
                    handle.write(chunk[:take])
                    handle.flush()
                    chunk = chunk[take:]
                    with self._cond:
                        track.done += take
                        self._cond.notify_all()
                        if self._stopped or self._priority != priority_at_start:
                            return progressed  # Jump to another track.
                    if track.complete:
                        index += 1
                        if (index >= len(self._tracks) or self._tracks[index].done
                                or not self._is_wanted(self._tracks[index])):
                            # End of disc, next track read already or not wanted.
                            return progressed
                        handle.close()
                        handle = open(self._tracks[index].path, "r+b")
                        with self._cond:
                            self._reading = self._tracks[index].number
        finally:
            handle.close()

    # ---- serving streams --------------------------------------------------

    def read(self, number, offset, length, write, timeout=60):
        """Write `length` PCM bytes of track `number` from `offset`.

        Blocks while the drive catches up. Returns the bytes written.
        """
        with self._cond:
            track = next((t for t in self._tracks if t.number == number), None)
            disc_id = self._disc_id
            self._want(number)
            self._cond.notify_all()
        if track is None:
            raise RuntimeError("Piste absente du cache.")
        end = min(offset + length, track.size)
        sent = 0
        with open(track.path, "rb") as handle:
            while offset < end:
                with self._cond:
                    waited = 0.0
                    while (track.done <= offset and self._disc_id == disc_id
                           and (self._external or (self.busy and not self._stopped))):
                        if number not in self._wanted or number + 1 not in self._wanted:
                            self._want(number)
                            self._cond.notify_all()
                        if self._reading != number and self._priority != number:
                            self._priority = number
                            self._kill_locked()  # The reader jumps here.
                        if waited >= timeout:
                            raise RuntimeError("Le lecteur CD ne répond plus.")
                        self._cond.wait(0.5)
                        waited += 0.5
                    if self._disc_id != disc_id or (self._stopped and not self._external):
                        return sent
                    available = min(track.done, end)
                if available <= offset:
                    return sent  # Reader stopped before reaching this point.
                handle.seek(offset)
                data = handle.read(min(available - offset, CHUNK))
                if not data:
                    return sent
                write(data)
                offset += len(data)
                sent += len(data)
        return sent
