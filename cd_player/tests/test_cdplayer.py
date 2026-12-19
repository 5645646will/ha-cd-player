"""Tests for CD streaming and the Subsonic API.

Run: python3 -m unittest discover -s cd_player/tests
The client test also runs if py-opensonic (the library Music Assistant's
Subsonic provider uses) is installed: pip install py-opensonic
"""

import hashlib
import http.client
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

# Put a fake cdparanoia first on PATH before the app imports.
BIN = tempfile.mkdtemp()
shutil.copy(os.path.join(HERE, "fake_cdparanoia"), os.path.join(BIN, "cdparanoia"))
os.environ["PATH"] = BIN + os.pathsep + os.environ["PATH"]
os.environ["OPTIONS_FILE"] = os.path.join(BIN, "missing.json")
os.environ["DISC_STORE"] = os.path.join(BIN, "discs")
os.environ["READ_AHEAD_DIR"] = os.path.join(BIN, "cache")
os.environ["MEDIA_ROOT"] = os.path.join(BIN, "media")

import cdaudio  # noqa: E402
import discstore  # noqa: E402
import main  # noqa: E402
import readahead  # noqa: E402
import ripper  # noqa: E402

REAL_IDENTIFY = main.identify_with_musicbrainz
import subsonic  # noqa: E402

try:
    import libopensonic
except ImportError:
    libopensonic = None

SECTOR = cdaudio.SECTOR_BYTES
DISC = "abc-123_"
IDENTITY = {"identified": True, "releases": [{
    "id": "rel-1", "title": "Album Test", "artist": "Artiste", "date": "1999-05-01",
    "tracks": [{"position": 1, "title": "Première"},
               {"position": 2, "title": "Deuxième"}],
}]}


FAKE_TOC = {"disc_id": DISC, "track_count": 2, "first_track": 1, "last_track": 2,
            "offsets": [150, 300], "leadout": 525, "toc": "1 2 525 150 300"}


def install_fake_disc():
    main.read_disc_toc = lambda: dict(FAKE_TOC)
    main.identify_with_musicbrainz = lambda: IDENTITY
    main.forget_disc()
    main.current_disc()


class ParsingTests(unittest.TestCase):
    def test_tracks_from_toc(self):
        tracks = main.tracks_from_toc(FAKE_TOC)
        self.assertEqual([t["sectors"] for t in tracks], [150, 225])
        self.assertEqual([t["number"] for t in tracks], [1, 2])
        self.assertEqual(tracks[1]["begin"], 150)
        self.assertEqual(tracks[1]["duration_s"], 3.0)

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

    def test_track_id(self):
        self.assertEqual(subsonic.parse_track_id("tr-abc-123_-7"), ("abc-123_", 7))
        self.assertIsNone(subsonic.parse_track_id("al-abc"))
        self.assertEqual(subsonic.parse_track_id("tr-abc-123_~0f1e2d3c-7"), ("abc-123_", 7))
        self.assertEqual(subsonic.disc_of("al-abc-1~0f1e2d3c"), "al-abc-1")

    def test_auth(self):
        self.assertTrue(subsonic.check_auth({}, "", ""))
        token = hashlib.md5(b"secretSALT").hexdigest()
        self.assertTrue(subsonic.check_auth({"u": "ma", "t": token, "s": "SALT"}, "ma", "secret"))
        self.assertFalse(subsonic.check_auth({"u": "ma", "t": token, "s": "X"}, "ma", "secret"))
        self.assertTrue(subsonic.check_auth({"u": "ma", "p": "enc:736563726574"}, "ma", "secret"))
        self.assertFalse(subsonic.check_auth({"u": "other", "p": "secret"}, "ma", "secret"))


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        install_fake_disc()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), main.SubsonicHandler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp, data

    def api(self, name, **params):
        import json
        params.update(u="ma", p="x", v="1.16.1", c="test", f="json")
        resp, data = self.request("GET", f"/rest/{name}.view?" + urllib.parse.urlencode(params))
        self.assertEqual(resp.status, 200)
        return json.loads(data)["subsonic-response"]


