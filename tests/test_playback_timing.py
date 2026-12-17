"""Controlled timing failures at the playback engine and GTK storage boundary."""

import os
import time
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

import test_gtk


def pipeline(engine, position, duration):
    from limegrove.playback import Gst

    player = Mock()
    player.query_position.return_value = True, position * Gst.SECOND
    player.query_duration.return_value = True, duration * Gst.SECOND
    engine._player = player
    engine._sink = Mock()
    engine._sink.get_property.return_value.get_value.return_value = 0
    engine._last_video_activity = time.monotonic()
    engine._initial_preroll = False
    engine._video_decoder = Mock(return_value=(None, None, None))
    return player


@unittest.skipUnless(os.environ.get("LIMEGROVE_MEDIA_TESTS") == "1", "requires GStreamer")
class PlaybackTimingTest(unittest.TestCase):
    def setUp(self):
        from limegrove.playback import Gst, PlaybackEngine

        self.gst = Gst
        self.finished = Mock()
        self.engine = PlaybackEngine(Mock(), Mock(), self.finished, allow_loopback=True)
        self.addCleanup(self.engine.stop)
        self.player = pipeline(self.engine, 61, 120)

    def test_independent_queries_and_early_eos(self):
        engine = self.engine
        engine._poll()
        self.player.query_position.return_value = False, -1
        self.player.query_duration.return_value = True, 121 * self.gst.SECOND
        engine._poll()
        self.assertEqual((engine._status.position, engine._status.duration), (61, 121))
        self.player.query_position.return_value = True, 62 * self.gst.SECOND
        self.player.query_duration.return_value = False, -1
        engine._poll()
        self.assertEqual((engine._status.position, engine._status.duration), (62, 121))
        for missing in (self.gst.CLOCK_TIME_NONE, -1):
            self.player.query_position.return_value = True, missing
            self.player.query_duration.return_value = True, 0
            engine._poll()
            self.assertEqual((engine._status.position, engine._status.duration), (62, 121))
        self.player.query_position.return_value = False, -1
        self.player.query_duration.return_value = False, -1
        engine._poll()
        engine._finish_eos()
        self.finished.assert_called_once_with(False)
        self.assertEqual((engine._status.position, engine._status.duration), (62, 121))

    def test_successful_seek_to_zero_replaces_resume_point(self):
        engine = self.engine
        engine._poll()
        engine.on_seeked = Mock()
        self.assertTrue(engine.seek(0))
        self.player.query_position.return_value = True, 0
        engine._poll()
        self.assertEqual(engine._status.position, 61)
        engine._message(engine._bus, Mock(type=self.gst.MessageType.ASYNC_DONE, src=self.player))
        engine.on_seeked.assert_called_once_with(0)
        self.player.query_position.return_value = False, -1
        engine._finish_eos()
        self.finished.assert_called_once_with(False)
        self.assertEqual(engine._status.retry_position(61), 0)

    def test_unknown_duration_does_not_complete_on_demand(self):
        self.player.query_duration.return_value = False, -1
        self.engine._poll()
        self.engine._finish_eos()
        self.finished.assert_called_once_with(False)

    def test_live_eos_does_not_require_duration(self):
        self.engine._live_channel = True
        self.engine._finish_eos()
        self.finished.assert_called_once_with(True)
        self.player.query_duration.assert_not_called()

    def test_new_episode_discards_previous_timing(self):
        self.engine._poll()
        with patch.object(self.gst.ElementFactory, "make", side_effect=(Mock(), Mock())):
            self.engine.play("https://example.invalid/next")
        self.assertEqual((self.engine._status.position, self.engine._status.duration), (0, 0))
        self.assertEqual(self.engine._status.retry_position(22), 22)


class WindowTimingTest(test_gtk.GTKWindowTest):
    def test_early_eos_recovers_and_only_a_settled_finish_advances(self):
        from limegrove.playback import PlaybackStatus

        window = self.window
        window.playback_confirmed = True
        engine = window.player.engine
        episode = self.client.episode
        upcoming = replace(episode, pid="m0200002")
        self.state.record_progress(episode.pid, episode.title, 61, 120)
        with (
            patch.object(engine, "play") as play,
            patch.object(window.player, "inhibit"),
            patch.object(self.state, "clear_progress", wraps=self.state.clear_progress) as clear,
        ):
            window.play_episode(episode, (episode, upcoming))
            self.wait_for(lambda: play.call_count == 1)
            for count, paused in enumerate((False, True), start=2):
                engine._status = PlaybackStatus(width=320, paused=paused)
                player = pipeline(engine, 61, 120)
                engine._poll()
                if paused:
                    engine.seek(95)
                player.query_position.return_value = False, -1
                player.query_duration.return_value = False, -1
                engine._poll()
                engine._finish_eos()
                self.assertEqual(play.call_count, count)
                self.assertEqual(play.call_args.kwargs["start"], 61)
                self.assertEqual(play.call_args.kwargs["paused"], paused)
                self.assertEqual(window.player.item, episode)
                clear.assert_not_called()
                self.assertEqual(self.state.progress(episode.pid).position, 61)

            engine._status = PlaybackStatus(width=320)
            player = pipeline(engine, 118, 120)
            engine._poll()
            player.query_position.return_value = False, -1
            player.query_duration.return_value = False, -1
            engine._finish_eos()
            self.wait_for(lambda: play.call_count == 4)
            self.assertEqual(window.player.item, upcoming)
            clear.assert_called_once_with(episode.pid)
            self.assertIsNone(self.state.progress(episode.pid))
