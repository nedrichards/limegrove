"""Controlled timing failures at the playback engine and GTK storage boundary."""

import os
import sqlite3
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

    def test_late_position_retry_is_cancelled_by_another_seek_or_stop(self):
        engine = self.engine
        engine.pause()
        engine._poll()
        engine.on_seeked = Mock()
        done = Mock(type=self.gst.MessageType.ASYNC_DONE, src=self.player)
        self.player.query_position.return_value = False, -1
        self.assertTrue(engine.seek(17))
        engine._message(engine._bus, done)
        self.assertIsNotNone(engine._seek_readback)
        self.assertTrue(engine.seek(25))
        self.assertIsNone(engine._seek_readback)
        engine._message(engine._bus, done)
        self.assertIsNotNone(engine._seek_readback)
        engine.stop()
        self.assertIsNone(engine._seek_readback)
        engine.on_seeked.assert_not_called()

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

    def test_pause_suspends_timer_and_resume_resets_stall_watchdog(self):
        engine = self.engine
        engine._sync_polling()
        self.assertIsNotNone(engine._timer)
        engine.pause()
        self.assertIsNone(engine._timer)
        engine._last_video_activity = 0
        engine.resume()
        self.assertIsNotNone(engine._timer)
        self.assertTrue(engine._poll())
        self.finished.assert_not_called()
        engine.stop()
        self.assertIsNone(engine._timer)

    def test_new_episode_discards_previous_timing(self):
        self.engine._poll()
        with patch.object(self.gst.ElementFactory, "make", side_effect=(Mock(), Mock())):
            self.engine.play("https://example.invalid/next")
        self.assertEqual((self.engine._status.position, self.engine._status.duration), (0, 0))
        self.assertEqual(self.engine._status.retry_position(22), 22)


class WindowTimingTest(test_gtk.GTKWindowTest):
    def test_paused_resume_reads_duration_after_delayed_position(self):
        from limegrove.playback import Gst, PlaybackStatus

        engine = self.window.player.engine
        player = pipeline(engine, 0, 120)
        engine._initial_preroll = True
        engine._status = PlaybackStatus(paused=True, seeking=True, seek_target=61)
        done = Mock(type=Gst.MessageType.ASYNC_DONE, src=player)
        engine._message(engine._bus, done)
        self.assertEqual(player.seek_simple.call_args.args[2], 61 * Gst.SECOND)
        player.query_position.return_value = False, -1
        engine._message(engine._bus, done)
        self.assertTrue(engine._status.seeking)
        player.query_position.return_value = True, 61 * Gst.SECOND
        self.wait_for(lambda: not engine._status.seeking)
        self.assertEqual((engine._status.position, engine._status.duration), (61, 120))
        self.assertIsNone(engine._timer)

    def test_drag_arrows_and_mpris_share_one_queued_seek(self):
        from gi.repository import Gdk

        from limegrove.playback import Gst

        view = self.window.player
        episode = self.client.episode
        view.prepare(episode.title, episode, ())
        self.window.show_player()
        self.wait_for(view.video.get_mapped)
        self.assertTrue(view.video.grab_focus())
        view.active = True
        engine = view.engine
        player = pipeline(engine, 61, 120)
        engine.on_seeked = Mock()
        engine.pause()
        engine._poll()
        done = Mock(type=Gst.MessageType.ASYNC_DONE, src=player)
        for target in range(1, 51):
            view.timeline.emit("change-value", self.Gtk.ScrollType.JUMP, float(target))
        self.assertEqual(view.timeline.get_value(), 50)
        for _ in range(2):
            self.assertTrue(view.keyboard(None, Gdk.KEY_Right, 0, Gdk.ModifierType(0)))
        self.assertEqual(view.timeline.get_value(), 70)
        view.media_controls._seek("Seek", (2_000_000,))
        self.assertEqual(view.timeline.get_value(), 72)
        self.assertEqual(view.media_controls._player["Position"].unpack(), 61_000_000)
        self.assertEqual(player.seek_simple.call_count, 1)
        engine._message(engine._bus, done)
        engine.on_seeked.assert_not_called()
        self.assertEqual(player.seek_simple.call_count, 2)
        self.assertEqual(player.seek_simple.call_args.args[2], 72 * Gst.SECOND)
        player.query_position.return_value = False, -1
        engine._message(engine._bus, done)
        engine.on_seeked.assert_not_called()
        self.assertTrue(view.status.seeking)
        player.query_position.return_value = True, 72 * Gst.SECOND
        self.wait_for(lambda: engine.on_seeked.called)
        engine.on_seeked.assert_called_once_with(72)
        self.assertTrue(view.status.paused)
        self.assertFalse(view.status.seeking)
        self.assertEqual(view.media_controls._player["Position"].unpack(), 72_000_000)

    def test_duplicate_checkpoints_retry_and_close_drains_storage_under_lock(self):
        from limegrove.playback import PlaybackStatus

        view = self.window.player
        episode = self.client.episode
        view.prepare(episode.title, episode, ())
        view.active = True
        view.status = PlaybackStatus(position=61, duration=120, paused=True)
        with patch.object(
            self.state, "record_progress", wraps=self.state.record_progress
        ) as record:
            record.side_effect = sqlite3.OperationalError("locked")
            view.checkpoint(force=True)
            self.window.storage.submit(lambda: None).result(timeout=2)
            record.side_effect = None
            for _ in range(3):
                view.checkpoint(force=True)
            self.window.storage.submit(lambda: None).result(timeout=2)
            self.assertEqual(record.call_count, 2)
            self.assertEqual(self.state.progress(episode.pid).position, 61)
            self.window.stop_playback()
            self.window.storage.submit(lambda: None).result(timeout=2)
            self.assertEqual(record.call_count, 2)
            view.prepare(episode.title, episode, ())
            view.active = True
            view.status = PlaybackStatus(position=83, duration=120, paused=True)
            with sqlite3.connect(self.state.path) as db:
                db.execute("BEGIN IMMEDIATE")
                self.window.on_close()
                self.assertEqual(self.state.progress(episode.pid).position, 61)
            db.close()
            self.window.storage.shutdown(wait=True)
            self.assertEqual(self.state.progress(episode.pid).position, 83)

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
