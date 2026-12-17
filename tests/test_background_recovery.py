"""Automatic stream changes must leave the viewer's browsing context intact."""

from dataclasses import replace
from unittest.mock import patch

from test_gtk import GTKWindowTest

from limegrove.bbc import Playback, Stream


class BackgroundRecoveryTest(GTKWindowTest):
    def setUp(self):
        super().setUp()
        self.window.playback_confirmed = True
        self.player = self.window.player
        self.play = self.enterContext(patch.object(self.player.engine, "play"))
        self.enterContext(patch.object(self.player, "inhibit"))

    def test_search_survives_expiry_autoplay_and_failure(self):
        from limegrove.playback import PlaybackStatus

        window, player = self.window, self.player
        episode = self.client.episode
        upcoming = replace(episode, pid="m0333333", title="Next Episode")
        window.play_episode(episode, (episode, upcoming))
        self.wait_for(lambda: self.play.call_count == 1)
        self.assertTrue(window.navigation.pop())
        window.open_search()
        search = window.navigation.get_visible_page()
        entry = next(w for w in self.widgets() if isinstance(w, self.Gtk.SearchEntry))
        entry.grab_focus()
        entry.set_text("Ocean")
        self.wait_for(lambda: self.has_label(episode.title))
        focus = window.get_focus()
        self.assertIsNotNone(focus)

        def check_search():
            self.assertIs(window.navigation.get_visible_page(), search)
            self.assertIs(window.navigation.get_previous_page(search), window.root_page)
            self.assertEqual(entry.get_text(), "Ocean")
            self.assertIs(window.get_focus(), focus)
            self.assertTrue(window.playback_bar.get_visible())

        player.stream = replace(player.stream, expires="2000-01-01T00:00:00Z")
        player.update(PlaybackStatus(width=320, position=61, duration=120, error="Expired"))
        player.finished(False)
        self.wait_for(lambda: self.play.call_count == 2)
        self.assertEqual(self.play.call_args.kwargs["start"], 61)
        check_search()
        player.finished(True)
        self.wait_for(lambda: self.play.call_count == 3)
        self.assertEqual(player.item, upcoming)
        check_search()
        player.update(PlaybackStatus(error="Denied", access_denied=True))
        player.finished(False)
        check_search()
        self.assertIn("Playback unavailable", window.background_title.get_label())
        window.background_open.emit("clicked")
        self.assertIs(window.navigation.get_visible_page(), player.page)
        self.assertTrue(self.has_label("Playback Unavailable"))
        window.stop_playback()
        self.assertIs(window.navigation.get_visible_page(), search)
        self.assertEqual(entry.get_text(), "Ocean")

    def test_standard_fallback_preserves_scrolled_details_above_player(self):
        from limegrove.playback import PlaybackStatus

        window, player = self.window, self.player
        window.set_default_size(360, 420)
        episode = self.client.episode
        stream = Stream("https://example.invalid/uhd", "dash", version_pid=episode.versions[0].pid)
        standard = Stream("https://example.invalid/standard", "hls")
        with (
            patch.object(
                self.client,
                "resolve",
                return_value=Playback((), (stream,), selector="authenticated-uhd"),
            ),
            patch.object(
                self.client, "resolve_after_uhd_failure", return_value=Playback((), (standard,))
            ),
        ):
            window.play_episode(episode)
            self.wait_for(lambda: self.play.called)
            window.open_programme(episode)
            details = window.navigation.get_visible_page()
            self.wait_for(lambda: self.has_label(episode.synopsis))
            label = next(
                w
                for w in self.widgets()
                if isinstance(w, self.Gtk.Label) and w.get_label() == episode.synopsis
            )
            adjustment = label.get_ancestor(self.Gtk.ScrolledWindow).get_vadjustment()
            self.wait_for(lambda: adjustment.get_upper() > adjustment.get_page_size() + 20)
            adjustment.set_value(20)
            focus = window.get_focus()
            player.update(
                PlaybackStatus(width=3840, position=42, duration=120, error="Interrupted")
            )
            player.finished(False)
            self.wait_for(lambda: self.play.call_count == 2)
            self.assertEqual(self.play.call_args.args, (standard.url,))
            self.assertIs(window.navigation.get_visible_page(), details)
            self.assertIs(window.navigation.get_previous_page(details), player.page)
            self.assertIs(window.get_focus(), focus)
            self.assertEqual(adjustment.get_value(), 20)
            window.stop_playback()
            self.assertIs(window.navigation.get_visible_page(), details)
            self.assertIs(window.navigation.get_previous_page(details), window.root_page)

    def test_autoplay_removes_completed_episode_from_visible_home(self):
        window = self.window
        episode = self.client.episode
        upcoming = replace(episode, pid="m0333333")
        self.state.record_progress(episode.pid, episode.title, 42, 120)
        window.play_episode(episode, (episode, upcoming))
        self.wait_for(lambda: self.play.called)
        self.assertTrue(window.navigation.pop())
        self.wait_for(lambda: window.home_history.active == episode.pid)
        self.player.finished(True)
        self.wait_for(lambda: self.play.call_count == 2)
        self.wait_for(lambda: not window.home_history.entries)
        self.assertIs(window.navigation.get_visible_page(), window.root_page)