class SubsonicApiTests(ServerTest):
    def test_album_lists_tracks_with_titles(self):
        album_id = self.api("getAlbumList2", type="newest")["albumList2"]["album"][0]["id"]
        self.assertTrue(album_id.startswith(f"al-{DISC}~"))
        album = self.api("getAlbum", id=album_id)["album"]
        self.assertEqual(album["name"], "Album Test")
        self.assertEqual(album["year"], 1999)
        self.assertEqual([s["title"] for s in album["song"]], ["Première", "Deuxième"])
        self.assertEqual(album["song"][1]["duration"], 3)

    def test_empty_search_returns_everything(self):
        result = self.api("search3", query='""', songCount=500)["searchResult3"]
        self.assertEqual(len(result["song"]), 2)
        self.assertEqual(len(result["album"]), 1)
        result = self.api("search3", query="", songCount=500, songOffset=2)["searchResult3"]
        self.assertEqual(result["song"], [])

    def test_unknown_method_is_not_found(self):
        response = self.api("createShare")
        self.assertEqual(response["status"], "failed")
        self.assertEqual(response["error"]["code"], 70)

    def test_no_disc_gives_empty_library(self):
        saved = main.read_disc_toc
        def no_disc():
            raise RuntimeError("no disc")
        main.read_disc_toc = no_disc
        main.forget_disc()
        try:
            self.assertEqual(self.api("getArtists")["artists"]["index"], [])
            self.assertEqual(self.api("getAlbumList2", type="newest")["albumList2"]["album"], [])
        finally:
            main.read_disc_toc = saved
            install_fake_disc()

    def test_post_form_and_password(self):
        main.OPTIONS["subsonic_password"] = "secret"
        try:
            body = urllib.parse.urlencode({"u": "ma", "p": "wrong", "f": "json"})
            headers = {"Content-Type": "application/x-www-form-urlencoded"}
            _, data = self.request("POST", "/rest/ping.view", body, headers)
            self.assertIn(b'"code": 40', data)
            body = urllib.parse.urlencode({"u": "ma", "p": "secret", "f": "json"})
            _, data = self.request("POST", "/rest/ping.view", body, headers)
            self.assertIn(b'"status": "ok"', data)
        finally:
            main.OPTIONS["subsonic_password"] = ""


class StreamTests(ServerTest):
    def stream_path(self, number=2):
        return f"/rest/stream.view?id=tr-{DISC}-{number}&u=ma&p=x"

    def test_full_track_is_valid_wav(self):
        resp, body = self.request("GET", self.stream_path())
        self.assertEqual(resp.status, 200)
        self.assertEqual(int(resp.getheader("Content-Length")), len(body))
        header_len = len(body) - 225 * SECTOR
        self.assertEqual(body[header_len:header_len + 2], bytes([2, 0]))
        self.assertEqual(body[-2:], bytes([2, 224]))

    def test_range_seeks_inside_track(self):
        _, full = self.request("GET", self.stream_path())
        header_len = len(full) - 225 * SECTOR
        start = header_len + 100 * SECTOR + 7
        resp, body = self.request("GET", self.stream_path(),
                                  headers={"Range": f"bytes={start}-{start + 99}"})
        self.assertEqual(resp.status, 206)
        self.assertEqual(body, full[start:start + 100])
        self.assertEqual(body[:2], bytes([100, 2]))  # sector 100 of track 2

    def test_old_disc_is_404(self):
        resp, _ = self.request("GET", "/rest/stream.view?id=tr-other-1")
        self.assertEqual(resp.status, 404)

    @unittest.skipUnless(shutil.which("ffprobe"), "ffprobe not installed")
    def test_ffprobe_reads_tags_and_duration(self):
        url = f"http://127.0.0.1:{self.port}{self.stream_path()}"
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration:format_tags=title,artist,album",
             "-of", "default=nw=1", url],
            capture_output=True, text=True, timeout=20,
        ).stdout
        self.assertIn("duration=3.000000", out)
        self.assertIn("title=Deuxième", out)
        self.assertIn("album=Album Test", out)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_ffmpeg_seek(self):
        url = f"http://127.0.0.1:{self.port}{self.stream_path()}"
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", "1.5", "-i", url, "-f", "s16le", "-"],
            capture_output=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertAlmostEqual(len(result.stdout) / (44100 * 4), 1.5, places=2)


class DirectStreamTests(StreamTests):
    """Same checks with read-ahead turned off (one cdparanoia per request)."""

    @classmethod
    def setUpClass(cls):
        main.OPTIONS["read_ahead"] = False
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        main.OPTIONS["read_ahead"] = True
        install_fake_disc()


