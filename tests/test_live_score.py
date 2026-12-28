import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import scoreboard  # noqa: E402
import live_score  # noqa: E402
from live_score import LiveScore  # noqa: E402
from obs import auth_string  # noqa: E402


class LiveScoreTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.score = LiveScore(Path(self.folder.name) / "spielstand.json")
        self.score.match = scoreboard.Match()
        self.score.settings["enabled"] = True
        self.score.set_match("m1", True)

    def show(self, left, right, times=8, sets=(0, 0)):
        """Haelt einen Zaehlerstand und gibt die Zahl der gemeldeten Tore zurueck."""
        return sum(self.score.feed(scoreboard.Reading((left, right), sets)) for _ in range(times))

    def state(self):
        status = self.score.status()
        return status["goals"], status["sets"]

    def test_goal_is_reported_once(self):
        self.assertEqual(self.show(0, 0), 0)
        self.assertEqual(self.show(0, 1), 1)
        self.assertEqual(self.show(0, 1), 0)
        self.assertEqual(self.state()[0], [0, 1])

    def test_short_misreading_and_covered_counter_change_nothing(self):
        self.show(1, 2)
        self.show(1, 5, times=2)
        self.show(None, None)
        self.assertEqual(self.state()[0], [1, 2])

    def test_set_end_with_forgotten_counter(self):
        self.show(2, 4)
        self.assertEqual(self.show(0, 4), 0)
        self.assertEqual(self.state()[0], [0, 0])
        self.show(0, 0)
        self.show(0, 1)
        self.assertEqual(self.state()[0], [0, 1])

    def test_corrected_goal_does_not_end_set(self):
        self.show(1, 2)
        self.show(0, 2)
        self.assertEqual(self.state()[0], [0, 2])

    def test_sets_come_from_counter_with_manual_correction(self):
        self.show(0, 0, sets=(1, 0))
        self.assertEqual(self.state()[1], [1, 0])
        self.score.change_sets(0, -1)
        self.score.change_sets(0, -1)
        self.score.change_sets(1, 1)
        self.assertEqual(self.state()[1], [0, 1])

    def test_new_match_ignores_old_counters(self):
        self.show(1, 4, sets=(1, 1))
        self.score.change_sets(1, 1)
        self.score.set_match("m2", True)
        self.assertEqual(self.show(1, 4, sets=(1, 1)), 0)
        self.assertEqual(self.state(), ([0, 0], [0, 0]))
        self.show(0, 0)
        self.show(0, 1, sets=(0, 1))
        self.assertEqual(self.state(), ([0, 1], [0, 1]))

    def test_replay_clip_shows_the_right_moment(self):
        """Ein Balken wandert je Bild um 8 Pixel (bei 1920), so ist der Ausschnitt nachpruefbar."""
        for size in ((1920, 1080), (1280, 720)):
            folder = Path(self.folder.name)
            source = str(folder / "aufnahme.mp4")
            video = cv2.VideoWriter(source, cv2.VideoWriter_fourcc(*"mp4v"), 10, size)
            for number in range(120):
                image = np.zeros((size[1], size[0], 3), np.uint8)
                left = (440 + 8 * number) * size[0] // 1920
                image[:, left:left + 16] = 255
                video.write(image)
            video.release()
            clip, seconds, moved = live_score.cut_clip(source, folder, (7.0, 5.0, 0))
            self.assertEqual(seconds, 10)
            self.assertTrue(moved)
            # Die Datei, die OBS gerade geoeffnet hat, darf nie ueberschrieben werden.
            for _ in range(2):
                self.assertNotEqual(live_score.cut_clip(source, folder, (1.0, 1.0, 0), clip)[0], clip)
            video = cv2.VideoCapture(clip)
            frames = [video.read()[1] for _ in range(50)]
            self.assertFalse(video.read()[0])
            video.release()
            self.assertEqual(frames[0].shape, (450, 470, 3))
            for frame, number in ((frames[0], 50), (frames[-1], 99)):
                left = int(np.argmax(frame.mean(axis=(0, 2)) > 127))
                self.assertAlmostEqual(left / 4, number, delta=1)

    moved = True

    def replays(self, *readings):
        """Spielt Ablesungen ab. Gibt die Zahl der gespeicherten und der gezeigten Zeitlupen zurueck."""
        self.score.settings["replay"] = True
        self.show(0, 0)
        self.recording = Path(self.folder.name) / "Replay.mp4"
        with mock.patch("live_score.Obs"), mock.patch("live_score.CONFIRM_SECONDS", 2), \
                mock.patch("live_score.save_replay", return_value=str(self.recording)) as save, \
                mock.patch("live_score.cut_clip", return_value=("clip", 1, self.moved)), \
                mock.patch("live_score.show_clip") as show:
            for reading in readings:
                self.show(*reading, times=1)
            self.score.job.thread.join(5)
        self.assertEqual(self.score.replay_error, "")
        return save.call_count, show.call_count

    def test_replay_is_prepared_at_first_sign_and_shown_once(self):
        self.assertEqual(self.replays((0, 1), (0, 1), (0, 1), (0, 1)), (1, 1))

    def test_replay_is_not_shown_for_a_misreading(self):
        self.assertEqual(self.replays((0, 1), (0, 0), (0, 0)), (1, 0))

    def test_replay_is_not_shown_for_an_empty_table(self):
        self.moved = False
        self.assertEqual(self.replays((0, 1), (0, 1), (0, 1)), (1, 0))

    def test_clip_starts_at_normal_speed_and_notices_an_empty_table(self):
        folder = Path(self.folder.name)
        source = str(folder / "aufnahme.mp4")
        video = cv2.VideoWriter(source, cv2.VideoWriter_fourcc(*"mp4v"), 10, (1920, 1080))
        for _ in range(80):
            video.write(np.full((1080, 1920, 3), 90, np.uint8))
        video.release()
        clip, seconds, moved = live_score.cut_clip(source, folder, (5.0, 5.0, 2.0))
        self.assertEqual((seconds, moved), (2 + 3 * 2, False))

    def test_replay_is_shown_when_nothing_was_prepared(self):
        self.show(0, 0)
        self.show(0, 1, times=2)
        self.assertEqual(self.jobs((0, 1)), [True])

    def test_each_replay_belongs_to_its_own_sign(self):
        """Fehlalarm kurz vor dem Tor, dann verdeckt eine Hand den Zaehler."""
        self.show(0, 0)
        self.assertEqual(self.jobs((0, 1), (0, 0), (0, 1), (None, None), (0, 1), (0, 1), (0, 1)), [False, True])

    def test_sign_before_a_long_cover_is_replaced(self):
        """Fehlablesung, 4 s Hand vor dem Zaehler, dann erst das echte Tor."""
        self.show(0, 0)
        self.score.settings["replay"] = True
        with mock.patch.object(self.score, "_replay") as replay:
            self.show(0, 1, times=1)
            self.show(0, None, times=1)
            self.score.last_sign -= 4
            self.show(0, 1, times=3)
            self.score.job.thread.join(5)
        self.assertEqual([call.args[0].show for call in replay.call_args_list], [False, True])

    def jobs(self, *readings):
        self.score.settings["replay"] = True
        with mock.patch.object(self.score, "_replay") as replay:
            for reading in readings:
                self.show(*reading, times=1)
            self.score.job.thread.join(5)
        return [call.args[0].show for call in replay.call_args_list]

    def test_waiting_clip_is_cut_further_back(self):
        job = live_score.ReplayJob(live_score.REPLAY_AUTO, live_score.time.monotonic() - 3)
        job.decide(True)
        with mock.patch("live_score.Obs"), mock.patch("live_score.save_replay", return_value="x"), \
                mock.patch("live_score.cut_clip", return_value=("clip", 1, True)) as cut, \
                mock.patch("live_score.show_clip") as show:
            self.score._replay(job)
        show.assert_called_once()
        self.assertAlmostEqual(cut.call_args.args[2][0], live_score.REPLAY_AUTO[0] + 3, delta=0.2)

    def test_new_goal_replaces_the_running_replay(self):
        self.score.settings["replay"] = True
        self.show(0, 0)
        shown = []

        def show_clip(_obs, clip, _seconds, stop):
            shown.append((clip, stop.wait(3 if len(shown) == 0 else 0)))

        clips = iter((("a", 9, True), ("b", 9, True)))
        with mock.patch("live_score.Obs"), mock.patch("live_score.save_replay", return_value="x"), \
                mock.patch("live_score.cut_clip", side_effect=lambda *_: next(clips)) as cut, \
                mock.patch("live_score.show_clip", side_effect=show_clip):
            self.show(0, 1, times=3)
            first = self.score.job
            while not self.score.show_lock.locked():
                live_score.time.sleep(0.01)
            self.show(1, 1, times=3)
            self.score.job.thread.join(5)
            first.thread.join(5)
        self.assertEqual(shown, [("a", True), ("b", False)])
        self.assertEqual(cut.call_args.args[-1], "a")   # die offene Datei wird nicht ueberschrieben

    def test_preview_shows_picture_and_reading(self):
        self.assertIsNone(self.score.preview()["image"])
        frame = np.zeros((1080, 1920, 3), np.uint8)
        self.score.settings["enabled"] = True
        self.score.picture = frame, scoreboard.read(frame)
        shown = self.score.preview()
        self.assertTrue(shown["image"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(shown["goals"], (None, None))

    def test_only_own_recordings_are_deleted_after_the_match(self):
        self.replays((0, 1), (0, 1), (0, 1))
        other = Path(self.folder.name) / "Urlaub.mp4"
        for file in (self.recording, other):
            file.write_bytes(b"x")
        self.score.set_match("m1", True)
        self.assertTrue(self.recording.exists())
        self.score = LiveScore(self.score.path)   # Neustart mitten im Spiel
        self.score.set_match("m1", True)
        self.assertFalse(self.recording.exists())
        self.assertTrue(other.exists())
        self.assertEqual(self.score.recordings, [])

    def test_recordings_are_deleted_when_the_match_ends(self):
        self.replays((0, 1), (0, 1), (0, 1))
        self.recording.write_bytes(b"x")
        self.score.set_match("m1", False)
        self.assertFalse(self.recording.exists())

    def test_free_play_between_matches(self):
        """Nach dem Spiel wird frei gespielt, die Zaehler bleiben auf 1:3 stehen."""
        self.score.settings["replay"] = True
        with mock.patch.object(self.score, "_replay") as start:
            self.show(4, 2, sets=(1, 1))
            self.score.set_match("m1", False)
            for goals in ((0, 0), (0, 1), (0, 2), (1, 2), (1, 3)):
                self.assertEqual(self.show(*goals), 0)
            self.assertFalse(self.score.status()["visible"])
            self.score.set_match("m2", True)
            self.assertEqual(self.show(1, 3), 0)
            self.assertEqual(self.state()[0], [0, 0])
            self.show(0, 0)
            start.assert_not_called()   # der alte Stand 1 ist kein Tor
            self.assertEqual(self.show(0, 1), 1)
            start.assert_called()

    def test_warm_up_counts_only_after_counters_are_reset(self):
        self.score.settings["replay"] = True
        with mock.patch.object(self.score, "_replay") as start:
            self.show(4, 0)
            self.score.set_match("m2", True)
            for goals in ((4, 0), (4, 1), (4, 2), (3, 2), (1, 2)):   # einspielen
                self.assertEqual(self.show(*goals), 0)
                self.assertEqual(self.state()[0], [0, 0])
                self.assertTrue(self.score.status()["waiting"])
            self.assertEqual(self.show(0, 2), 0)
            self.assertFalse(self.score.status()["waiting"])
            self.assertEqual(self.state()[0], [0, 0])
            self.show(0, 0)
            start.assert_not_called()
            self.assertEqual(self.show(1, 0), 1)
            start.assert_called()

    def test_first_match_after_start_ignores_warm_up(self):
        """Neues Turnier: an Tisch 1 gab es noch kein Spiel, oder es war erst angekuendigt."""
        for before in ((None, False), ("m1", False)):
            with self.subTest(before):
                self.score = LiveScore(self.score.path)
                self.score.match = scoreboard.Match()
                self.score.settings["enabled"] = True
                self.score.set_match(*before)
                self.show(2, 0)
                self.score.set_match("m1", True)
                self.assertEqual(self.state()[0], [0, 0])
                self.assertTrue(self.score.status()["waiting"])
                self.show(0, 0)
                self.assertEqual(self.show(0, 1), 1)

    def test_restart_during_a_match_keeps_the_score(self):
        self.score = LiveScore(self.score.path)
        self.score.match = scoreboard.Match()
        self.score.set_match("m1", True)
        self.show(3, 2)
        self.score.set_match("m1", True)
        self.assertEqual(self.state()[0], [3, 2])

    def test_match_starts_at_once_with_counters_at_zero(self):
        self.show(0, 0)
        self.score.set_match("m2", True)
        self.assertFalse(self.score.status()["waiting"])
        self.assertEqual(self.show(0, 1), 1)

    def test_hidden_without_live_match(self):
        self.show(1, 1)
        self.assertTrue(self.score.status()["visible"])
        self.score.set_match("m1", False)
        self.assertFalse(self.score.status()["visible"])
        self.assertEqual(self.show(1, 2), 0)

    def test_warning_names_missing_counter_only_after_a_while(self):
        clock = mock.patch("live_score.time.monotonic", side_effect=lambda: self.now)
        self.now = 1000.0
        clock.start()
        self.addCleanup(clock.stop)
        self.score.start_reading()
        self.show(1, 1)
        self.now += 20
        self.show(1, None)
        self.assertEqual(self.score.status()["missing"], [])
        self.now += 15
        self.show(1, None)
        status = self.score.status()
        self.assertEqual((status["missing"], status["visible"]), (["vorne"], False))
        self.show(1, 1)
        self.assertEqual(self.score.status()["missing"], [])
        self.now += 60
        self.score.error = "OBS ist nicht erreichbar."
        self.assertEqual(self.score.status()["missing"], [])

    def test_password_is_not_exposed(self):
        self.score.configure({"password": "geheim", "unbekannt": 1})
        self.assertNotIn("geheim", str(self.score.status()))
        self.assertNotIn("unbekannt", self.score.settings)

    def test_obs_authentication(self):
        # Beispiel aus der Dokumentation von obs-websocket
        self.assertEqual(auth_string("supersecretpassword", "lM1GncleQOaCu9lT1yeUZhFYnqhsLLP1G5lAGo3ixaI=",
                                     "+IxH4CnCiqpX1rM9scsNynZzbOe4KhDeYcTNS3PDaeY="),
                         "1Ct943GAT+6YQUUX47Ia/ncufilbe6+oD6lY+5kaCu4=")


if __name__ == "__main__":
    unittest.main()
