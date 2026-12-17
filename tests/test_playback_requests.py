"""Exercise playback work ownership using the isolated GTK fixture."""

import threading
from concurrent.futures import CancelledError
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

import test_gtk

from limegrove.bbc_http import BBCError, BBCTransport, check_cancelled
from limegrove.subtitles import parse_captions

CUE = b"WEBVTT\n\n00:01.000 --> 00:04.000\nEarly\n\n00:05.000 --> 00:09.000\nCurrent\n"


class PlaybackRequestTest(test_gtk.GTKWindowTest):
    def setUp(self):
        super().setUp()
        self.window.playback_confirmed = True
        self.player = self.window.player
        self.player.inhibit = Mock()
        self.engine = self.player.engine
        self.engine.play = Mock()
        self.episode = self.client.episode
        self.result = self.client.resolve(self.episode.pid)
        self.captioned = replace(self.result, subtitles=("https://example.invalid/a.vtt",))

    def test_latest_request_bypasses_catalogue_and_retires_old_opens(self):
        gate = threading.Event()
        workers = set()
        started = []
        retired = []

        def stale():
            workers.add(threading.current_thread())
            started.append(True)
            try:
                while not gate.wait(0.01):
                    check_cancelled()
            except CancelledError:
                retired.append(True)
                raise
            return self.result

        try:
            for _ in range(4):
                self.window.work.submit(gate.wait, 5)
            for n in range(4):
                self.window.resolve_playback("Superseded", stale)
                self.wait_for(lambda n=n: len(started) > n)
            self.window.resolve_playback("Latest", lambda: self.result)
            self.wait_for(lambda: self.engine.play.called and len(retired) == 4)
            self.assertEqual(self.player.title, "Latest")
            self.assertLessEqual(len(workers), 2)
            self.engine.play.assert_called_once()
        finally:
            gate.set()

    def fake_pipeline(self, *args, **kwargs):
        from limegrove.playback import Gst, PlaybackStatus

        self.engine._player = Mock()
        self.engine._initial_preroll = False
        self.engine._status = PlaybackStatus(width=320, duration=120, position=6)
        self.engine._player.query_position.return_value = True, 6 * Gst.SECOND

    def test_replacement_retires_old_pipeline_before_waiting_for_sqlite(self):
        from limegrove.playback import PlaybackStatus

        self.window.play_episode(self.episode)
        self.wait_for(lambda: self.engine.play.called)
        self.player.update(PlaybackStatus(width=320, duration=120, position=61))
        old_retry, old_stream = self.player.retry, self.player.stream
        gate = threading.Event()
        self.window.storage.submit(gate.wait, 5)
        try:
            with patch.object(self.engine, "stop", wraps=self.engine.stop) as stop:
                self.window.play_episode(replace(self.episode, pid="m0999999"))
                stop.assert_called_once()
            self.assertFalse(self.player.active)
            self.assertIsNone(self.player.stream)
            old_retry(expired_stream=old_stream)
        finally:
            gate.set()
        self.wait_for(lambda: self.engine.play.call_count == 2)
        self.assertEqual(self.player.item.pid, "m0999999")
        self.assertEqual(self.state.progress(self.episode.pid).position, 61)

    def test_delayed_captions_use_current_position_and_respect_off(self):
        from limegrove.playback import PROGRAMME_CAPTIONS

        gate = threading.Event()
        self.engine.play.side_effect = self.fake_pipeline

        def delayed(_url):
            gate.wait(5)
            return CUE

        self.client.fetch_captions = delayed
        try:
            self.window.resolve_playback("Title", lambda: self.captioned, item=self.episode)
            self.wait_for(lambda: self.engine.play.called)
            self.engine.select_subtitle(PROGRAMME_CAPTIONS.index)
            self.assertIn("Loading", self.player.captions_label.get_text())
            gate.set()
            self.wait_for(lambda: self.player.captions_label.get_text() == "Current")
            gate.clear()
            self.player.retry()
            self.wait_for(lambda: self.engine.play.call_count == 2)
            self.engine.select_subtitle(None)
            gate.set()
            self.wait_for(lambda: self.player.captions is not None)
            self.assertIsNone(self.player.status.subtitle_index)
            self.assertFalse(self.player.captions_label.get_visible())
        finally:
            gate.set()

    def test_failed_requested_sidecar_reports_unavailability(self):
        from limegrove.playback import PROGRAMME_CAPTIONS

        self.engine.play.side_effect = self.fake_pipeline
        self.engine._show_subtitles = True
        self.client.fetch_captions = Mock(side_effect=BBCError("Unavailable"))
        with patch.object(self.window, "toast") as toast:
            self.window.resolve_playback("Title", lambda: self.captioned, item=self.episode)
            self.wait_for(lambda: toast.called)
            toast.assert_called_once_with("Couldn’t load programme captions.")
            self.assertNotIn(PROGRAMME_CAPTIONS, self.player.status.subtitle_tracks)
            self.assertFalse(self.player.captions_label.get_visible())

    def test_late_captions_leave_manual_embedded_selection_intact(self):
        from limegrove.playback import Gst, Track

        self.fake_pipeline()
        stream = Mock()
        stream.get_stream_id.return_value = "embedded"
        stream.get_stream_type.return_value = Gst.StreamType.TEXT
        self.engine._streams = [stream]
        self.engine._selected = {"embedded"}
        self.engine._update(subtitle_tracks=(Track(0, "Welsh", ("welsh", "cy")),))
        self.engine._subtitle_overlay = Mock()
        self.engine._subtitle_overlay.get_property.return_value = False
        self.engine._show_subtitles = True
        self.engine.expect_captions()
        self.engine._subtitle_overlay.set_property.assert_called_once_with("silent", True)
        self.engine.select_subtitle(0)
        self.engine.attach_captions(parse_captions(CUE))
        self.assertEqual(self.engine._status.subtitle_index, 0)
        self.assertEqual(self.engine._caption_text, "")

    def test_stop_and_replacement_discard_obsolete_captions(self):
        gate = threading.Event()
        started = threading.Event()

        def delayed(_url):
            started.set()
            gate.wait(5)
            return CUE

        self.client.fetch_captions = delayed
        self.engine.attach_captions = Mock()
        try:
            self.window.resolve_playback("A", lambda: self.captioned, item=self.episode)
            self.wait_for(started.is_set)
            self.window.resolve_playback("B", lambda: self.result, item=self.episode)
            self.wait_for(lambda: self.engine.play.call_count == 2)
            self.window.stop_playback()
            gate.set()
            self.window.caption_work.submit(lambda: None).result(timeout=2)
            self.wait_for(lambda: not self.window.playback_open)
            self.engine.attach_captions.assert_not_called()
        finally:
            gate.set()

    def test_close_cancels_slow_read_and_drains_progress(self):
        from limegrove.playback import PlaybackStatus

        started = threading.Event()
        gate = threading.Event()

        class Slow(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                started.set()
                gate.wait(5)

            def log_message(self, *args):
                pass

        transport = BBCTransport(timeout=5, allow_loopback=True)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.client.fetch_captions = lambda _: transport.get(
            f"http://127.0.0.1:{server.server_port}/"
        )
        try:
            self.window.resolve_playback("Title", lambda: self.captioned, item=self.episode)
            self.wait_for(started.is_set)
            pending = self.window.caption_pending
            self.player.update(PlaybackStatus(width=320, position=61, duration=120))
            self.window.on_close()
            with self.assertRaises(CancelledError):
                pending.result(timeout=2)
            self.window.storage.shutdown(wait=True)
            self.assertEqual(self.state.progress(self.episode.pid).position, 61)
        finally:
            gate.set()
            server.shutdown()
            server.server_close()