class ReadAheadTests(unittest.TestCase):
    def make_cache(self):
        root = tempfile.mkdtemp()
        cache = readahead.DiscCache("/dev/null", root=root)
        self.addCleanup(shutil.rmtree, root, True)
        self.addCleanup(cache.clear)
        return cache

    def collect(self, cache, number, offset, length):
        out = bytearray()
        cache.read(number, offset, length, out.extend, timeout=10)
        return bytes(out)

    def test_whole_disc_is_cached_in_one_pass(self):
        cache = self.make_cache()
        cache.start("d", main.tracks_from_toc(FAKE_TOC))
        data = self.collect(cache, 2, 0, 225 * SECTOR)
        self.assertEqual(len(data), 225 * SECTOR)
        self.assertEqual(data[-2:], bytes([2, 224]))
        cache._thread.join(5)
        self.assertTrue(cache.status()["complete"])

    def test_track_mode_reads_only_what_is_played(self):
        cache = self.make_cache()
        cache.set_scope("track")
        tracks = main.tracks_from_toc(FAKE_TOC)
        cache.start("d", tracks)
        time.sleep(0.5)
        self.assertEqual(cache.status()["cached_bytes"], 0)  # Nothing read yet.
        data = self.collect(cache, 1, 0, 150 * SECTOR)
        self.assertEqual(data[-2:], bytes([1, 149]))
        for _ in range(50):  # The next track follows.
            if cache.is_complete(2):
                break
            time.sleep(0.1)
        self.assertTrue(cache.is_complete(2))

    def test_jumps_to_requested_track_then_fills_gaps(self):
        os.environ["FAKE_CDPARANOIA_DELAY"] = "0.01"
        self.addCleanup(os.environ.pop, "FAKE_CDPARANOIA_DELAY")
        cache = self.make_cache()
        cache.start("d", main.tracks_from_toc(FAKE_TOC))
        # Track 2 is wanted while track 1 is still being read (1.5 s).
        data = self.collect(cache, 2, 50 * SECTOR, 10 * SECTOR)
        self.assertEqual(data[:2], bytes([2, 50]))
        self.assertLess(cache._tracks[0].done, 150 * SECTOR)
        cache._thread.join(15)
        status = cache.status()
        self.assertTrue(status["complete"], status)
        self.assertEqual(self.collect(cache, 1, 149 * SECTOR, 2)[:2], bytes([1, 149]))

    def test_clear_removes_audio(self):
        cache = self.make_cache()
        cache.start("d", main.tracks_from_toc(FAKE_TOC))
        cache._thread.join(5)
        cache.clear()
        self.assertFalse(os.path.exists(os.path.join(cache.root, "disc")))


COVER = (b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
         b"\xff\xdb\x00C\x00" + bytes([8] * 64) +
         b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00"
         b"\xff\xc4\x00\x14\x00\x01" + bytes(15) + b"\x00"
         b"\xff\xc4\x00\x14\x10\x01" + bytes(15) + b"\x00"
         b"\xff\xda\x00\x08\x01\x01\x00\x00?\x00\xd2\xcf \xff\xd9")


