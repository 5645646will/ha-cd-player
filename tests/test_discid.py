"""Disc ID tests. Run with: python3 -m unittest discover tests"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "cd_player", "app"))
import main  # noqa: E402

# Test vector from libdiscid (test/test_put.c).
TOC = [int(v) for v in (
    "1 22 303602 150 9700 25887 39297 53795 63735 77517 94877 107270 123552 "
    "135522 148422 161197 174790 192022 205545 218010 228700 239590 255470 "
    "266932 288750"
).split()]
EXPECTED_ID = "xUp1F2NkfP8s8jaeFn_Av3jNEI4-"


class DiscIdTest(unittest.TestCase):
    def test_disc_id_matches_libdiscid(self):
        self.assertEqual(
            main.musicbrainz_disc_id(TOC[0], TOC[1], TOC[2], TOC[3:]), EXPECTED_ID
        )

    def test_cd_discid_musicbrainz_output(self):
        output = " ".join(map(str, [22] + TOC[3:] + [TOC[2]])) + "\n"
        disc = main.parse_discid_musicbrainz_output(output)
        self.assertEqual(disc["disc_id"], EXPECTED_ID)
        self.assertEqual(disc["toc"], " ".join(map(str, TOC)))

    def test_cd_info_output(self):
        lines = ["CD-ROM Track List (1 - 22)",
                 "  #: MSF       LSN    Type   Green? Copy? Channels Premphasis?"]
        for i, frame in enumerate(TOC[3:], start=1):
            lines.append(f"{i:3d}: 00:00:00  {frame - 150:06d} audio  false  no    2        no")
        lines.append(f"170: 00:00:00  {TOC[2] - 150:06d} leadout (1 MB raw, 1 MB formatted)")
        disc = main.parse_cd_info_output("\n".join(lines))
        self.assertEqual(disc["disc_id"], EXPECTED_ID)

    def test_enhanced_cd_drops_data_track(self):
        output = "\n".join([
            "  1: 00:02:00  000000 audio  false  no    2        no",
            "  2: 05:00:00  022350 audio  false  no    2        no",
            "  3: 40:00:00  179850 data   false  no",
            "170: 50:00:00  224850 leadout (504 MB raw, 504 MB formatted)",
        ])
        disc = main.parse_cd_info_output(output)
        self.assertEqual(disc["track_count"], 2)
        self.assertEqual(disc["leadout"], 179850 - 11400 + 150)
        self.assertEqual(disc["offsets"], [150, 22500])


class FakeDrive:
    """Answers the TOC ioctls like the Linux cdrom driver."""

    def __init__(self, entries, leadout):
        self.entries = dict(entries)  # number -> (lsn, ctrl)
        self.entries[main.CDROM_LEADOUT] = (leadout, 0)

    def ioctl(self, fd, request, buf, mutate):
        import struct
        if request == main.CDROMREADTOCHDR:
            numbers = [n for n in self.entries if n != main.CDROM_LEADOUT]
            buf[0], buf[1] = min(numbers), max(numbers)
        elif request == main.CDROMREADTOCENTRY:
            number = buf[0]
            lsn, ctrl = self.entries[number]
            buf[:] = struct.pack("BBBxiB3x", number, (ctrl << 4) | 1, 1, lsn, 0)
        return 0


class IoctlTocTest(unittest.TestCase):
    def read(self, drive):
        saved = (main.fcntl.ioctl, main.os.open, main.os.close)
        main.fcntl.ioctl = drive.ioctl
        main.os.open = lambda *a: 99
        main.os.close = lambda fd: None
        try:
            return main.read_toc_ioctl("/dev/sr0")
        finally:
            main.fcntl.ioctl, main.os.open, main.os.close = saved

    def test_disc_id_from_the_drive_toc(self):
        drive = FakeDrive({i: (frame - 150, 0x2) for i, frame in enumerate(TOC[3:], start=1)},
                          TOC[2] - 150)
        disc = self.read(drive)
        self.assertEqual(disc["disc_id"], EXPECTED_ID)
        self.assertEqual(disc["source"], "ioctl")
        self.assertEqual(disc["track_flags"][1],
                         {"copy_permitted": True, "channels": 2, "preemphasis": False})
        self.assertNotIn("cd_text", disc)  # read later, only when needed

    def test_enhanced_cd_and_data_disc(self):
        disc = self.read(FakeDrive({1: (0, 0), 2: (22350, 1), 3: (179850, 4)}, 224850))
        self.assertEqual((disc["track_count"], disc["leadout"]), (2, 179850 - 11400 + 150))
        self.assertTrue(disc["track_flags"][2]["preemphasis"])
        with self.assertRaises(main.NotAudioDisc):
            self.read(FakeDrive({1: (0, 4)}, 300000))


if __name__ == "__main__":
    unittest.main()
