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


if __name__ == "__main__":
    unittest.main()
