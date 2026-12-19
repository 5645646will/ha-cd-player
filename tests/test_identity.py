"""Edition choice, CD-Text and typed-in titles. Run: python3 -m unittest discover tests"""
import os
import sys
import tempfile
import unittest

TMP = tempfile.mkdtemp()
os.environ.setdefault("DISC_STORE", os.path.join(TMP, "discs"))
os.environ.setdefault("SETTINGS_FILE", os.path.join(TMP, "settings.json"))
os.environ.setdefault("OPTIONS_FILE", os.path.join(TMP, "missing.json"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "cd_player", "app"))
import main  # noqa: E402
import musicassistant  # noqa: E402
import subsonic  # noqa: E402

DISC = {"disc_id": "disc-two", "track_count": 2, "first_track": 1, "last_track": 2}


def medium(position, disc_ids, titles):
    return {"position": position, "format": "CD", "discs": [{"id": d} for d in disc_ids],
            "tracks": [{"position": i + 1, "title": t, "recording": {}}
                       for i, t in enumerate(titles)]}


CD_INFO_WITH_TEXT = """CD-ROM Track List (1 - 2)
  #: MSF       LSN    Type   Green? Copy? Channels Premphasis?
  1: 00:02:00  000000 audio  false  no    2        no
  2: 03:00:00  013350 audio  false  no    2        no
170: 06:00:00  026850 leadout (60 MB raw, 60 MB formatted)

Language 0 'English':
\tCD-TEXT for Disc:
\t\tTITLE: Concert de Noël
\t\tPERFORMER: Les Copains
\tCD-TEXT for Track  1:
\t\tTITLE: Ouverture
\tCD-TEXT for Track  2:
\t\tTITLE: Douce nuit
\t\tPERFORMER: Invité

Language 1 'French':
\tCD-TEXT for Disc:
\t\tTITLE: Autre langue
"""


class EditionTest(unittest.TestCase):
    def test_medium_picked_by_disc_id_not_track_count(self):
        data = {"releases": [{"id": "r1", "title": "Double", "media": [
            medium(1, ["disc-one"], ["A1", "A2"]),
            medium(2, ["disc-two"], ["B1", "B2"]),
        ]}]}
        release = main.build_identify_result(DISC, data)["releases"][0]
        self.assertEqual([t["title"] for t in release["tracks"]], ["B1", "B2"])
        self.assertEqual((release["disc_number"], release["disc_count"]), (2, 2))
        self.assertTrue(release["exact_match"])

    def test_exact_matches_come_first_and_are_selected(self):
        data = {"releases": [
            {"id": "other", "media": [medium(1, ["x"], ["X1", "X2"])]},
            {"id": "mine", "media": [medium(1, ["disc-two"], ["M1", "M2"])]},
        ]}
        result = main.build_identify_result(DISC, data)
        self.assertEqual([r["id"] for r in result["releases"]], ["mine", "other"])
        self.assertEqual(result["selected"], "mine")

    def test_release_of_follows_selection(self):
        disc = {"identity": {"selected": "b", "releases": [{"id": "a"}, {"id": "b"}]}}
        self.assertEqual(main.release_of(disc)["id"], "b")


class CdTextTest(unittest.TestCase):
    def test_cd_text_first_language(self):
        disc = main.parse_cd_info_output(CD_INFO_WITH_TEXT)
        self.assertEqual(disc["track_count"], 2)
        self.assertEqual(disc["cd_text"]["album"], "Concert de Noël")
        self.assertEqual(disc["cd_text"]["artist"], "Les Copains")
        self.assertEqual(disc["cd_text"]["tracks"][2],
                         {"title": "Douce nuit", "artist": "Invité"})

    def test_no_cd_text(self):
        self.assertIsNone(main.parse_cd_text("CD-ROM Track List (1 - 2)\n"))

    def test_unknown_disc_uses_cd_text(self):
        disc = main.parse_cd_info_output(CD_INFO_WITH_TEXT)
        result = main.unidentified_result(disc)
        self.assertFalse(result["identified"])
        self.assertEqual(result["selected"], "cdtext")
        meta = main.track_metadata(dict(disc, identity=result), 1)
        self.assertEqual((meta["title"], meta["artist"], meta["album"]),
                         ("Ouverture", "Les Copains", "Concert de Noël"))

    def test_manual_release(self):
        release = main.manual_release(
            {"first_track": 1, "last_track": 3},
            {"artist": " Moi ", "album": "Démo", "year": "2020", "tracks": ["Un", ""]})
        self.assertEqual(release["artist"], "Moi")
        self.assertEqual([t["title"] for t in release["tracks"]], ["Un", None, None])


class FakeMusicAssistant:
    def __init__(self, players):
        self._players = players
        self.played = []

    def players(self):
        return self._players

    def play_album(self, player_id, album_id):
        self.played.append((player_id, album_id))


class MusicAssistantLinkTest(unittest.TestCase):
    def tearDown(self):
        main.supervisor_get = self.saved
        main._ma_link.clear()

    def link(self, installed):
        self.saved = main.supervisor_get
        main._ma_link.clear()
        main.supervisor_get = lambda path: installed.get(path)
        return main.music_assistant_link()

    def test_sidebar_path_of_the_installed_addon(self):
        beta = "/addons/d5369777_music_assistant_beta/info"
        self.assertEqual(self.link({beta: {"version": "2.8.0b1", "state": "started"}}),
                         "/d5369777_music_assistant_beta")

    def test_official_addon_when_supervisor_is_silent(self):
        self.assertEqual(self.link({}), "/d5369777_music_assistant")


