"""Disc TOC caching and drive status tests (drive mocked)."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "cd_player", "app"))
import main  # noqa: E402

DISC = main.build_disc(1, [150, 23437], 35337, "test")


class DiscCacheTest(unittest.TestCase):
    def setUp(self):
        main._disc_cache = None
        self.status = mock.patch.object(main, "read_drive_status").start()
        self.read = mock.patch.object(main, "read_disc_toc", return_value=DISC).start()
        self.addCleanup(mock.patch.stopall)

    def test_toc_read_once_while_same_disc(self):
        self.status.return_value = (main.CDS_DISC_OK, False)
        for _ in range(5):
            self.assertEqual(main.get_disc(), DISC)
        self.assertEqual(self.read.call_count, 1)

    def test_media_change_rereads(self):
        self.status.return_value = (main.CDS_DISC_OK, False)
        main.get_disc()
        self.status.return_value = (main.CDS_DISC_OK, True)
        main.get_disc()
        self.assertEqual(self.read.call_count, 2)

    def test_tray_open_clears_cache(self):
        self.status.return_value = (main.CDS_DISC_OK, False)
        main.get_disc()
        self.status.return_value = (main.CDS_TRAY_OPEN, False)
        with self.assertRaises(main.NoDiscError):
            main.get_disc()
        self.status.return_value = (main.CDS_DISC_OK, False)
        main.get_disc()
        self.assertEqual(self.read.call_count, 2)

    def test_read_timeout_keeps_disc_present(self):
        self.status.return_value = (main.CDS_DISC_OK, False)
        self.read.side_effect = RuntimeError("Délai dépassé pendant la lecture du CD.")
        with mock.patch.object(main.os.path, "exists", return_value=True), \
                mock.patch.object(main.os, "open", return_value=99), \
                mock.patch.object(main.os, "close"):
            status = main.device_status()
        self.assertTrue(status["disc_present"])
        self.assertIsNone(status["disc_id"])
        self.assertIn("Délai", status["disc_error"])

    def test_no_ioctl_falls_back_to_reading(self):
        self.status.return_value = (None, True)
        main.get_disc()
        main.get_disc()
        self.assertEqual(self.read.call_count, 2)


if __name__ == "__main__":
    unittest.main()
