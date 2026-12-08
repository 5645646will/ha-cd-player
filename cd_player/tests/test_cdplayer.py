"""Tests for CD streaming. Run: python3 -m unittest discover -s cd_player/tests"""

import http.client
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

# Put a fake cdparanoia first on PATH before the app imports.
BIN = tempfile.mkdtemp()
shutil.copy(os.path.join(HERE, "fake_cdparanoia"), os.path.join(BIN, "cdparanoia"))
os.environ["PATH"] = BIN + os.pathsep + os.environ["PATH"]
os.environ["OPTIONS_FILE"] = os.path.join(BIN, "missing.json")

import cdaudio  # noqa: E402
import main  # noqa: E402

SECTOR = cdaudio.SECTOR_BYTES


class ParsingTests(unittest.TestCase):
    def test_toc(self):
        out = subprocess.run(["cdparanoia", "-Q"], capture_output=True, text=True).stderr
        tracks = cdaudio.parse_cdparanoia_toc(out)
        self.assertEqual([t["sectors"] for t in tracks], [150, 225])
        self.assertEqual(tracks[1]["begin"], 150)

    def test_msf(self):
        self.assertEqual(cdaudio.msf(0), "0:00.00")
        self.assertEqual(cdaudio.msf(4500 + 75 * 5 + 3), "1:05.03")

    def test_range(self):
        self.assertIsNone(cdaudio.parse_range(None, 100))
        self.assertEqual(cdaudio.parse_range("bytes=10-", 100), (10, 99))
        self.assertEqual(cdaudio.parse_range("bytes=10-200", 100), (10, 99))
        self.assertEqual(cdaudio.parse_range("bytes=-20", 100), (80, 99))
        with self.assertRaises(ValueError):
            cdaudio.parse_range("bytes=100-", 100)

    def test_local_clients(self):
        for ip in ("127.0.0.1", "172.30.32.1", "192.168.1.20", "::ffff:10.0.0.2"):
            self.assertTrue(main.is_local_client(ip), ip)
        self.assertFalse(main.is_local_client("8.8.8.8"))


class StreamTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        main.read_disc_toc = lambda: {"disc_id": "abc123", "track_count": 2}
        main.forget_disc()
        with main._disc_lock:
            main._disc_cache["identity"] = None
        main.homeassistant.host_ip = lambda: "127.0.0.1"
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), main.StreamHandler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        main.current_disc()
        with main._disc_lock:
            main._disc_cache["identity"] = {"releases": [{
                "title": "Album Test", "artist": "Artiste",
                "tracks": [{"position": 1, "title": "Première"},
                           {"position": 2, "title": "Deuxième"}],
            }]}
        cls.url = f"http://127.0.0.1:{cls.port}/cd/track/2.wav?disc=abc123"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def get(self, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp, body

    def test_full_track_is_valid_wav(self):
        resp, body = self.get("/cd/track/2.wav?disc=abc123")
        self.assertEqual(resp.status, 200)
        self.assertEqual(int(resp.getheader("Content-Length")), len(body))
        header_len = len(body) - 225 * SECTOR
        self.assertEqual(body[header_len:header_len + 2], bytes([2, 0]))
        self.assertEqual(body[-2:], bytes([2, 224]))

    def test_range_seeks_inside_track(self):
        resp, full = self.get("/cd/track/2.wav")
        header_len = len(full) - 225 * SECTOR
        start = header_len + 100 * SECTOR + 7
        resp, body = self.get("/cd/track/2.wav", {"Range": f"bytes={start}-{start + 99}"})
        self.assertEqual(resp.status, 206)
        self.assertEqual(body, full[start:start + 100])
        self.assertEqual(body[:2], bytes([100, 2]))  # sector 100 of track 2

    def test_wrong_disc_is_404(self):
        resp, _ = self.get("/cd/track/1.wav?disc=other")
        self.assertEqual(resp.status, 404)

    def test_playlist(self):
        resp, body = self.get("/cd/playlist.m3u")
        text = body.decode()
        self.assertIn("#EXTINF:3,Artiste - Deuxième", text)
        self.assertIn("/cd/track/1.wav?disc=abc123", text)

    @unittest.skipUnless(shutil.which("ffprobe"), "ffprobe not installed")
    def test_ffprobe_reads_tags_and_duration(self):
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration:format_tags=title,artist,album",
             "-of", "default=nw=1", self.url],
            capture_output=True, text=True, timeout=20,
        ).stdout
        self.assertIn("duration=3.000000", out)
        self.assertIn("title=Deuxième", out)
        self.assertIn("artist=Artiste", out)
        self.assertIn("album=Album Test", out)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_ffmpeg_seek(self):
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", "1.5", "-i", self.url,
             "-f", "s16le", "-"],
            capture_output=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertAlmostEqual(len(result.stdout) / (44100 * 4), 1.5, places=2)


class TakeoverTests(unittest.TestCase):
    def test_new_stream_stops_previous(self):
        reader = cdaudio.DriveReader("/dev/null")
        first_started = threading.Event()
        results = {}

        def slow_write(chunk):
            first_started.set()
            threading.Event().wait(0.05)

        def first():
            results["first"] = reader.stream(2, 0, 225 * SECTOR, slow_write)

        thread = threading.Thread(target=first)
        thread.start()
        first_started.wait(5)
        results["second"] = reader.stream(1, 0, 150 * SECTOR, lambda c: None)
        thread.join(5)
        self.assertEqual(results["second"], 150 * SECTOR)
        self.assertLess(results["first"], 225 * SECTOR)
        self.assertFalse(reader.busy)


class PlayDiscTests(unittest.TestCase):
    def test_play_from_track_sends_urls(self):
        calls = []
        main.read_disc_toc = lambda: {"disc_id": "abc123", "track_count": 2}
        main.homeassistant.host_ip = lambda: "192.168.1.5"
        main.homeassistant.play_on_music_assistant = lambda p, u: calls.append((p, u))
        main.identify_with_musicbrainz = lambda: {"releases": []}
        main.OPTIONS["music_assistant_player"] = "media_player.salon"
        result = main.play_disc(first_track=2)
        self.assertEqual(result["tracks"], 1)
        self.assertEqual(calls, [("media_player.salon",
                                  ["http://192.168.1.5:8098/cd/track/2.wav?disc=abc123"])])

    def test_play_without_player_fails(self):
        main.OPTIONS["music_assistant_player"] = ""
        with self.assertRaises(RuntimeError):
            main.play_disc()


if __name__ == "__main__":
    unittest.main()
