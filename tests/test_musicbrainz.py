"""MusicBrainz request tests (network mocked)."""
import email.message
import io
import os
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "cd_player", "app"))
import main  # noqa: E402

DISC = main.build_disc(1, [150, 23437], 35337, "test")


def http_error(code, retry_after=None):
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return urllib.error.HTTPError("url", code, "err", headers, io.BytesIO(b"busy"))


class FakeResponse(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class MusicBrainzTest(unittest.TestCase):
    def setUp(self):
        main._identify_cache.clear()
        # Saved disc info must not leak between tests (or onto the machine).
        patcher = mock.patch.object(main.discstore, "ROOT", tempfile.mkdtemp())
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(main.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(main, "get_disc", return_value=DISC)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_retries_503_then_succeeds_and_caches(self):
        body = b'{"releases": [{"id": "r1", "title": "Album", "media": []}]}'
        with mock.patch.object(main.urllib.request, "urlopen", side_effect=[
            http_error(503, retry_after=3), FakeResponse(body),
        ]) as urlopen:
            result = main.identify_with_musicbrainz()
            self.assertTrue(result["identified"])
            self.assertEqual(urlopen.call_count, 2)
            self.assertIn(mock.call(3), self.sleep.call_args_list)
            main.identify_with_musicbrainz()
            self.assertEqual(urlopen.call_count, 2)  # served from cache

    def test_persistent_503_gives_clear_error(self):
        with mock.patch.object(main.urllib.request, "urlopen",
                               side_effect=lambda *a, **k: (_ for _ in ()).throw(http_error(503))) as urlopen:
            with self.assertRaisesRegex(RuntimeError, "surchargé"):
                main.identify_with_musicbrainz()
            self.assertEqual(urlopen.call_count, main.MUSICBRAINZ_ATTEMPTS)

    def test_404_is_not_cached(self):
        with mock.patch.object(main.urllib.request, "urlopen",
                               side_effect=lambda *a, **k: (_ for _ in ()).throw(http_error(404))) as urlopen:
            self.assertFalse(main.identify_with_musicbrainz()["identified"])
            main.identify_with_musicbrainz()
            self.assertEqual(urlopen.call_count, 2)


if __name__ == "__main__":
    unittest.main()