class RipperTests(unittest.TestCase):
    def rip(self, fmt, mode="secure", cache=None, **extra):
        install_fake_disc()
        disc = main.disc_with_identity()
        settings = dict(main.rip_settings(), format=fmt, mode=mode, **extra)
        rp = ripper.Ripper("/dev/null")
        rp.start(disc, main.album_metadata(disc), lambda n: main.track_metadata(disc, n),
                 ("image/jpeg", COVER), settings, cache=cache)
        rp._thread.join(60)
        self.addCleanup(shutil.rmtree, os.environ["MEDIA_ROOT"], True)
        return rp

    def probe(self, path):
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration:format_tags=title,artist,album,track:stream_tags=title,artist,album",
             "-of", "default=nw=1", path], capture_output=True, text=True).stdout.lower()
        return out

    def check_album(self, rp, ext):
        self.assertEqual(rp.status["state"], "done", rp.status)
        folder = rp.status["folder"]
        self.assertTrue(folder.endswith(os.path.join("Artiste", "Album Test (1999)")), folder)
        files = sorted(os.listdir(folder))
        self.assertEqual(files, ["01 - Première." + ext, "02 - Deuxième." + ext, "cover.jpg"])
        return os.path.join(folder, "02 - Deuxième." + ext)

    @unittest.skipUnless(shutil.which("flac") and shutil.which("ffprobe"), "flac/ffprobe missing")
    def test_flac_secure_with_tags(self):
        path = self.check_album(self.rip("flac"), "flac")
        out = self.probe(path)
        self.assertIn("duration=3.000000", out)
        self.assertIn("title=deuxième", out)
        self.assertIn("album=album test", out)
        # Lossless: decoded audio equals what the drive gave.
        pcm = subprocess.run(["flac", "-d", "-c", "--force-raw-format", "--endian=little",
                              "--sign=signed", path], capture_output=True).stdout
        self.assertEqual(pcm[:2], bytes([2, 0]))
        self.assertEqual(len(pcm), 225 * SECTOR)

    def test_playback_goes_on_during_secure_rip(self):
        install_fake_disc()
        disc = main.disc_with_identity()
        cache = readahead.DiscCache("/dev/null", root=tempfile.mkdtemp())
        cache.start_external(disc["disc_id"], disc["tracks"])
        rp = ripper.Ripper("/dev/null")
        os.environ["FAKE_CDPARANOIA_DELAY"] = "0.004"
        try:
            rp.start(disc, main.album_metadata(disc), lambda n: main.track_metadata(disc, n),
                     None, dict(main.rip_settings(), format="wav", mode="secure"),
                     tee=cache.put)
            rp.prioritize(2)
            got = bytearray()
            cache.read(2, 0, 225 * SECTOR, got.extend, timeout=30)
            rp._thread.join(60)
        finally:
            os.environ.pop("FAKE_CDPARANOIA_DELAY", None)
            self.addCleanup(shutil.rmtree, os.environ["MEDIA_ROOT"], True)
        self.assertEqual(rp.status["state"], "done", rp.status)
        self.assertEqual(len(got), 225 * SECTOR)
        self.assertEqual(bytes(got[SECTOR * 10:SECTOR * 10 + 2]), bytes([2, 10]))
        cache.end_external(resume=False)
        self.assertTrue(cache.is_complete(1) and cache.is_complete(2))
        cache.clear()

    @unittest.skipUnless(shutil.which("lame") and shutil.which("ffprobe"), "lame missing")
    def test_mp3(self):
        out = self.probe(self.check_album(self.rip("mp3", mp3_quality="192k"), "mp3"))
        self.assertIn("title=deuxième", out)
        self.assertIn("artist=artiste", out)

    @unittest.skipUnless(shutil.which("opusenc") and shutil.which("ffprobe"), "opusenc missing")
    def test_opus(self):
        out = self.probe(self.check_album(self.rip("opus"), "opus"))
        self.assertIn("title=deuxième", out)

    @unittest.skipUnless(shutil.which("ffprobe"), "ffprobe missing")
    def test_wav_fast_from_read_ahead_cache(self):
        install_fake_disc()
        main.CACHE.start(DISC, main.tracks_from_toc(FAKE_TOC))
        rp = self.rip("wav", mode="fast", cache=main.CACHE)
        self.assertFalse(rp.status["uses_drive"])
        out = self.probe(self.check_album(rp, "wav"))
        self.assertIn("duration=3.000000", out)

    def test_cancel_removes_partial_file(self):
        os.environ["FAKE_CDPARANOIA_DELAY"] = "0.01"
        self.addCleanup(os.environ.pop, "FAKE_CDPARANOIA_DELAY")
        install_fake_disc()
        disc = main.disc_with_identity()
        rp = ripper.Ripper("/dev/null")
        rp.start(disc, main.album_metadata(disc), lambda n: main.track_metadata(disc, n),
                 None, dict(main.rip_settings(), format="wav"))
        self.addCleanup(shutil.rmtree, os.environ["MEDIA_ROOT"], True)
        threading.Event().wait(0.5)
        rp.cancel()
        rp._thread.join(10)
        self.assertEqual(rp.status["state"], "cancelled")
        self.assertEqual(os.listdir(rp.status["folder"]), [])

    def test_folder_must_stay_in_media(self):
        root = os.path.realpath(os.environ["MEDIA_ROOT"])
        self.assertEqual(ripper.output_folder("/media/music"), os.path.join(root, "music"))
        self.assertEqual(ripper.output_folder("music/cd"), os.path.join(root, "music", "cd"))
        for bad in ("/etc", "/media/../etc", "../x"):
            with self.assertRaises(RuntimeError):
                ripper.output_folder(bad)

    def test_safe_names(self):
        self.assertEqual(ripper.safe_name('AC/DC: "Live"?', "x"), "AC_DC_ _Live__")
        self.assertEqual(ripper.safe_name("...", "x"), "x")


