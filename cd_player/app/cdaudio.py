"""Read audio tracks from the CD drive and serve them as seekable WAV streams.

Audio CD data is 44.1 kHz, 16-bit, stereo PCM in 2352-byte sectors, so the
exact size of every track is known from the table of contents. That lets us
send a WAV header with the real length, a Content-Length, and answer HTTP
Range requests by starting cdparanoia at the matching sector. Music Assistant
(through ffmpeg) can then seek inside a track.
"""

import re
import struct
import subprocess
import threading

SECTOR_BYTES = 2352
SECTORS_PER_SECOND = 75
SAMPLE_RATE = 44100
CHANNELS = 2
BITS_PER_SAMPLE = 16
CHUNK_SIZE = SECTOR_BYTES * 16

# "  3.    16503 [03:40.03]    33006 [07:20.06]    no   no  2"
_TOC_LINE = re.compile(r"^\s*(\d+)\.\s+(\d+)\s+\[[^\]]*\]\s+(\d+)\s+\[")


def parse_cdparanoia_toc(output):
    """Parse `cdparanoia -Q` output (audio tracks only) into track dicts."""
    tracks = []
    for line in output.splitlines():
        match = _TOC_LINE.match(line)
        if match:
            number, length, begin = (int(group) for group in match.groups())
            tracks.append({
                "number": number,
                "sectors": length,
                "begin": begin,
                "duration_s": round(length / SECTORS_PER_SECOND, 2),
            })
    if not tracks:
        raise RuntimeError("Aucune piste audio trouvée dans la TOC cdparanoia.")
    return tracks


def read_tracks(device):
    """Return the audio tracks of the inserted disc with sector-exact lengths."""
    try:
        completed = subprocess.run(
            ["cdparanoia", "-d", device, "-Q"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except FileNotFoundError:
        raise RuntimeError("La commande cdparanoia n'est pas installée.")
    except subprocess.TimeoutExpired:
        raise RuntimeError("Délai dépassé pendant la lecture de la TOC.")
    # cdparanoia prints the table on stderr.
    output = (completed.stderr or "") + (completed.stdout or "")
    if completed.returncode != 0:
        raise RuntimeError(f"Impossible de lire la TOC : {output.strip()[-300:]}")
    return parse_cdparanoia_toc(output)


def _info_chunk(tags):
    """Build a RIFF LIST/INFO chunk; ffprobe exposes these as title/artist/album."""
    fields = []
    for key, value in tags.items():
        if not value:
            continue
        data = str(value).encode("utf-8") + b"\x00"
        if len(data) % 2:
            data += b"\x00"
        fields.append(key.encode("ascii") + struct.pack("<I", len(data)) + data)
    if not fields:
        return b""
    body = b"INFO" + b"".join(fields)
    return b"LIST" + struct.pack("<I", len(body)) + body


def wav_header(data_bytes, title=None, artist=None, album=None, track=None):
    """Return a WAV header for `data_bytes` bytes of CD PCM, with tags."""
    byte_rate = SAMPLE_RATE * CHANNELS * BITS_PER_SAMPLE // 8
    block_align = CHANNELS * BITS_PER_SAMPLE // 8
    fmt = b"fmt " + struct.pack(
        "<IHHIIHH", 16, 1, CHANNELS, SAMPLE_RATE, byte_rate, block_align,
        BITS_PER_SAMPLE,
    )
    info = _info_chunk({
        "INAM": title,
        "IART": artist,
        "IPRD": album,
        "ITRK": track,
    })
    data = b"data" + struct.pack("<I", data_bytes)
    riff_size = 4 + len(fmt) + len(info) + len(data) + data_bytes
    return b"RIFF" + struct.pack("<I", riff_size) + b"WAVE" + fmt + info + data


def msf(sectors):
    """Format a sector count as cdparanoia's m:ss.ff offset notation."""
    seconds, frames = divmod(sectors, SECTORS_PER_SECOND)
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}:{seconds:02d}.{frames:02d}"


def parse_range(header, total):
    """Parse a single `bytes=a-b` Range header. Returns (start, end) or None.

    Raises ValueError when the range cannot be satisfied.
    """
    if not header:
        return None
    match = re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*", header)
    if not match or (not match.group(1) and not match.group(2)):
        return None  # Unsupported (e.g. multi-range): serve the whole file.
    first, last = match.groups()
    if first:
        start = int(first)
        end = int(last) if last else total - 1
    else:  # suffix range: last N bytes
        start = max(total - int(last), 0)
        end = total - 1
    end = min(end, total - 1)
    if start > end or start >= total:
        raise ValueError("unsatisfiable range")
    return start, end


class DriveReader:
    """Serialises access to the drive: one cdparanoia process at a time.

    A new stream request stops the previous one. Players often open a second
    connection to seek, and the drive can only read one place at a time.
    """

    def __init__(self, device, paranoia=False):
        self.device = device
        self.paranoia = paranoia
        self._lock = threading.Lock()
        self._process = None
        self._generation = 0

    @property
    def busy(self):
        process = self._process
        return process is not None and process.poll() is None

    def stop(self):
        with self._lock:
            self._generation += 1
            self._stop_locked()

    def _stop_locked(self):
        process, self._process = self._process, None
        if process:
            # The thread streaming from it closes the pipe when it sees EOF.
            _end(process, close_pipe=False)

    def command(self, track_number, start_sector):
        span = f"{track_number}[{msf(start_sector)}]-{track_number}"
        cmd = ["cdparanoia", "-d", self.device, "-q", "-r"]
        if not self.paranoia:
            # Real-time playback: skip the slow verification passes.
            # GUESS: -Z keeps up on scratched discs better than full paranoia.
            cmd.append("-Z")
        cmd += [span, "-"]
        return cmd

    def stream(self, track_number, start_sector, byte_count, write):
        """Read `byte_count` PCM bytes from a track and pass them to `write`.

        Returns the number of bytes written. Stops early if another stream
        takes over the drive or the client goes away.
        """
        with self._lock:
            self._generation += 1
            generation = self._generation
            self._stop_locked()
            process = subprocess.Popen(
                self.command(track_number, start_sector),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            self._process = process

        sent = 0
        try:
            while sent < byte_count and generation == self._generation:
                chunk = process.stdout.read(min(CHUNK_SIZE, byte_count - sent))
                if not chunk:
                    break
                write(chunk)
                sent += len(chunk)
        finally:
            with self._lock:
                if self._process is process:
                    self._process = None
            _end(process)
        return sent


def _end(process, close_pipe=True):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    if close_pipe and process.stdout:
        process.stdout.close()
