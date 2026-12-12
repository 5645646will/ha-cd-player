"""Data discs (MP3/FLAC files). Run: python3 -m unittest discover -s cd_player/tests"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))
os.environ.setdefault("MEDIA_ROOT", tempfile.mkdtemp())
import datadisc  # noqa: E402
import ripper  # noqa: E402
import subsonic  # noqa: E402

try:
    import mutagen  # noqa: F401
    import pycdlib
except ImportError:
    pycdlib = None


def make_iso(folder):
    def tone(name, *args):
        path = os.path.join(folder, name)
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "sine=f=440:d=2", "-ac", "2", *args, path], check=True)
        return path

    mp3 = tone("a.mp3", "-ar", "44100", "-b:a", "192k", "-metadata", "artist=Artiste",
               "-metadata", "album=Album", "-metadata", "title=Un")
    flac = tone("b.flac", "-ar", "48000", "-metadata", "artist=Artiste",
                "-metadata", "album=Album")
    iso = pycdlib.PyCdlib()
    iso.new(joliet=3, vol_ident="MUSIQUE")
    iso.add_directory("/ALBUM", joliet_path="/Album")
    iso.add_file(mp3, "/ALBUM/A.MP3;1", joliet_path="/Album/01 Un.mp3")
    iso.add_file(flac, "/ALBUM/B.FLA;1", joliet_path="/Album/02 Deux.flac")
    iso.add_file(mp3, "/COVER.JPG;1", joliet_path="/cover.jpg")
    path = os.path.join(folder, "disc.iso")
    iso.write(path)
    iso.close()
    return path


@unittest.skipUnless(pycdlib and shutil.which("ffmpeg"), "pycdlib/mutagen/ffmpeg missing")
class DataDiscTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.mkdtemp()
        cls.iso = make_iso(cls.folder)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.folder, True)

    def test_files_and_formats(self):
        disc = datadisc.read_data_disc(self.iso)
        self.assertEqual(disc["kind"], "data")
        self.assertEqual(disc["volume"], "MUSIQUE")
        self.assertEqual([f["path"] for f in disc["audio_files"]],
                         ["Album/01 Un.mp3", "Album/02 Deux.flac"])
        mp3, flac = disc["audio_files"]
        self.assertEqual((mp3["codec"], mp3["sample_rate"], mp3["bitrate"], mp3["lossless"]),
                         ("MP3", 44100, 192, False))
        self.assertEqual((flac["codec"], flac["sample_rate"], flac["bits"]), ("FLAC", 48000, 16))
        self.assertEqual([g["codec"] for g in disc["summary"]], ["MP3", "FLAC"])
        self.assertEqual(datadisc.album_folder(disc), ("Artiste", "Album"))
        self.assertEqual(disc, dict(disc, disc_id=datadisc.read_data_disc(self.iso)["disc_id"]))

    def test_list_first_then_analyse(self):
        disc = datadisc.read_data_disc(self.iso, analyse=False)
        self.assertEqual(len(disc["audio_files"]), 2)
        self.assertNotIn("sample_rate", disc["audio_files"][0])
        self.assertEqual(disc["analysis"]["done"], 0)
        self.assertTrue(datadisc.analyse(self.iso, disc))
        self.assertEqual(disc["audio_files"][1]["sample_rate"], 48000)
        self.assertEqual(disc["analysis"], {"done": 2, "total": 2, "running": False})
        self.assertEqual([g["codec"] for g in disc["summary"]], ["MP3", "FLAC"])
        # Saved info makes the next insertion instant.
        known = datadisc.known_info(disc)
        again = datadisc.read_data_disc(self.iso, analyse=False)
        self.assertTrue(datadisc.apply_known(again, known))
        self.assertEqual(again["audio_files"], disc["audio_files"])
        self.assertFalse(datadisc.apply_known(
            datadisc.read_data_disc(self.iso, analyse=False), {}))

    def test_copy_keeps_files_as_they_are(self):
        disc = datadisc.read_data_disc(self.iso)
        rp = ripper.Ripper(self.iso)
        rp.start_copy(self.iso, disc, {"folder": "/media/music"})
        rp._thread.join(30)
        self.assertEqual(rp.status["state"], "done", rp.status)
        folder = rp.status["folder"]
        self.assertTrue(folder.endswith(os.path.join("music", "Artiste", "Album")), folder)
        with open(os.path.join(folder, "Album", "01 Un.mp3"), "rb") as copied, \
                open(os.path.join(self.folder, "a.mp3"), "rb") as original:
            self.assertEqual(copied.read(), original.read())
        self.assertTrue(os.path.exists(os.path.join(folder, "cover.jpg")))
        shutil.rmtree(folder, True)

    def test_subsonic_albums_from_tags(self):
        disc = datadisc.read_data_disc(self.iso)
        library = subsonic.DataLibrary(disc)
        albums = library.all_albums()
        self.assertEqual([(a["name"], a["artist"], a["songCount"]) for a in albums],
                         [("Album", "Artiste", 2)])
        payload, failure = subsonic.answer("getAlbum", {"id": albums[0]["id"]}, library)
        self.assertIsNone(failure)
        songs = payload["album"]["song"]
        self.assertEqual([s["suffix"] for s in songs], ["mp3", "flac"])
        self.assertEqual(songs[0]["contentType"], "audio/mpeg")
        self.assertEqual(songs[0]["bitRate"], 192)
        self.assertEqual(songs[1]["samplingRate"], 48000)
        self.assertEqual(library.file_of(songs[1]["id"])["path"], "Album/02 Deux.flac")
        self.assertEqual(library.cover_file(albums[0]["id"])["path"], "cover.jpg")
        payload, _ = subsonic.answer("getArtists", {}, library)
        self.assertEqual(payload["artists"]["index"][0]["artist"][0]["name"], "Artiste")


@unittest.skipUnless(pycdlib and shutil.which("ffmpeg"), "pycdlib/mutagen/ffmpeg missing")
class BurnerQuirksTests(unittest.TestCase):
    """Layouts written by real burning software."""

    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.mp3 = os.path.join(self.folder, "a.mp3")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "sine=f=440:d=1", "-b:a", "128k", self.mp3], check=True)

    def tearDown(self):
        shutil.rmtree(self.folder, True)

    def write(self, iso):
        path = os.path.join(self.folder, "disc.iso")
        iso.write(path)
        iso.close()
        return path

    def test_joliet_names_with_version_suffix(self):
        # Windows and Nero write Joliet names ending in ';1'.
        iso = pycdlib.PyCdlib()
        iso.new(joliet=3)
        iso.add_file(self.mp3, "/A.MP3;1", joliet_path="/01 Titre.mp3;1")
        iso.add_file(self.mp3, "/B.MP3;1", joliet_path="/02 Autre.MP3;1")
        disc = datadisc.read_data_disc(self.write(iso))
        self.assertEqual([f["path"] for f in disc["audio_files"]],
                         ["01 Titre.mp3", "02 Autre.MP3"])
        self.assertEqual(disc["audio_files"][0]["codec"], "MP3")
        self.assertEqual(disc["audio_files"][0]["bitrate"], 128)

    def test_name_tree_with_the_most_audio_files_wins(self):
        # The Joliet tree only shows a text file; the music is in ISO 9660 names.
        iso = pycdlib.PyCdlib()
        iso.new(joliet=3)
        iso.add_fp(__import__("io").BytesIO(b"hi"), 2, "/README.TXT;1",
                   joliet_path="/readme.txt")
        iso.add_file(self.mp3, "/TRACK01.MP3;1")
        iso.add_file(self.mp3, "/TRACK02.MP3;1")
        path = self.write(iso)
        disc = datadisc.read_data_disc(path)
        self.assertEqual(disc["filesystem"]["names"], "iso")
        self.assertEqual([f["path"] for f in disc["audio_files"]],
                         ["TRACK01.MP3", "TRACK02.MP3"])
        with datadisc.DiscFiles(path) as files:
            item = disc["audio_files"][0]
            with files.open(item["iso_path"], item["facade"]) as source:
                with open(self.mp3, "rb") as original:
                    self.assertEqual(source.read(), original.read())

    def test_last_session_of_a_multisession_disc(self):
        iso = pycdlib.PyCdlib()
        iso.new(joliet=3)
        iso.add_file(self.mp3, "/A.MP3;1", joliet_path="/Session 2.mp3")
        image = bytearray(open(self.write(iso), "rb").read())
        sector = datadisc.SECTOR
        # Move the volume descriptors to a "second session" at the end and
        # blank them at sector 16: extents stay absolute, as on a real disc.
        session = len(image) // sector + 4
        descriptors = bytes(image[16 * sector:20 * sector])
        image[16 * sector:20 * sector] = bytes(4 * sector)
        image += bytes(session * sector - len(image)) + bytes(16 * sector) + descriptors
        image += bytes(64 * sector)
        path = os.path.join(self.folder, "multi.iso")
        with open(path, "wb") as out:
            out.write(image)
        original = datadisc.last_session_start
        datadisc.last_session_start = lambda handle: session
        try:
            disc = datadisc.read_data_disc(path)
        finally:
            datadisc.last_session_start = original
        self.assertEqual(disc["filesystem"]["session_start"], session)
        self.assertEqual([f["path"] for f in disc["audio_files"]], ["Session 2.mp3"])
        self.assertEqual(disc["audio_files"][0]["codec"], "MP3")


if __name__ == "__main__":
    unittest.main()