class DiscStoreTests(unittest.TestCase):
    def test_save_load_usage_purge(self):
        discstore.purge()
        discstore.save_identity("abc_-.", {"identified": True})
        discstore.save_cover("abc_-.", "image/jpeg", b"x" * 100)
        self.assertEqual(discstore.load_identity("abc_-.")["identified"], True)
        self.assertEqual(discstore.load_cover("abc_-."), ("image/jpeg", b"x" * 100))
        usage = discstore.usage()
        self.assertEqual(usage["discs"], 1)
        self.assertGreater(usage["bytes"], 100)
        discstore.purge()
        self.assertEqual(discstore.usage(), {"discs": 0, "bytes": 0})
        self.assertIsNone(discstore.load_identity("abc_-."))

    def test_rejects_path_tricks(self):
        with self.assertRaises(ValueError):
            discstore.save_identity("../x", {})

    def test_identify_uses_saved_result(self):
        discstore.purge()
        discstore.save_identity(DISC, dict(IDENTITY, selected="rel-1"))
        main._identify_cache.clear()
        called = []
        saved = main.musicbrainz_get
        main.musicbrainz_get = lambda url: called.append(url)
        try:
            result = REAL_IDENTIFY()
        finally:
            main.musicbrainz_get = saved
            install_fake_disc()
            discstore.purge()
        self.assertEqual(result["releases"][0]["title"], "Album Test")
        self.assertEqual(called, [])

    def test_identity_saved_before_0_7_is_asked_again(self):
        discstore.purge()
        discstore.save_identity(DISC, IDENTITY)  # No "selected": old format.
        main._identify_cache.clear()
        called = []
        saved = main.musicbrainz_get
        main.musicbrainz_get = lambda url: called.append(url)  # 404 -> None
        try:
            result = REAL_IDENTIFY()
        finally:
            main.musicbrainz_get = saved
            install_fake_disc()
            discstore.purge()
        self.assertEqual(len(called), 1)
        self.assertEqual(result["releases"][0]["title"], "Album Test")  # Kept.


class EditionChoiceTests(unittest.TestCase):
    def setUp(self):
        discstore.purge()
        main._identify_cache.clear()
        two = {"identified": True, "selected": "rel-1", "releases": [
            IDENTITY["releases"][0],
            {"id": "rel-2", "title": "Réédition", "artist": "Artiste",
             "tracks": [{"position": 1, "title": "Un"}, {"position": 2, "title": "Deux"}]},
        ]}
        main.identify_with_musicbrainz = lambda: dict(two)
        self.saved_sync = main.sync_music_assistant
        main.sync_music_assistant = lambda reason: None
        main.forget_disc()

    def tearDown(self):
        main.sync_music_assistant = self.saved_sync
        install_fake_disc()
        discstore.purge()

    def test_choice_is_used_and_saved(self):
        main.select_release("rel-2")
        disc = main.current_disc()
        self.assertEqual(main.track_metadata(disc, 2)["title"], "Deux")
        self.assertEqual(discstore.load_identity(DISC)["selected"], "rel-2")
        with self.assertRaises(RuntimeError):
            main.select_release("nope")

    def test_new_edition_gets_new_ids_for_music_assistant(self):
        # MA keeps an item it already has unless its id changes.
        before = main.audio_library(main.disc_with_identity())
        main.select_release("rel-2")
        after = main.audio_library(main.current_disc())
        self.assertNotEqual(before.album_id, after.album_id)
        self.assertNotEqual(before.track_id(1), after.track_id(1))
        self.assertEqual(after.album()["name"], "Réédition")
        self.assertEqual(main.disc_album_ids(DISC), [after.album_id])
        # A track queued before the change still plays this disc.
        self.assertEqual(subsonic.parse_track_id(before.track_id(2)), (DISC, 2))
        main.select_release("rel-1")
        self.assertEqual(main.audio_library(main.current_disc()).album_id, before.album_id)

    def test_manual_entry_wins_and_survives_refresh(self):
        main.save_manual_entry({"artist": "Moi", "album": "Maison", "tracks": ["A", "B"]})
        disc = main.current_disc()
        self.assertEqual(main.album_metadata(disc)["album"], "Maison")
        self.assertIsNone(main.album_metadata(disc)["release_id"])
        identity = main.refresh_identity()
        self.assertEqual(identity["selected"], "manual")
        self.assertEqual([r["id"] for r in identity["releases"]], ["manual", "rel-1", "rel-2"])