class RemoteTest(unittest.TestCase):
    def setUp(self):
        import musicassistant
        self.ma = musicassistant
        self.sent = []
        self.client = musicassistant.MusicAssistant("http://x", "t")
        self.client.command = lambda command, **args: (
            self.sent.append((command, args)) or
            ({"queue_id": "grp", "state": "playing"}
             if command == "player_queues/get_active_queue" else None))

    def test_queue_commands_go_to_the_active_queue(self):
        self.client.control("salon", "next")
        self.assertEqual(self.sent[-1], ("player_queues/next", {"queue_id": "grp"}))

    def test_volume_and_power(self):
        self.client.control("salon", "volume", 150)
        self.assertEqual(self.sent[-1], ("players/cmd/volume_set",
                                         {"player_id": "salon", "volume_level": 100}))
        self.client.control("salon", "power", False)
        self.assertEqual(self.sent[-1], ("players/cmd/power",
                                         {"player_id": "salon", "powered": False}))
        with self.assertRaises(ValueError):
            self.client.control("salon", "rm -rf")

    def test_tracks_from_a_clicked_track(self):
        disc = {"disc_id": "abc", "toc": {"kind": "audio"},
                "tracks": [{"number": n} for n in (1, 2, 3)]}
        ids = main.tracks_from(disc, 2)
        self.assertEqual([subsonic.parse_track_id(i) for i in ids], [("abc", 2), ("abc", 3)])
        self.assertTrue(ids[0].startswith("tr-abc~"))
        with self.assertRaises(ValueError):
            main.tracks_from(disc, 9)
        self.client.command = lambda command, **args: (
            self.sent.append((command, args)) or
            ([{"domain": "opensubsonic", "instance_id": "os--1"}]
             if command == "config/providers" else None))
        self.client.play_tracks("salon", ["tr-abc-2", "tr-abc-3"])
        self.assertEqual(self.sent[-1], ("player_queues/play_media", {
            "queue_id": "salon", "option": "replace",
            "media": ["os--1://track/tr-abc-2", "os--1://track/tr-abc-3"]}))

    def test_now_playing(self):
        player = {"id": "salon", "name": "Salon", "available": True, "powered": True,
                  "volume": 30}
        queue = {"state": "paused", "elapsed_time": 12.5, "current_item": {
            "name": "Daft Punk - One More Time", "duration": 320,
            "media_item": {"name": "One More Time", "artists": [{"name": "Daft Punk"}],
                           "album": {"name": "Discovery"}}}}
        now = self.ma.now_playing(player, queue)
        self.assertEqual((now["title"], now["artist"], now["album"], now["state"]),
                         ("One More Time", "Daft Punk", "Discovery", "paused"))
        self.assertEqual((now["duration"], now["elapsed"], now["player"]["volume"]),
                         (320, 12.5, 30))
        self.assertIsNone(self.ma.now_playing(player, None)["title"])


class AutoplayTest(unittest.TestCase):
    def setUp(self):
        self.saved = (main.music_assistant_client, dict(main.SETTINGS), main.current_disc)
        main.current_disc = lambda: {"disc_id": "disc-two", "toc": {"kind": "audio"},
                                     "tracks": [{"number": 1}]}
        main.SETTINGS.update(autoplay=True, autoplay_player="salon", autoplay_only_if_on=True)

    def tearDown(self):
        main.music_assistant_client = self.saved[0]
        main.current_disc = self.saved[2]
        main.SETTINGS.clear()
        main.SETTINGS.update(self.saved[1])

    def run_with(self, player):
        fake = FakeMusicAssistant([dict({"id": "salon", "name": "Salon"}, **player)])
        main.music_assistant_client = lambda: fake
        main.autoplay("disc-two")
        return fake.played

    def test_plays_when_on(self):
        self.assertEqual(self.run_with({"available": True, "powered": True}),
                         [("salon", [main.audio_library(main.current_disc()).album_id])])

    def test_player_without_power_control_counts_as_on(self):
        self.assertTrue(self.run_with({"available": True, "powered": None,
                                       "power_control": "none"}))

    def test_unknown_power_counts_as_off(self):
        # An amplifier MA can switch on (smart plug, HA entity) whose power
        # state MA does not know: playing would wake it up.
        self.assertEqual(self.run_with({"available": True, "powered": None,
                                        "power_control": "switch.ampli"}), [])
        self.assertEqual(self.run_with({"available": True, "powered": None}), [])

    def test_skipped_when_off(self):
        self.assertEqual(self.run_with({"available": True, "powered": False}), [])
        self.assertIn("éteint", main._autoplay_status["message"])

    def test_plays_when_off_if_allowed(self):
        main.SETTINGS["autoplay_only_if_on"] = False
        self.assertTrue(self.run_with({"available": True, "powered": False}))

    def test_player_is_on(self):
        self.assertFalse(musicassistant.player_is_on({"available": False, "powered": True}))


if __name__ == "__main__":
    unittest.main()