class HaStateTests(unittest.TestCase):
    def setUp(self):
        install_fake_disc()
        main.identify_cached()
        self.saved = (main.device_status, dict(main.SETTINGS))
        main.device_status = lambda: {"exists": True, "disc_present": True,
                                      "disc_id": DISC, "read_ahead": None}
        main.discstore.SETTINGS_FILE = os.path.join(BIN, "settings.json")

    def tearDown(self):
        main.device_status = self.saved[0]
        main.SETTINGS.clear()
        main.SETTINGS.update(self.saved[1])

    def test_state_from_memory(self):
        state = main.ha_state()
        self.assertEqual(state["disc_label"], "Prêt")
        self.assertEqual(state["album"], "Album Test")
        self.assertEqual(state["attributes"]["tracks"], ["Première", "Deuxième"])
        self.assertEqual(state["track_count"], 2)

    def test_settings_from_home_assistant_drive_the_rip(self):
        main.ha_action("rip_format", "opus")
        main.ha_action("rip_secure", False)
        self.assertEqual((main.rip_settings()["format"], main.rip_settings()["mode"]),
                         ("opus", "fast"))
        self.assertEqual(main.rip_settings({"format": "wav"})["format"], "wav")  # Page wins.
        self.assertEqual(main.ha_state()["rip_format"], "opus")


class DiscChangeTests(unittest.TestCase):
    def setUp(self):
        install_fake_disc()
        main.get_disc()
        self.saved = (main.read_drive_status, main.TOC_WAIT_SECONDS)
        main.TOC_WAIT_SECONDS = 0.1

    def tearDown(self):
        main.read_drive_status, main.TOC_WAIT_SECONDS = self.saved
        main._disc_cache = None
        install_fake_disc()

    def test_old_disc_is_forgotten_while_the_new_one_is_read(self):
        main._disc_cache = dict(FAKE_TOC)
        self.assertEqual(main.current_disc()["disc_id"], DISC)
        answers = iter([(main.CDS_DISC_OK, True)])
        main.read_drive_status = lambda: next(answers, (main.CDS_DISC_OK, False))

        def slow_read():
            time.sleep(0.5)
            return dict(FAKE_TOC, disc_id="new-disc")

        main.read_disc_toc = slow_read
        with self.assertRaises(main.DiscReading):
            main.get_disc()
        self.assertIsNone(main._state["disc_id"])  # Old cover/titles gone at once.
        with self.assertRaises(main.DiscReading):
            main.get_disc()  # Still reading: no waiting for the whole read.
        time.sleep(0.6)
        self.assertEqual(main.get_disc()["disc_id"], "new-disc")


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg missing")
class DataDiscStreamTests(ServerTest):
    def setUp(self):
        import datadisc
        sys.path.insert(0, HERE)
        from test_datadisc import make_iso, pycdlib
        if pycdlib is None:
            self.skipTest("pycdlib missing")
        self.folder = tempfile.mkdtemp()
        self.iso = make_iso(self.folder)
        self.saved = (main.DEVICE, main.read_disc_toc)
        main.DEVICE = self.iso
        main.read_disc_toc = lambda: datadisc.read_data_disc(self.iso)
        main.forget_disc()

    def tearDown(self):
        main.DEVICE, main.read_disc_toc = self.saved
        shutil.rmtree(self.folder, True)
        install_fake_disc()

    def test_files_are_served_as_they_are(self):
        albums = self.api("getAlbumList2", type="newest")["albumList2"]["album"]
        self.assertEqual([a["name"] for a in albums], ["Album"])
        songs = self.api("getAlbum", id=albums[0]["id"])["album"]["song"]
        with open(os.path.join(self.folder, "a.mp3"), "rb") as handle:
            original = handle.read()
        query = urllib.parse.urlencode(dict(u="ma", p="x", v="1.16.1", c="t", id=songs[0]["id"]))
        resp, data = self.request("GET", "/rest/stream.view?" + query)
        self.assertEqual((resp.status, resp.getheader("Content-Type")), (200, "audio/mpeg"))
        self.assertEqual(data, original)
        resp, data = self.request("GET", "/rest/stream.view?" + query,
                                  headers={"Range": "bytes=100-199"})
        self.assertEqual((resp.status, data), (206, original[100:200]))
        resp, data = self.request("GET", "/rest/getCoverArt.view?" + urllib.parse.urlencode(
            dict(u="ma", p="x", v="1.16.1", c="t", id=albums[0]["id"])))
        self.assertEqual(data, original)  # cover.jpg is a copy of a.mp3 in the test ISO


class EjectTests(unittest.TestCase):
    def test_refused_while_ripping(self):
        saved = ripper.Ripper.running
        ripper.Ripper.running = property(lambda self: True)
        try:
            with self.assertRaises(RuntimeError):
                main.eject_disc()
        finally:
            ripper.Ripper.running = saved


@unittest.skipUnless(libopensonic, "py-opensonic not installed")
class OpenSubsonicClientTests(ServerTest):
    """Drive the server with the client library Music Assistant uses."""

    def test_browse_and_stream(self):
        conn = libopensonic.Connection("http://127.0.0.1", "ma", "pw", port=self.port)
        self.assertTrue(conn.ping())
        self.assertTrue(conn.get_open_subsonic_extensions())
        artists = conn.get_artists()
        artist = artists.index[0].artist[0]
        self.assertEqual(artist.name, "Artiste")
        full_artist = conn.get_artist(artist.id)
        album = conn.get_album(full_artist.album[0].id)
        self.assertEqual(album.name, "Album Test")
        self.assertEqual(album.song[0].title, "Première")
        self.assertEqual(conn.get_song(album.song[1].id).track, 2)
        self.assertEqual(len(conn.get_album_list2("alphabeticalByName")), 1)
        result = conn.search3("", song_count=500)
        self.assertEqual(len(result.song), 2)
        self.assertEqual(conn.get_playlists(), [])
        # Optional calls must parse too (MA reported "value missing in Lyrics").
        self.assertEqual(conn.get_lyrics("Artiste", "Première").value, "")
        self.assertEqual(conn.get_lyrics_by_song_id(album.song[0].id), [])
        conn.get_play_queue()
        conn.get_bookmarks()
        conn.get_now_playing()
        conn.get_starred2()
        conn.get_artist_info2(artist.id)
        conn.get_album_info2(album.id)

    def test_stream_through_client(self):
        import asyncio
        conn = libopensonic.AsyncConnection("http://127.0.0.1", "ma", "pw", port=self.port)

        async def fetch():
            response = await conn.stream(f"tr-{DISC}-1")
            data = await response.read()
            await conn._sess.close()
            return response.status, data

        status, data = asyncio.run(fetch())
        self.assertEqual(status, 200)
        self.assertEqual(data[-2:], bytes([1, 149]))


class MusicAssistantSyncTests(unittest.TestCase):
    """sync_music_assistant against a fake Music Assistant /api endpoint."""

    def setUp(self):
        import json
        from http.server import BaseHTTPRequestHandler
        calls = self.calls = []

        class FakeMA(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.headers.get("Authorization"), body["command"], body["args"]))
                if body["command"] == "config/providers":
                    result = [{"domain": "opensubsonic", "instance_id": "opensubsonic--abc"},
                              {"domain": "spotify", "instance_id": "spotify--x"}]
                else:
                    result = None
                data = json.dumps(result).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeMA)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        main.OPTIONS["music_assistant_url"] = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        main.OPTIONS["music_assistant_token"] = ""
        main.OPTIONS["music_assistant_url"] = ""

    def test_sync_targets_the_subsonic_provider(self):
        main.OPTIONS["music_assistant_token"] = "tok"
        status = main.sync_music_assistant("test")
        self.assertTrue(status["ok"], status)
        self.assertEqual(self.calls[0], ("Bearer tok", "config/providers",
                                         {"provider_domain": "opensubsonic"}))
        self.assertEqual(self.calls[1][1:], ("music/sync", {"providers": ["opensubsonic--abc"]}))

    def test_no_token_means_no_call(self):
        status = main.sync_music_assistant("test")
        self.assertFalse(status["ok"])
        self.assertEqual(self.calls, [])

    def test_unreachable_is_reported(self):
        main.OPTIONS["music_assistant_token"] = "tok"
        main.OPTIONS["music_assistant_url"] = "http://127.0.0.1:1"
        status = main.sync_music_assistant("test")
        self.assertFalse(status["ok"])
        self.assertIn("injoignable", status["message"])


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


if __name__ == "__main__":
    unittest.main()
