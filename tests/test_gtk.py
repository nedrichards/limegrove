"""Exercise GTK navigation and accessible controls with a local catalogue fixture."""

import os
import sqlite3
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, call, patch

from limegrove.bbc import (
    BBCError,
    Category,
    LiveChannel,
    Playback,
    Programme,
    SkipSegment,
    Stream,
    UHDFallback,
    Version,
)
from limegrove.identity_store import UHDIdentityStore
from limegrove.storage import State


class FixtureBBC:
    episode = Programme(
        "m0123456",
        "Ocean Fixture",
        "The description of the episode.",
        subtitle="1. Over the Ocean",
        uhd=True,
        parent_pid="m0654321",
        versions=(Version("m0222222", "original"), Version("m0333333", "audio-described")),
    )

    def __init__(self):
        self.searches = []
        self.uhd_identity_configured = False

    def set_imported_uhd_selector(self, selector):
        self.uhd_identity_configured = selector is not None

    def featured(self):
        return (self.episode,)

    def uhd(self):
        return (self.episode,)

    def fetch_artwork(self, _item):
        return None

    def categories(self):
        return (
            Category("documentaries", "Documentaries"),
            Category("drama-and-soaps", "Drama & Soaps"),
            Category("new-genre", "New Genre"),
        )

    def collections(self):
        return (Category("nature", "Nature"),)

    def category_page(self, _category, _page=1):
        return (self.episode,), None

    def collection(self, _collection):
        return (self.episode,)

    def search(self, query):
        self.searches.append(query)
        if query == "unavailable":
            raise BBCError("The fixture is unavailable.")
        return (self.episode,) if query.casefold() == "ocean" else ()

    def programme(self, reference):
        return self.episode

    def episodes(self, _pid, **_options):
        return (self.episode,)

    def resolve(self, _pid, *, version_pid=None):
        return Playback(
            self.episode.versions,
            tuple(
                Stream(f"https://stream.example.invalid/{name}", "hls")
                for name in ("first", "second", "third")
            ),
        )

    def resolve_after_uhd_failure(self, pid, *, version_pid):
        return replace(
            self.resolve(pid, version_pid=version_pid), uhd_fallback=UHDFallback.PLAYBACK_FAILED
        )

    def live_channels(self):
        return (
            LiveChannel("bbc_one_london", "BBC One"),
            LiveChannel("cbbc", "CBBC"),
            LiveChannel("new_channel", "New Channel"),
        )

    def live_specials(self):
        return (LiveChannel("red_button_one", "Red Button One", "Special Event"),)


def descendants(widget):
    yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from descendants(child)
        child = child.get_next_sibling()


@unittest.skipUnless(os.environ.get("LIMEGROVE_UI_TESTS") == "1", "requires GTK")
class GTKWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from gi.repository import Gio, GLib

        from limegrove.ui import Adw, Gtk, Limegrove

        cls.Adw, cls.Gtk, cls.GLib, cls.Gio = Adw, Gtk, GLib, Gio
        cls.app_type = Limegrove

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = State(Path(directory.name) / "state.sqlite3")
        self.client = FixtureBBC()
        self.identity_store = Mock(spec=UHDIdentityStore)
        self.identity_store.load.return_value = None
        self.identity_store.clear.return_value = None
        self.app = self.app_type(
            lambda: self.client, lambda: self.state, lambda: self.identity_store
        )
        self.app.set_application_id(f"com.nedrichards.Limegrove.{self._testMethodName}")
        self.app.set_flags(self.Gio.ApplicationFlags.NON_UNIQUE)
        self.assertTrue(self.app.register(None))
        self.app.activate()
        self.window = self.app.get_active_window()

        def close_window():
            self.window.on_close()
            self.window.destroy()

        self.addCleanup(close_window)
        self.wait_for(lambda: self.window.licence_saved is not None)

    def wait_for(self, condition):
        context = self.GLib.MainContext.default()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            while context.pending():
                context.iteration(False)
            if condition():
                return
            time.sleep(0.01)
        self.fail("GTK did not reach the expected state")

    def widgets(self, node=None):
        return descendants(node or self.window.navigation.get_visible_page())

    def has_label(self, text, node=None):
        return any(
            isinstance(widget, self.Gtk.Label) and widget.get_label() == text
            for widget in self.widgets(node)
        )

    def key_controller(self, widget, phase=None):
        phase = phase or self.Gtk.PropagationPhase.BUBBLE
        controllers = widget.observe_controllers()
        return next(
            item
            for i in range(controllers.get_n_items())
            if isinstance(item := controllers.get_item(i), self.Gtk.EventControllerKey)
            and item.get_propagation_phase() == phase
        )


class GTKTest(GTKWindowTest):
    def test_discovery_detail_artwork_layout_and_special_stream(self):
        self.wait_for(lambda: self.has_label(self.client.episode.title))
        featured = next(
            item
            for item in self.widgets()
            if isinstance(item, self.Gtk.Label) and item.get_label() == "Featured"
        )
        self.assertEqual(featured.get_accessible_role(), self.Gtk.AccessibleRole.HEADING)
        frame = next(item for item in self.widgets() if isinstance(item, self.Gtk.AspectFrame))
        self.assertGreater(frame.get_size_request().height, 0)
        self.window.open_programme(self.client.episode)
        self.wait_for(lambda: self.has_label("The description of the episode."))
        self.assertTrue(self.has_label("1. Over the Ocean"))
        self.assertTrue(
            any(
                isinstance(widget, self.Gtk.MenuButton)
                and widget.get_tooltip_text() == "Choose Episode Version"
                for widget in self.widgets()
            )
        )
        self.window.navigation.pop()
        self.window.stack.set_visible_child_name("live")
        self.wait_for(lambda: self.has_label("Red Button One"))
        self.assertTrue(self.has_label("Special Event"))
        live = self.window.bodies["live"]
        tiles = [
            widget
            for widget in self.widgets(live)
            if isinstance(widget, self.Gtk.Button) and widget.has_css_class("live-tile")
        ]
        self.assertTrue(self.has_label("1", tiles[0]))
        self.assertTrue(self.has_label("BBC One", tiles[0]))
        self.assertTrue(tiles[1].get_child().get_first_child().has_css_class("channel-badge"))
        self.assertIsNone(tiles[1].get_child().get_first_child().get_next_sibling())
        self.assertEqual(
            tiles[2].get_child().get_first_child().get_icon_name(), "video-display-symbolic"
        )
        self.assertTrue(self.has_label("Red", tiles[3]))

    def test_live_badge_spacing_and_two_columns_at_minimum_width(self):
        self.window.set_default_size(360, 600)
        with patch.object(
            self.client,
            "live_channels",
            return_value=(LiveChannel("bbc_one", "BBC One"), LiveChannel("bbc_two", "BBC Two")),
        ):
            self.window.stack.set_visible_child_name("live")
            body = self.window.live_channels_body
            self.wait_for(lambda: self.has_label("BBC Two", body))

        one, two = (
            widget
            for widget in self.widgets(body)
            if isinstance(widget, self.Gtk.Button) and widget.has_css_class("live-tile")
        )
        self.wait_for(
            lambda: (
                self.window.compact_layout
                and self.window.get_width() == 360
                and two.get_width() > 0
            )
        )
        valid, one_bounds = one.compute_bounds(self.window)
        self.assertTrue(valid)
        valid, two_bounds = two.compute_bounds(self.window)
        self.assertTrue(valid)
        self.assertEqual(one_bounds.get_y(), two_bounds.get_y())
        self.assertLessEqual(two_bounds.get_x() + two_bounds.get_width(), 360)
        badge = two.get_child().get_first_child()
        title = badge.get_next_sibling()
        _, badge_bounds = badge.compute_bounds(two)
        _, title_bounds = title.compute_bounds(two)
        self.assertGreaterEqual(
            title_bounds.get_y() - badge_bounds.get_y() - badge_bounds.get_height(), 10
        )

    def test_compact_home_appends_catalogue_cards_on_scroll(self):
        self.wait_for(lambda: self.has_label(self.client.episode.title))
        self.window.set_default_size(480, 600)
        self.wait_for(lambda: self.window.compact_layout and self.window.get_width() == 480)
        self.window.render_home(
            tuple(replace(self.client.episode, pid=f"m{index:07d}") for index in range(60))
        )
        grid = next(widget for widget in self.widgets() if isinstance(widget, self.Gtk.FlowBox))
        self.wait_for(grid.get_mapped)
        self.assertEqual(grid.get_min_children_per_line(), 1)
        self.assertIsNotNone(grid.get_child_at_index(23))
        self.assertIsNone(grid.get_child_at_index(24))

        adjustment = grid.get_ancestor(self.Gtk.ScrolledWindow).get_vadjustment()
        self.wait_for(lambda: adjustment.get_upper() > adjustment.get_page_size())
        adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())
        self.wait_for(lambda: grid.get_child_at_index(24) is not None)
        self.window.show_player()
        self.wait_for(self.window.player.fullscreen_button.get_mapped)
        self.assertEqual(self.window.get_width(), 480)

    def test_catalogue_focus_lands_on_named_card_buttons(self):
        self.wait_for(lambda: self.has_label(self.client.episode.title))
        first = self.client.episode
        second = replace(first, pid="m0777777", subtitle="2. Under the Ocean")
        self.window.render_home((first, second))
        grid = next(widget for widget in self.widgets() if isinstance(widget, self.Gtk.FlowBox))
        self.wait_for(lambda: grid.get_mapped() and grid.get_width() > 0)
        first_card = grid.get_child_at_index(0).get_child()
        second_card = grid.get_child_at_index(1).get_child()
        self.assertTrue(grid.child_focus(self.Gtk.DirectionType.TAB_FORWARD))
        self.assertIs(self.window.get_focus(), first_card)
        self.assertTrue(
            self.Gtk.test_accessible_has_property(first_card, self.Gtk.AccessibleProperty.LABEL)
        )
        self.assertEqual(first_card.get_accessible_role(), self.Gtk.AccessibleRole.BUTTON)
        self.assertEqual(
            first_card.get_child().get_accessible_role(), self.Gtk.AccessibleRole.PRESENTATION
        )
        self.assertTrue(grid.child_focus(self.Gtk.DirectionType.TAB_FORWARD))
        self.assertIs(self.window.get_focus(), second_card)

        grid.emit("move-cursor", self.Gtk.MovementStep.VISUAL_POSITIONS, -1, False, False)
        self.assertIs(self.window.get_focus(), first_card)
        self.assertTrue(first_card.activate())
        self.wait_for(lambda: self.has_label("The description of the episode."))

    def test_category_page_retries_with_load_more_after_an_automatic_fetch_fails(self):
        self.window.set_default_size(480, 600)
        self.wait_for(lambda: self.window.compact_layout and self.window.get_width() == 480)
        requests = []
        items = tuple(replace(self.client.episode, pid=f"m{index:07d}") for index in range(25))

        def fetch(_category_id, page=1):
            requests.append(page)
            if page == 1:
                return items[:24], 2
            if requests.count(2) == 1:
                raise BBCError("Temporary failure.")
            return items[24:], None

        self.window.open_collection(fetch, Category("fixture", "Fixture"), paged=True)
        self.wait_for(
            lambda: any(isinstance(widget, self.Gtk.FlowBox) for widget in self.widgets())
        )
        page = self.window.navigation.get_visible_page()
        grid = next(widget for widget in self.widgets() if isinstance(widget, self.Gtk.FlowBox))
        more = next(
            widget
            for widget in self.widgets()
            if isinstance(widget, self.Gtk.Button) and widget.get_label() == "Load More"
        )
        self.assertFalse(more.get_visible())
        adjustment = grid.get_ancestor(self.Gtk.ScrolledWindow).get_vadjustment()
        self.wait_for(lambda: adjustment.get_upper() > adjustment.get_page_size())
        adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())
        self.wait_for(more.get_visible)
        self.assertEqual(requests, [1, 2])
        self.assertIsNone(grid.get_child_at_index(24))

        self.assertTrue(self.has_label("Temporary failure."))
        self.assertTrue(more.grab_focus())
        more.emit("clicked")
        self.wait_for(lambda: grid.get_child_at_index(24) is not None and not more.get_visible())
        self.assertTrue(grid.get_child_at_index(24).get_child().has_focus())
        self.assertEqual(requests, [1, 2, 2])
        self.assertIsNone(grid.get_child_at_index(25))
        self.assertIs(self.window.navigation.get_visible_page(), page)

    def test_category_advances_past_empty_and_duplicate_pages(self):
        episode = self.client.episode
        final = replace(episode, pid="m0000002", title="Later Programme")
        pages = {1: ((), 2), 2: ((episode,), 3), 3: ((episode,), 4), 4: ((final,), None)}

        def page(_category, number=1):
            return pages[number]

        getter = Mock(side_effect=page)
        self.window.open_collection(getter, Category("drama", "Drama"), paged=True)
        self.wait_for(lambda: self.has_label(final.title))
        self.assertEqual(
            [entry.args for entry in getter.call_args_list],
            [
                ("drama",),
                ("drama", 2),
                ("drama", 3),
                ("drama", 4),
            ],
        )

    def test_uhd_cards_fetch_artwork_for_listings_without_an_image_url(self):
        programme = Programme("m0444444", "UHD Fixture", kind="programme", uhd=True)
        from gi.repository import GdkPixbuf

        image = b"fixture image"
        pixbuf = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 1, 1)
        pixbuf.fill(0x748F87FF)
        # The private display session in CI has no Glycin loader portal.
        with (
            patch.object(self.client, "uhd", return_value=(programme,)),
            patch.object(self.client, "fetch_artwork", return_value=image) as fetch,
            patch.object(
                GdkPixbuf.Pixbuf, "new_from_stream_at_scale", return_value=pixbuf
            ) as decode,
        ):
            self.window.stack.set_visible_child_name("uhd")
            self.wait_for(lambda: self.has_label("UHD Fixture"))
            self.wait_for(lambda: any(call.args == (programme,) for call in fetch.call_args_list))
            self.wait_for(
                lambda: any(
                    isinstance(widget, self.Gtk.Picture) and widget.get_paintable() is not None
                    for widget in self.widgets(self.window.bodies["uhd"])
                )
            )
            fetch.assert_any_call(programme)
            decode.assert_called()

    def test_artwork_cancels_unmapped_cards_and_reuses_scaled_decode(self):
        from gi.repository import GdkPixbuf

        self.wait_for(lambda: self.has_label("Featured"))
        hold = threading.Event()
        old = tuple(
            replace(self.client.episode, pid=f"m{i:07d}", title=f"Old {i}") for i in range(24)
        )
        new = replace(self.client.episode, image_url="https://example.invalid/art.jpg", title="New")
        same_art = replace(new, pid="m9999999", title="Also New")
        started = []
        decode_calls = []
        pixbuf = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 156, 88)

        def fetch(item):
            started.append(item)
            if item in old:
                hold.wait(3)
                return None
            return b"artwork"

        def decode(_stream, width, _height, _aspect, _cancellable):
            decode_calls.append((threading.current_thread(), width))
            return pixbuf

        def ready():
            pictures = [widget for widget in self.widgets() if isinstance(widget, self.Gtk.Picture)]
            return len(pictures) == 2 and all(picture.get_paintable() for picture in pictures)

        with (
            patch.object(self.client, "fetch_artwork", fetch),
            patch.object(GdkPixbuf.Pixbuf, "new_from_stream_at_scale", decode),
        ):
            try:
                self.window.render_home(old)
                self.wait_for(lambda: len(started) == 4)
                self.window.render_home((new, same_art))
            finally:
                hold.set()
            self.wait_for(ready)
            self.assertEqual(started[4:], [new])
            self.assertEqual(len(decode_calls), 1)
            thread, width = decode_calls[0]
            self.assertIsNot(thread, threading.main_thread())
            self.assertEqual(width, 156 * self.window.get_scale_factor())
            self.window.render_home((same_art, new))
            self.wait_for(ready)
            self.assertEqual(started[4:], [new])

    def test_search_direct_link_empty_and_error(self):
        self.window.open_search()
        search = next(
            widget for widget in self.widgets() if isinstance(widget, self.Gtk.SearchEntry)
        )
        for query, expected in (
            ("Ocean", "Ocean Fixture"),
            ("none", "No Results"),
            ("unavailable", "Search Unavailable"),
        ):
            search.set_text(query)
            search.emit("activate")
            self.wait_for(lambda expected=expected: self.has_label(expected))
        link = "https://www.bbc.co.uk/iplayer/episode/m0123456/ocean-fixture"
        search.set_text(link)
        search.emit("activate")
        self.wait_for(lambda: self.has_label("Ocean Fixture"))
        self.assertNotIn(link, self.client.searches)

    def test_search_rejects_private_links_and_renders_titles_literally(self):
        self.window.open_search()
        search = next(w for w in self.widgets() if isinstance(w, self.Gtk.SearchEntry))
        with patch.object(self.client, "programme", return_value=self.client.episode) as detail:
            for query in ("https:/", "https://example.invalid/invite?key=synthetic"):
                search.set_text(query)
                self.assertTrue(self.has_label("Unsupported Link"))
                search.emit("activate")
                self.assertTrue(self.has_label("Unsupported Link"))
            detail.assert_not_called()
            self.assertEqual(self.client.searches, [])
            search.set_text("https://bbc.com/iplayer/episode/m0123456/title?q=synthetic#part")
            self.wait_for(lambda: self.has_label(self.client.episode.title))
            detail.assert_called_once_with("https://www.bbc.co.uk/iplayer/episode/m0123456")
        for title in ("Tom & Jerry", "<b>Programme</b>", "1 < 2 > 0"):
            search.set_text(title)
            self.wait_for(
                lambda title=title: any(
                    isinstance(w, self.Gtk.Label)
                    and w.get_text() == f"No programmes found for “{title}”."
                    for w in self.widgets()
                )
            )

    def test_browse_search_and_category_navigation(self):
        self.window.stack.set_visible_child_name("browse")
        browse = self.window.bodies["browse"]
        self.wait_for(lambda: self.has_label("Documentaries", browse) and browse.get_mapped())
        from gi.repository import Gdk

        from limegrove.ui import CATEGORY_ICONS

        theme = self.Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
        for icon in CATEGORY_ICONS.values():
            with self.subTest(icon=icon):
                self.assertTrue(theme.has_icon(icon))
        icons = [
            widget.get_icon_name()
            for widget in self.widgets(browse)
            if isinstance(widget, self.Gtk.Image)
        ]
        self.assertEqual(
            icons,
            [
                "camera-video-symbolic",
                "limegrove-theatre-symbolic",
                "view-grid-symbolic",
                "folder-symbolic",
            ],
        )
        self.window.open_search()
        self.assertIs(self.window.navigation.get_visible_page(), self.window.root_page)
        search = self.window.browse_search
        search.set_text("Ocean")
        results = browse.get_parent().get_child_by_name("results")
        self.wait_for(lambda: self.has_label(self.client.episode.title, results))
        card = next(
            widget for widget in self.widgets(results) if isinstance(widget, self.Gtk.Button)
        )
        card.emit("clicked")
        self.wait_for(lambda: self.has_label(self.client.episode.synopsis))
        self.window.navigation.pop()
        self.assertEqual(search.get_text(), "Ocean")
        self.assertTrue(self.has_label(self.client.episode.title, results))
        search.emit("stop-search")
        self.assertEqual(search.get_text(), "")
        self.assertIs(browse.get_parent().get_visible_child(), browse)
        category = next(
            widget
            for widget in self.widgets(browse)
            if isinstance(widget, self.Gtk.Button) and self.has_label("Documentaries", widget)
        )
        category.emit("clicked")
        self.wait_for(lambda: self.has_label(self.client.episode.title))

    def test_ambiguous_title_falls_back_to_search_but_explicit_link_does_not(self):
        self.window.stack.set_visible_child_name("browse")
        search = self.window.browse_search
        result = replace(self.client.episode, title="Sherlock Fixture")
        with (
            patch.object(
                self.client, "programme", side_effect=BBCError("Missing", status=404)
            ) as detail,
            patch.object(self.client, "search", return_value=(result,)) as lookup,
        ):
            search.set_text("sherlock")
            self.wait_for(lambda: self.has_label(result.title))
            detail.assert_called_once_with("sherlock")
            lookup.assert_called_once_with("sherlock")
            search.set_text("https://www.bbc.co.uk/iplayer/episode/m0123456")
            self.wait_for(lambda: self.has_label("Search Unavailable"))
            self.assertEqual(detail.call_count, 2)
            lookup.assert_called_once()

    def test_search_supersedes_queued_work_without_starving_detail_requests(self):
        self.window.stack.set_visible_child_name("browse")
        self.wait_for(lambda: self.has_label("Categories"))
        hold = threading.Event()
        started = []

        def lookup(query):
            started.append(query)
            if query.startswith("running"):
                hold.wait(5)
            return (replace(self.client.episode, title=query),)

        search = self.window.browse_search
        with (
            patch.object(self.client, "search", lookup),
            patch.object(
                self.window.search_work, "submit", wraps=self.window.search_work.submit
            ) as submit,
        ):
            try:
                search.set_text("running one")
                self.wait_for(lambda: len(started) == 1)
                search.set_text("running two")
                self.wait_for(lambda: len(started) == 2)
                search.set_text("obsolete queued search")
                self.wait_for(lambda: submit.call_count == 3)
                search.set_text("latest search")
                self.wait_for(lambda: submit.call_count == 4)
                self.window.open_programme(self.client.episode)
                self.wait_for(lambda: self.has_label(self.client.episode.synopsis))
                self.window.navigation.pop()
            finally:
                hold.set()
            self.wait_for(lambda: self.has_label("latest search"))
            self.assertEqual(started, ["running one", "running two", "latest search"])

    def test_continue_watching_loads_while_featured_is_pending(self):
        self.wait_for(lambda: self.has_label("Featured"))
        episode = self.client.episode
        self.state.record_progress(episode.pid, episode.title, 30, 120)
        release = threading.Event()

        def featured():
            release.wait(3)
            return ()

        with patch.object(self.client, "featured", featured):
            try:
                self.window.loaded.discard("home")
                self.window.section_changed()
                self.window.refresh_continue()
                self.wait_for(lambda: self.has_label("Resume at 0:30", self.window.continue_body))
                self.assertFalse(self.has_label("Featured"))
            finally:
                release.set()

    def test_live_specials_refresh_on_reentry_and_at_the_event_end(self):
        now = datetime.now(UTC)
        first = LiveChannel(
            "red_button_one", "Red Button One", "First Event", now + timedelta(seconds=1)
        )
        second = replace(first, event="Second Event", ends_at=now + timedelta(minutes=2))
        third = replace(second, event="Third Event")
        with (
            patch.object(self.client, "live_specials", side_effect=[(first,), (second,), (third,)]),
            patch.object(self.client, "live_channels", wraps=self.client.live_channels) as channels,
        ):
            self.window.stack.set_visible_child_name("live")
            self.wait_for(lambda: self.has_label(first.event))
            self.wait_for(lambda: self.has_label(second.event))
            self.assertFalse(self.has_label(first.event))
            self.window.stack.set_visible_child_name("home")
            self.window.stack.set_visible_child_name("live")
            self.wait_for(lambda: self.has_label(third.event))
            self.assertFalse(self.has_label(second.event))
            channels.assert_called_once()

    def test_detail_actions_and_partial_episodes_survive_a_later_page_failure(self):
        episode = self.client.episode
        programme = Programme(
            episode.parent_pid, episode.title, synopsis="Series synopsis", kind="programme"
        )
        release = threading.Event()

        def episodes(_pid, *, on_partial, cancelled):
            self.assertFalse(cancelled())
            on_partial((episode,))
            release.wait(3)
            raise BBCError("A later page is unavailable.")

        with (
            patch.object(self.client, "programme", return_value=programme),
            patch.object(self.client, "episodes", episodes),
        ):
            try:
                self.window.open_programme(programme)
                self.wait_for(lambda: self.has_label(programme.synopsis) and self.has_label("Play"))
                self.assertFalse(self.has_label("Couldn’t Load All Episodes"))
            finally:
                release.set()
            self.wait_for(lambda: self.has_label("Couldn’t Load All Episodes"))
            self.assertTrue(self.has_label("Play"))
            self.assertTrue(self.has_label("Episodes"))

    def test_save_stays_responsive_under_lock_and_updates_the_previous_page(self):
        episode = self.client.episode
        programme = Programme(
            episode.parent_pid, episode.title, synopsis="Series synopsis", kind="programme"
        )

        def bookmark(page):
            return next(
                (
                    widget
                    for widget in self.widgets(page)
                    if isinstance(widget, self.Gtk.ToggleButton)
                    and widget.has_css_class("detail-action")
                ),
                None,
            )

        with patch.object(self.client, "programme", side_effect=[programme, episode]):
            self.window.open_programme(programme)
            series_page = self.window.navigation.get_visible_page()
            self.wait_for(
                lambda: (save := bookmark(series_page)) is not None and save.get_sensitive()
            )
            self.window.open_programme(episode)
            episode_page = self.window.navigation.get_visible_page()
            self.wait_for(
                lambda: (save := bookmark(episode_page)) is not None and save.get_sensitive()
            )
            save = bookmark(episode_page)

            conn = sqlite3.connect(self.state.path)
            write_started = threading.Event()
            heartbeat = []
            real_save = self.state.save_programme

            def write(*args):
                write_started.set()
                real_save(*args)

            try:
                conn.execute("BEGIN IMMEDIATE")
                with patch.object(self.state, "save_programme", write):
                    save.set_active(True)
                    self.GLib.idle_add(lambda: heartbeat.append(True) or False)
                    self.wait_for(lambda: write_started.is_set() and heartbeat)
                    self.assertFalse(save.get_active())
                    self.assertFalse(save.get_sensitive())
                    conn.rollback()
                    self.wait_for(lambda: save.get_active() and save.get_sensitive())
            finally:
                conn.close()

            with patch.object(self.state, "remove_programme", side_effect=sqlite3.OperationalError):
                save.set_active(False)
                self.wait_for(save.get_sensitive)
                self.assertTrue(save.get_active())
                self.assertTrue(self.state.is_saved(programme.pid))
            self.window.navigation.pop()
            self.wait_for(lambda: bookmark(series_page).get_active())

    def test_programme_primary_action_and_episode_quick_play(self):
        first = self.client.episode
        second = replace(first, pid="m0123457", subtitle="2. Under the Ocean")
        episodes = (first, second)
        programme = Programme(first.parent_pid, first.title, kind="programme")
        self.state.record_progress(second.pid, second.title, 42, 120)
        with (
            patch.object(self.client, "programme", return_value=programme),
            patch.object(self.client, "episodes", return_value=episodes),
            patch.object(self.window, "play_episode") as play,
        ):
            self.window.open_programme(programme)
            self.wait_for(lambda: self.has_label("Resume"))
            primary = next(
                widget
                for widget in self.widgets()
                if isinstance(widget, self.Gtk.Button) and widget.has_css_class("suggested-action")
            )
            primary.emit("clicked")
            play.assert_called_once_with(second, list(episodes))
            quick_play = next(
                widget
                for widget in self.widgets()
                if widget.get_tooltip_text() == f"Play {first.subtitle}"
            )
            quick_play.emit("clicked")
            self.assertEqual(play.call_args, call(first, list(episodes)))

    def test_player_navigation_controls_and_theme(self):
        from gi.repository import Gdk

        from limegrove.playback import PlaybackStatus

        player = self.window.player
        player.prepare(self.client.episode.title, self.client.episode, ())
        self.window.show_player()
        self.window.open_search()
        self.window.show_player()
        self.assertEqual(self.window.navigation.get_visible_page(), player.page)
        player.active = True
        player.update(
            PlaybackStatus(
                width=1920,
                height=1080,
                duration=120.0,
                position=10.0,
                paused=True,
                codec="video/x-h264",
                fps=25,
            )
        )
        self.assertTrue(player.pause_button.get_sensitive())
        self.assertTrue(player.timeline.get_sensitive())
        self.assertIn("1920×1080", player.quality.get_label())
        self.assertTrue(
            self.Gtk.test_accessible_has_property(
                player.timeline, self.Gtk.AccessibleProperty.VALUE_TEXT
            )
        )
        for control in (
            player.volume_button.get_first_child(),
            player.volume_button.get_plus_button(),
            player.volume_button.get_minus_button(),
        ):
            self.assertTrue(
                self.Gtk.test_accessible_has_property(control, self.Gtk.AccessibleProperty.LABEL)
            )
        self.wait_for(player.video.get_mapped)
        self.assertTrue(player.video.grab_focus())
        keys = self.key_controller(player.video)
        with (
            patch.object(player.engine, "resume") as resume,
            patch.object(player.engine, "seek") as seek,
        ):
            self.assertTrue(keys.emit("key-pressed", Gdk.KEY_space, 0, Gdk.ModifierType(0)))
            resume.assert_called_once_with()
            self.assertTrue(keys.emit("key-pressed", Gdk.KEY_Right, 0, Gdk.ModifierType(0)))
            seek.assert_called_once_with(20)
            self.assertFalse(keys.emit("key-pressed", Gdk.KEY_Left, 0, Gdk.ModifierType.ALT_MASK))
            seek.assert_called_once_with(20)
            self.assertTrue(player.pause_button.grab_focus())
            self.assertFalse(keys.emit("key-pressed", Gdk.KEY_space, 0, Gdk.ModifierType(0)))
            resume.assert_called_once_with()

        styles = self.Adw.StyleManager.get_default()
        self.addCleanup(styles.set_color_scheme, styles.get_color_scheme())
        styles.set_color_scheme(self.Adw.ColorScheme.FORCE_DARK)
        self.assertTrue(styles.get_dark())
        styles.set_color_scheme(self.Adw.ColorScheme.FORCE_LIGHT)
        self.assertFalse(styles.get_dark())
        self.window.shortcuts()
        self.assertIsInstance(self.window.get_visible_dialog(), self.Adw.ShortcutsDialog)

    def test_about_action_shows_version_credits_and_license(self):
        from limegrove import APP_ID

        self.window.lookup_action("about").activate(None)
        dialog = self.window.get_visible_dialog()
        self.assertIsInstance(dialog, self.Adw.AboutDialog)
        self.assertEqual(dialog.get_application_icon(), APP_ID)
        self.assertEqual(dialog.get_application_name(), "Limegrove")
        self.assertRegex(dialog.get_version(), r"^\d+\.\d+\.\d+")
        self.assertEqual(dialog.get_developer_name(), "Nick Richards")
        self.assertIn("Nick Richards", dialog.get_developers()[0])
        self.assertIn("Nick Richards", dialog.get_copyright())
        self.assertEqual(dialog.get_license_type(), self.Gtk.License.GPL_3_0)

    def test_compact_player_shows_feature_length_time_and_received_hdr(self):
        from limegrove.playback import PlaybackStatus

        self.window.set_default_size(360, 600)
        self.wait_for(lambda: self.window.compact_layout and self.window.get_width() == 360)
        player = self.window.player
        player.prepare(self.client.episode.title, self.client.episode, ())
        self.window.show_player()
        player.active = True
        player.update(
            PlaybackStatus(
                width=3840,
                height=2160,
                duration=6485,
                position=3908,
                paused=True,
                codec="video/x-h265",
                profile="main-10",
                bit_depth=10,
                transfer="arib-std-b67",
                primaries="bt2020",
                fps=25,
                decoder="vah265dec",
                dropped=2,
            )
        )
        self.wait_for(lambda: player.time_label.get_mapped() and player.quality.get_width() > 0)
        self.assertEqual(self.window.get_width(), 360)
        self.assertEqual(player.time_label.get_label(), "1:05:08 / 1:48:05")
        valid, clock = player.time_label.compute_bounds(self.window)
        self.assertTrue(valid)
        self.assertLessEqual(clock.get_x() + clock.get_width(), self.window.get_width())
        self.assertFalse(player.time_label.get_layout().is_ellipsized())
        self.assertFalse(player.quality.get_layout().is_ellipsized())
        self.assertIn("HLG received", player.quality.get_label())
        self.assertIn("2 frames dropped at sink", player.quality.get_label())
        self.assertIn("vah265dec", player.quality.get_tooltip_text())

    def test_fullscreen_escape_is_available_from_the_player_controls(self):
        from gi.repository import Gdk

        player = self.window.player
        self.window.show_player()
        self.wait_for(player.fullscreen_button.get_mapped)
        self.assertTrue(player.fullscreen_button.grab_focus())
        controller = self.key_controller(player.page)
        with (
            patch.object(self.window, "is_fullscreen", return_value=True),
            patch.object(self.window, "unfullscreen") as unfullscreen,
        ):
            player.fullscreen_changed()
            self.assertFalse(self.window.navigation.get_pop_on_escape())
            self.assertFalse(
                controller.emit("key-pressed", Gdk.KEY_Escape, 0, Gdk.ModifierType.CONTROL_MASK)
            )
            unfullscreen.assert_not_called()
            self.assertTrue(controller.emit("key-pressed", Gdk.KEY_Escape, 0, Gdk.ModifierType(0)))
            unfullscreen.assert_called_once_with()

        player.fullscreen_changed()
        self.assertTrue(self.window.navigation.get_pop_on_escape())
        self.assertFalse(controller.emit("key-pressed", Gdk.KEY_Escape, 0, Gdk.ModifierType(0)))

    def test_fullscreen_hover_and_subtitles_menu_hold_controls_open(self):
        from limegrove.playback import PlaybackStatus, Track

        player = self.window.player
        self.window.show_player()
        self.wait_for(player.subtitles.get_mapped)
        with (
            patch.object(self.window, "is_fullscreen", return_value=True),
            patch.object(player.controls_pointer, "contains_pointer", return_value=True) as hover,
            patch.object(player.engine, "select_subtitle") as select,
            patch("limegrove.player_view._PLAYER_IDLE_MS", 50),
        ):
            player.fullscreen_changed()
            player.refresh_tracks(PlaybackStatus(subtitle_tracks=(Track(1, "English"),)))
            self.assertFalse(player._controls_hide_source)
            player.hide_controls_if_idle()
            self.assertFalse(player.controls.has_css_class("controls-hidden"))
            self.assertIsNone(self.window.get_cursor())

            player.subtitles.popup()
            popover = player.subtitles.get_popover()
            self.wait_for(popover.get_mapped)
            hover.return_value = False
            player.controls_pointer.notify("contains-pointer")
            self.assertFalse(player._controls_hide_source)
            player.hide_controls_if_idle()
            self.assertTrue(player.controls.get_visible())
            self.assertIsNone(self.window.get_cursor())

            english = next(
                widget
                for widget in self.widgets(popover)
                if isinstance(widget, self.Gtk.CheckButton) and widget.get_label() == "English"
            )
            english.activate()
            select.assert_called_once_with(1)
            self.wait_for(lambda: not player.controls.get_visible())
            self.assertEqual(self.window.get_cursor().get_name(), "none")

    def test_fullscreen_keyboard_activity_delays_hide_and_tab_restores_focus(self):
        from gi.repository import Gdk, Gtk

        player = self.window.player
        self.window.show_player()
        self.wait_for(player.pause_button.get_mapped)
        keys = self.key_controller(player.page, Gtk.PropagationPhase.CAPTURE)
        no_modifiers = Gdk.ModifierType(0)
        with (
            patch.object(self.window, "is_fullscreen", return_value=True),
            patch("limegrove.player_view._PLAYER_IDLE_MS", 50),
            patch("limegrove.player_view._FULLSCREEN_KEYBOARD_IDLE_MS", 250),
            patch("limegrove.player_view._FULLSCREEN_CONTROLS_FADE_MS", 10),
        ):
            player.fullscreen_changed()
            self.assertTrue(player.pause_button.grab_focus())
            pointer_timer = player._controls_hide_source
            # Let the focused button handle Space after observing the activity.
            self.assertFalse(keys.emit("key-pressed", Gdk.KEY_space, 0, no_modifiers))
            keyboard_timer = player._controls_hide_source
            self.assertNotEqual(keyboard_timer, pointer_timer)
            elapsed = []
            self.GLib.timeout_add(100, lambda: elapsed.append(True) or self.GLib.SOURCE_REMOVE)
            self.wait_for(lambda: elapsed)
            self.assertTrue(player.controls.get_visible())
            self.assertIs(self.window.get_focus(), player.pause_button)

            self.wait_for(lambda: not player.controls.get_visible())
            self.assertIs(self.window.get_focus(), player.video)
            self.assertTrue(keys.emit("key-pressed", Gdk.KEY_Tab, 0, no_modifiers))
            self.assertTrue(player.controls.get_visible())
            self.assertIs(self.window.get_focus(), player.pause_button)
            self.assertTrue(self.window.get_focus_visible())

            self.wait_for(lambda: not player.controls.get_visible())
            self.assertTrue(
                keys.emit("key-pressed", Gdk.KEY_ISO_Left_Tab, 0, Gdk.ModifierType.SHIFT_MASK)
            )
            self.assertIs(self.window.get_focus(), player.pause_button)

            self.wait_for(lambda: not player.controls.get_visible())
            player.pause_button.set_sensitive(False)
            self.assertFalse(keys.emit("key-pressed", Gdk.KEY_Tab, 0, no_modifiers))
            self.assertIs(self.window.get_focus(), player.video)

    def test_programme_captions_have_a_separate_text_strip(self):
        from limegrove.playback import PROGRAMME_CAPTIONS, PlaybackStatus

        player = self.window.player
        self.window.show_player()
        player.prepare("Caption fixture", self.client.episode, ())
        player.active = True
        selected = PlaybackStatus(
            width=320,
            subtitle_tracks=(PROGRAMME_CAPTIONS,),
            subtitle_index=PROGRAMME_CAPTIONS.index,
        )
        with patch.object(player, "inhibit"):
            player.update(selected)
            player.engine.on_caption("First line\nSecond line")
            self.wait_for(lambda: player.captions_label.get_width() >= 300)
            self.assertEqual(
                player.captions_label.get_text().splitlines(), ["First line", "Second line"]
            )
            self.assertEqual(player.captions_label.get_layout().get_line_count(), 2)
            self.assertIs(player.toolbar.get_content(), player.video)
            self.assertTrue(player.captions_label.is_ancestor(player.toolbar))
            self.assertFalse(player.captions_label.is_ancestor(player.video))
            self.assertIs(player.video.get_child().get_child(), player.picture)
            player.engine.on_caption("")
            self.assertTrue(player.captions_label.get_visible())
            player.update(replace(selected, subtitle_index=None))
            self.assertFalse(player.captions_label.get_visible())

    def test_fullscreen_caption_reflow_keeps_pause_inside_the_window(self):
        from gi.repository import Gdk

        from limegrove.playback import PROGRAMME_CAPTIONS, PlaybackStatus

        player = self.window.player
        self.window.set_default_size(360, 360)
        self.window.show_player()
        self.wait_for(lambda: player.pause_button.get_mapped() and self.window.get_width() == 360)
        player.prepare("Caption fixture", self.client.episode, ())
        player.active = True
        frame = Gdk.MemoryTexture.new(
            320, 180, Gdk.MemoryFormat.R8G8B8A8, self.GLib.Bytes.new(bytes(320 * 180 * 4)), 320 * 4
        )
        player.picture.set_paintable(frame)
        with (
            patch.object(self.window, "is_fullscreen", return_value=True),
            patch.object(player, "inhibit"),
            patch("limegrove.player_view._PLAYER_IDLE_MS", 3000),
        ):
            player.fullscreen_changed()
            player.update(
                PlaybackStatus(
                    width=1920,
                    height=1080,
                    subtitle_tracks=(PROGRAMME_CAPTIONS,),
                    subtitle_index=PROGRAMME_CAPTIONS.index,
                )
            )
            player.engine.on_caption("\n".join(["A long caption line"] * 60))
            self.window.allocate(360, 360, -1, None)
            valid, controls = player.controls.compute_bounds(self.window)
            self.assertTrue(valid)
            self.assertLessEqual(controls.get_y() + controls.get_height(), 360)
            valid, captions = player.captions_label.compute_bounds(self.window)
            self.assertTrue(valid)
            self.assertGreater(captions.get_height(), 0)
            self.assertLess(captions.get_y() + captions.get_height(), controls.get_y())
            self.assertLessEqual(player.captions_label.get_layout().get_line_count(), 4)
            valid, pause = player.pause_button.compute_bounds(self.window)
            self.assertTrue(valid)
            self.assertTrue(player.pause_button.get_sensitive())
            self.assertGreater(pause.get_height(), 0)
            self.assertLessEqual(pause.get_y() + pause.get_height(), 360)

    def test_fullscreen_controls_keep_light_foreground_in_both_themes(self):
        from limegrove.playback import PlaybackStatus

        player = self.window.player
        self.window.show_player()
        self.wait_for(player.pause_button.get_mapped)
        player.active = True
        styles = self.Adw.StyleManager.get_default()
        self.addCleanup(styles.set_color_scheme, styles.get_color_scheme())
        with (
            patch.object(self.window, "is_fullscreen", return_value=True),
            patch.object(player, "inhibit"),
        ):
            player.fullscreen_changed()
            for theme in (self.Adw.ColorScheme.FORCE_LIGHT, self.Adw.ColorScheme.FORCE_DARK):
                with self.subTest(theme=theme):
                    styles.set_color_scheme(theme)
                    for paused in (False, True):
                        player.update(PlaybackStatus(width=320, paused=paused))
                        icon = player.pause_button.get_child().get_color()
                        time = player.time_label.get_color()
                        self.assertGreater(min(icon.red, icon.green, icon.blue, icon.alpha), 0.8)
                        self.assertGreater(min(time.red, time.green, time.blue, time.alpha), 0.8)

        styles.set_color_scheme(self.Adw.ColorScheme.FORCE_LIGHT)
        player.fullscreen_changed()
        self.assertLess(player.pause_button.get_child().get_color().red, 0.5)

    def test_fullscreen_controls_reveal_and_hide_without_opacity_on_video(self):
        from gi.repository import GLib, Gtk

        player = self.window.player
        self.window.show_player()
        self.assertFalse(player.toolbar.get_extend_content_to_bottom_edge())
        offload = player.video.get_child()
        self.assertIsInstance(offload, Gtk.GraphicsOffload)
        self.assertIs(offload.get_child(), player.picture)
        self.assertEqual(offload.get_opacity(), 1)
        self.assertEqual(player.picture.get_opacity(), 1)

        player.fullscreen_button.grab_focus()
        with patch.object(self.window, "is_fullscreen", return_value=True):
            player.fullscreen_changed()
            self.assertIs(self.window.get_focus(), player.video)
            self.assertTrue(player.toolbar.get_extend_content_to_bottom_edge())
            GLib.source_remove(player._controls_hide_source)
            player._controls_hide_source = 0

        with patch.object(self.window, "is_fullscreen", return_value=True):
            player.toolbar.set_reveal_bottom_bars(False)
            player.reveal_fullscreen_controls()
            self.assertTrue(player.toolbar.get_reveal_bottom_bars())
            self.assertFalse(player.controls.has_css_class("controls-hidden"))
            self.assertTrue(player.controls.get_visible())

            GLib.source_remove(player._controls_hide_source)
            player._controls_hide_source = 0
            player.pause_button.grab_focus()
            GLib.source_remove(player._controls_hide_source)
            player._controls_hide_source = 0
            player.hide_controls_if_idle()
            self.assertTrue(player.toolbar.get_reveal_bottom_bars())
            self.assertTrue(player.controls.get_visible())
            self.assertTrue(player.controls.has_css_class("controls-hidden"))

            GLib.source_remove(player._controls_finish_source)
            player._controls_finish_source = 0
            player.finish_hiding_controls()
            self.assertFalse(player.toolbar.get_reveal_bottom_bars())
            self.assertFalse(player.controls.get_visible())
            self.assertTrue(player.controls.has_css_class("controls-hidden"))
            self.assertIs(self.window.get_focus(), player.video)
            self.assertEqual(self.window.get_cursor().get_name(), "none")

            controllers = player.page.observe_controllers()
            pointer = next(
                item
                for i in range(controllers.get_n_items())
                if isinstance(item := controllers.get_item(i), Gtk.EventControllerMotion)
            )
            pointer.emit("motion", 120.0, 120.0)
            self.assertTrue(player.toolbar.get_reveal_bottom_bars())
            self.assertTrue(player.controls.get_visible())
            self.assertIsNone(self.window.get_cursor())
            idle_source = player._controls_hide_source
            pointer.emit("enter", 120.0, 120.0)
            pointer.emit("motion", 120.0, 120.0)
            pointer.emit("motion", 120.25, 120.25)
            self.assertEqual(player._controls_hide_source, idle_source)
            self.wait_for(lambda: not player.controls.get_visible())
            self.assertEqual(self.window.get_cursor().get_name(), "none")
            pointer.emit("motion", 120.25, 120.25)
            self.assertFalse(player.controls.get_visible())
            pointer.emit("motion", 122.0, 120.0)
            self.assertTrue(player.controls.get_visible())
            self.assertIsNone(self.window.get_cursor())

    def test_windowed_cursor_hides_only_over_the_picture(self):
        player = self.window.player
        self.window.show_player()
        self.wait_for(player.picture.get_mapped)
        pointer = player.windowed_pointer

        pointer.emit("enter", 100.0, 100.0)
        self.assertIsNone(player.picture.get_cursor())
        self.wait_for(lambda: player.picture.get_cursor() is not None)
        self.assertEqual(player.picture.get_cursor().get_name(), "none")
        self.assertIsNone(self.window.get_cursor())
        self.assertTrue(player.controls.get_mapped())
        self.assertTrue(player.toolbar.get_reveal_bottom_bars())

        pointer.emit("motion", 100.25, 100.25)
        self.assertEqual(player.picture.get_cursor().get_name(), "none")
        pointer.emit("motion", 104.0, 100.0)
        self.assertIsNone(player.picture.get_cursor())
        self.wait_for(lambda: player.picture.get_cursor() is not None)
        pointer.emit("leave")
        self.assertIsNone(player.picture.get_cursor())
        self.assertEqual(player._windowed_cursor_hide_source, 0)

        pointer.emit("enter", 100.0, 100.0)
        self.assertNotEqual(player._windowed_cursor_hide_source, 0)
        with patch.object(self.window, "is_fullscreen", return_value=True):
            player.fullscreen_changed()
            self.assertEqual(player._windowed_cursor_hide_source, 0)
            self.assertIsNone(player.picture.get_cursor())

    def test_video_diagnostics_copy_reports_rendered_format_and_omits_private_fields(self):
        from limegrove.manifests import parse_manifest
        from limegrove.playback import PlaybackStatus, VideoDelivery
        from limegrove.player_view import WindowPresentationSample

        player = self.window.player
        item = replace(self.client.episode, image_url="https://cdn.invalid/?signed=fixture-secret")
        player.prepare("Title containing fixture-secret", item, ())
        self.window.show_player()
        stream = Stream(
            "https://example.invalid/?private=fixture-secret", "dash", version_pid="m0222222"
        )
        with patch.object(player.engine, "play"):
            player.play_streams(
                Playback((), (stream,), uhd_fallback=UHDFallback.MANIFEST_UNVERIFIED),
                None,
                0,
                None,
            )
        button = player.copy_diagnostics_button
        manifest = parse_manifest(
            """<MPD><BaseURL>https://cdn.invalid/?signed=fixture-secret</BaseURL><Period>
            <AdaptationSet mimeType="video/mp4" frameRate="50">
              <EssentialProperty schemeIdUri="urn:mpeg:mpegB:cicp:ColourPrimaries" value="9"/>
              <SupplementalProperty schemeIdUri="urn:mpeg:mpegB:cicp:TransferCharacteristics"
                                    value="18"/>
              <Representation width="1280" height="720" codecs="hvc1.2.4.L93" />
              <Representation id="fixture-secret" width="3840" height="2160"
                              codecs="hvc1.2.4.L153.deadbeef" />
            </AdaptationSet></Period></MPD>"""
        )
        status = PlaybackStatus(
            width=3840,
            height=2160,
            codec="video/x-h265",
            profile="main-10",
            bit_depth=10,
            fps=50,
            transfer="arib-std-b67",
            primaries="bt2020",
            decoder="vah265dec",
            dropped=2,
            tone_mapped=True,
            decoded_memory="DMABuf",
            sink_memory="DMABuf",
            sink_format="AB24:0x0000000000000000",
            dash_manifest=manifest,
            dash_initialization={
                "width": 3840,
                "height": 2160,
                "profile": "HEVC Main 10",
                "bit_depth": 10,
                "color_primaries": None,
                "transfer": None,
                "protection_signalled": False,
            },
            dash_fragment_protection=True,
        )
        with patch.object(player, "inhibit"), patch.object(self.window, "toast") as toast:
            player.update(status)
            self.assertFalse(button.get_sensitive())
            player.update(replace(status, rendered=3480, delivery=VideoDelivery(60.2, 3010, 1, 60)))
            self.assertTrue(button.get_sensitive())
            player.window_presentation.sample = WindowPresentationSample(58, 2610, 12)
            button.emit("clicked")
            toast.assert_called_once_with("Video diagnostics copied")
        clipboard = button.get_clipboard()
        reports = []
        clipboard.read_text_async(
            None, lambda owner, result: reports.append(owner.read_text_finish(result))
        )
        self.wait_for(lambda: len(reports) == 1)
        renderer = self.Gtk.Native.get_renderer(self.window)
        self.assertIsNotNone(renderer)
        for phrase in (
            item.pid,
            "Version PID m0222222",
            "Playback selection · Standard BBC selector",
            "UHD fallback · Limegrove could not verify a clear 2160p HEVC manifest",
            "3840×2160",
            "main-10",
            "HLG to SDR",
            "50 fps",
            "vah265dec",
            "3480 frames rendered at sink",
            "2 frames dropped at sink",
            "Sample at this format 60.2 s · 3010 frames rendered · 1 dropped at sink · 50.0 frames/s at sink",
            "Video timestamp advance at sink 60.0 s",
            "GTK window updates (windowed) · 2610 in 58.0 s (45.0 updates/s) · 12 discarded",
            "GTK input DMABuf · AB24:0x0000000000000000",
            f"GTK renderer {renderer.__gtype__.name}",
            "Initial DASH manifest · static · no ContentProtection declaration",
            "Highest listed video · 3840×2160 · HEVC Main 10 · BT.2020 · HLG · 50 fps",
            "First observed HEVC DASH initialization · 3840×2160 · HEVC Main 10 · 10-bit · no protection signal observed",
            "First DASH fragment on HEVC input · protection signal observed",
            "Physical display HDR mode unmeasured",
        ):
            self.assertIn(phrase, reports[0])
        self.assertNotIn("fixture-secret", reports[0])
        self.assertNotIn("deadbeef", reports[0])
        player.stop()
        self.assertIsNone(player.window_presentation.sample)
        self.assertFalse(button.get_sensitive())

    def test_window_presentation_counts_completed_feedback_and_resets_on_missing_history(self):
        from limegrove.player_view import Gdk, WindowPresentation, WindowPresentationSample

        if not hasattr(Gdk.FrameTimings, "get_result"):
            self.skipTest("requires GTK 4.24 frame results")

        counter = WindowPresentation()
        clock = Mock()
        clock.get_frame_counter.return_value = 10
        clock.get_history_start.return_value = 6
        layout = (1070, 680)
        counter.update(clock, layout, 0)
        self.assertIsNone(counter.sample)

        def timing(result, *, complete=True):
            return Mock(
                **{
                    "get_result.return_value": result,
                    "get_complete.return_value": complete,
                    "get_presentation_time.return_value": 100_000,
                }
            )

        frames = {
            11: timing(Gdk.FrameResult.PRESENTED),
            12: timing(Gdk.FrameResult.EMPTY),
            13: timing(Gdk.FrameResult.SKIPPED),
            14: timing(Gdk.FrameResult.OUTSTANDING, complete=False),
            15: timing(Gdk.FrameResult.DISCARDED),
        }
        clock.get_timings.side_effect = frames.get
        clock.get_frame_counter.return_value = 15
        counter.update(clock, layout, 2)
        self.assertEqual(counter.sample, WindowPresentationSample(2, 1, 1))
        frames[14] = timing(Gdk.FrameResult.PRESENTED)
        counter.update(clock, layout, 2.4)
        self.assertEqual(counter.sample, WindowPresentationSample(2.4, 2, 1))

        clock.get_frame_counter.return_value = 20
        clock.get_history_start.return_value = 19
        counter.update(clock, layout, 3)
        self.assertIsNone(counter.sample)
        frames[21] = timing(Gdk.FrameResult.PRESENTED)
        clock.get_frame_counter.return_value = 21
        counter.update(clock, layout, 5)
        self.assertEqual(counter.sample, WindowPresentationSample(2, 1, 0))

        frames[22] = timing(Gdk.FrameResult.SUBMITTED)
        clock.get_frame_counter.return_value = 22
        counter.update(clock, layout, 6)
        self.assertIsNone(counter.sample)
        counter.update(clock, layout, 7)
        frames[23] = timing(Gdk.FrameResult.PRESENTED)
        clock.get_frame_counter.return_value = 23
        counter.update(clock, layout, 9)
        self.assertEqual(counter.sample, WindowPresentationSample(2, 1, 0))
        counter.update(clock, (1920, 1080), 10)
        self.assertIsNone(counter.sample)

    def test_stop_playback_removes_player_from_back_history(self):
        navigation = self.window.navigation
        self.window.open_programme(self.client.episode)
        self.wait_for(lambda: self.has_label("The description of the episode."))
        details = navigation.get_visible_page()

        self.window.show_player()
        self.window.open_search()
        search = navigation.get_visible_page()
        self.assertIs(navigation.get_previous_page(search), self.window.player.page)

        self.window.stop_playback()
        self.assertIs(navigation.get_visible_page(), search)
        self.assertIs(navigation.get_previous_page(search), details)
        self.assertTrue(navigation.pop())
        self.assertIs(navigation.get_visible_page(), details)
        self.window.show_player()
        self.assertIs(navigation.get_visible_page(), self.window.player.page)

    def test_background_playback_controls_follow_the_player(self):
        from limegrove.playback import PlaybackStatus

        window = self.window
        player = window.player
        bar = window.playback_bar
        episode = self.client.episode
        window.playback_confirmed = True
        window.set_default_size(360, 600)
        self.wait_for(lambda: window.get_width() == 360 and window.compact_layout)
        window.open_programme(episode)
        details = window.navigation.get_visible_page()
        self.wait_for(lambda: self.has_label(episode.synopsis))
        with (
            patch.object(player.engine, "play") as play,
            patch.object(player.engine, "pause") as pause,
            patch.object(player.engine, "resume") as resume,
            patch.object(player, "inhibit"),
        ):
            window.play_episode(episode)
            self.wait_for(lambda: play.call_count == 1)
            playing = PlaybackStatus(width=320, position=12, duration=60)
            player.update(playing)
            self.assertFalse(bar.get_visible())
            self.assertTrue(window.navigation.pop())
            self.assertIs(window.navigation.get_visible_page(), details)
            self.wait_for(bar.get_mapped)
            self.assertTrue(self.has_label(player.title, bar))

            pause_button = next(
                child for child in self.widgets(bar) if child.get_tooltip_text() == "Pause"
            )
            pause_button.emit("clicked")
            pause.assert_called_once_with()
            player.update(replace(playing, paused=True))
            self.assertEqual(pause_button.get_icon_name(), "media-playback-start-symbolic")
            self.assertEqual(pause_button.get_tooltip_text(), "Play")
            pause_button.emit("clicked")
            resume.assert_called_once_with()

            window.background_open.emit("clicked")
            self.assertIs(window.navigation.get_visible_page(), player.page)
            self.assertFalse(bar.get_visible())
            window.open_search()
            search = window.navigation.get_visible_page()
            self.wait_for(bar.get_mapped)
            stop = next(
                child for child in self.widgets(bar) if child.get_tooltip_text() == "Stop Playback"
            )
            stop.emit("clicked")
            self.assertFalse(bar.get_visible())
            self.assertFalse(player.active)
            self.assertIs(window.navigation.get_visible_page(), search)
            self.assertIs(window.navigation.get_previous_page(search), details)
            self.wait_for(lambda: self.state.progress(episode.pid) is not None)
            self.assertEqual(self.state.progress(episode.pid).position, 12)

    def test_tv_licence_confirmation_remembered_and_cleared(self):
        from limegrove.ui import MainWindow

        def respond(window, label):
            self.wait_for(lambda: window.confirmation_dialog is not None)
            dialog = window.confirmation_dialog
            control = next(
                widget
                for widget in self.widgets(dialog)
                if isinstance(widget, self.Gtk.Button) and widget.get_label() == label
            )
            control.emit("clicked")
            self.wait_for(lambda: window.get_visible_dialog() is None)

        played = Mock()
        self.window.confirm_playback(played)
        respond(self.window, "Cancel")
        played.assert_not_called()
        self.assertFalse(self.state.tv_licence_confirmed())

        self.window.confirm_playback(played)
        respond(self.window, "Confirm & Watch")
        played.assert_called_once_with()
        self.wait_for(lambda: self.window.licence_saved is True)

        state = State(self.state.path)
        self.window.on_close()
        self.window.destroy()
        reopened = MainWindow(self.app, self.client, lambda: state, self.identity_store)
        self.addCleanup(reopened.destroy)
        self.addCleanup(reopened.on_close)
        reopened.present()
        next_play = Mock()
        reopened.confirm_playback(next_play)
        self.wait_for(lambda: next_play.call_count == 1)
        self.assertIsNone(reopened.confirmation_dialog)

        reopened.preferences()
        dialog = reopened.get_visible_dialog()
        row, clear = reopened.licence_controls
        self.assertEqual(row.get_subtitle(), "Remembered on this device.")
        self.assertTrue(clear.get_sensitive())
        clear.emit("clicked")
        self.wait_for(lambda: reopened.licence_saved is False)
        self.assertFalse(clear.get_sensitive())
        self.assertFalse(state.tv_licence_confirmed())
        dialog.force_close()

        reopened.confirm_playback(next_play)
        respond(reopened, "Cancel")
        next_play.assert_called_once_with()

    def test_playback_releases_idle_inhibition_on_pause_stop_and_error(self):
        from limegrove.playback import PlaybackStatus

        player = self.window.player
        player.prepare("Idle inhibition fixture", self.client.episode, ())
        player.active = True
        playing = PlaybackStatus(width=320, height=180, rendered=12)
        with (
            patch.object(self.app, "inhibit", side_effect=(11, 12, 13)) as inhibit,
            patch.object(self.app, "uninhibit") as uninhibit,
        ):
            player.update(playing)
            player.update(replace(playing, rendered=24))
            inhibit.assert_called_once_with(
                self.window, self.Gtk.ApplicationInhibitFlags.IDLE, "Playing video"
            )
            player.update(replace(playing, paused=True))
            uninhibit.assert_called_once_with(11)

            player.update(playing)
            player.stop()
            player.update(playing)
            self.assertEqual(inhibit.call_count, 2)
            self.assertEqual(uninhibit.call_args_list, [call(11), call(12)])

            player.active = True
            player.update(playing)
            player.update(replace(playing, error="Playback stopped"))
            self.assertEqual(uninhibit.call_args_list, [call(11), call(12), call(13)])

    def test_episode_completion_advances_within_the_same_series(self):
        self.window.playback_confirmed = True
        player = self.window.player
        current = replace(self.client.episode, series_id="m0100001")
        other_series = replace(current, pid="m0200001", series_id="m0100002")
        upcoming = replace(current, pid="m0200002")
        after_upcoming = replace(current, pid="m0200003")
        self.state.record_progress(current.pid, current.title, 42, 120)

        with patch.object(player.engine, "play") as play, patch.object(player, "inhibit"):
            self.window.play_episode(current, (current, other_series, upcoming, after_upcoming))
            self.wait_for(lambda: play.call_count == 1)
            self.assertEqual(play.call_args.kwargs["start"], 42)
            player.finished(True)
            self.wait_for(lambda: play.call_count == 2)
            self.assertEqual(player.item.pid, upcoming.pid)
            self.assertIsNone(self.state.progress(current.pid))

            self.state.set_autoplay_next(False)
            player.finished(True)
            self.wait_for(
                lambda: self.window.navigation.get_visible_page() is self.window.root_page
            )
            self.assertEqual(play.call_count, 2)

    def test_completion_refreshes_continue_watching_when_home_is_already_visible(self):
        from limegrove.playback import PlaybackStatus

        self.wait_for(lambda: self.window.continue_body is not None)
        player = self.window.player
        episode = self.client.episode
        self.state.record_progress(episode.pid, episode.title, 42, 120)
        self.state.set_autoplay_next(False)
        with patch.object(self.client, "featured", side_effect=BBCError("Catalogue unavailable")):
            self.window.loaded.discard("home")
            self.window.section_changed()
            self.wait_for(lambda: self.has_label("Catalogue unavailable"))
        player.prepare(episode.title, episode, ())
        self.window.show_player()
        player.active = True
        with patch.object(player, "inhibit"):
            player.update(PlaybackStatus(width=320, duration=120, position=43))
            self.assertTrue(self.window.navigation.pop())
            self.wait_for(self.window.continue_body.get_mapped)
            self.assertTrue(self.has_label(episode.title, self.window.continue_body))
            player.finished(True)
        self.wait_for(lambda: self.state.progress(episode.pid) is None)
        self.assertIs(self.window.navigation.get_visible_page(), self.window.root_page)
        self.wait_for(lambda: not self.window.continue_body.get_visible())

    def test_restart_retry_preserves_the_current_attempt_position(self):
        from limegrove.playback import PlaybackStatus

        self.window.playback_confirmed = True
        player = self.window.player
        episode = self.client.episode
        self.state.record_progress(episode.pid, episode.title, 42, 120)
        stream = Stream("https://stream.example.invalid/episode", "hls")
        playback = Playback(episode.versions, (stream,))

        def retry_button():
            return next(
                (
                    widget
                    for widget in self.widgets(player.feedback)
                    if isinstance(widget, self.Gtk.Button) and widget.get_label() == "Try Again"
                ),
                None,
            )

        with (
            patch.object(
                self.client, "resolve", side_effect=(BBCError("Unavailable"), playback, playback)
            ),
            patch.object(player.engine, "play") as play,
            patch.object(player, "inhibit"),
        ):
            self.window.play_episode(episode, restart=True)
            self.wait_for(retry_button)
            retry_button().emit("clicked")
            self.wait_for(lambda: play.call_count == 1)
            self.assertEqual(play.call_args.kwargs["start"], 0)

            player.update(
                PlaybackStatus(
                    width=320, duration=120, position=12, paused=True, error="Interrupted"
                )
            )
            player.finished(False)
            retry_button().emit("clicked")
            self.wait_for(lambda: play.call_count == 2)
            self.assertEqual(play.call_args.kwargs["start"], 12)
            self.assertTrue(play.call_args.kwargs["paused"])

    def test_track_choices_survive_retries_but_clear_for_new_playback(self):
        from limegrove.playback import Gst, PlaybackStatus

        self.window.playback_confirmed = True
        player = self.window.player
        engine = player.engine
        episode = self.client.episode
        stream = Stream(
            "https://stream.example.invalid/episode", "dash", version_pid=episode.versions[0].pid
        )
        fresh = replace(stream, url="https://stream.example.invalid/fresh")
        playback = Playback(episode.versions, (stream,))
        fresh_playback = replace(playback, streams=(fresh,))
        choices = {
            Gst.StreamType.AUDIO: ("audio description", "en"),
            Gst.StreamType.TEXT: ("english captions", "en"),
        }
        interrupted = PlaybackStatus(width=320, duration=120, position=12, error="Interrupted")

        with (
            patch.object(
                self.client, "resolve", side_effect=(playback, playback, fresh_playback, playback)
            ),
            patch.object(engine, "play") as play,
            patch.object(player, "inhibit"),
        ):
            self.window.play_episode(episode)
            self.wait_for(lambda: play.call_count == 1)
            engine._track_choices.update(choices)
            engine._show_subtitles = True

            player.update(interrupted)
            player.finished(False)
            retry = next(
                widget
                for widget in self.widgets(player.feedback)
                if isinstance(widget, self.Gtk.Button) and widget.get_label() == "Try Again"
            )
            retry.emit("clicked")
            self.wait_for(lambda: play.call_count == 2)
            self.assertEqual(engine._track_choices, choices)

            player.stream = replace(stream, expires="2000-01-01T00:00:00Z")
            player.update(replace(interrupted, error="Access denied", access_denied=True))
            player.finished(False)
            self.wait_for(lambda: play.call_count == 3)
            self.assertEqual(play.call_args.args, (fresh.url,))
            self.assertEqual(engine._track_choices, choices)

            self.window.play_episode(replace(episode, pid="m0777777"))
            self.wait_for(lambda: play.call_count == 4)
            self.assertEqual(engine._track_choices, {})
            self.assertTrue(engine._show_subtitles)

    def test_confirmation_and_bounded_route_fallback(self):
        from limegrove.playback import PlaybackStatus

        player = self.window.player
        with patch.object(player.engine, "play") as play, patch.object(player, "inhibit"):
            self.window.play_episode(self.client.episode)
            self.wait_for(lambda: self.window.get_visible_dialog() is not None)
            dialog = self.window.get_visible_dialog()
            self.assertIsInstance(dialog, self.Adw.AlertDialog)
            play.assert_not_called()
            dialog.emit("response", "play")
            dialog.force_close()
            self.wait_for(lambda: play.call_count == 1)
            self.assertTrue(play.call_args.args[0].endswith("/first"))
            player.update(
                PlaybackStatus(
                    width=320, position=12, duration=60, error="Transient stream error", paused=True
                )
            )
            player.finished(False)
            self.assertEqual(play.call_count, 2)
            self.assertTrue(play.call_args.args[0].endswith("/second"))
            self.assertEqual(play.call_args.kwargs["start"], 12)
            self.assertTrue(play.call_args.kwargs["paused"])
            self.wait_for(lambda: self.state.progress(self.client.episode.pid) is not None)
            self.assertEqual(self.state.progress(self.client.episode.pid).position, 12)
            player.update(PlaybackStatus(error="Access denied", access_denied=True))
            player.finished(False)
            self.assertEqual(play.call_count, 2)
            self.assertTrue(self.has_label("Playback Unavailable"))
            self.assertFalse(
                any(
                    isinstance(widget, self.Gtk.Button) and widget.get_label() == "Try Again"
                    for widget in self.widgets()
                )
            )

    def test_uhd_playback_falls_back_to_standard_and_refreshes_that_route(self):
        from limegrove.playback import Gst, PlaybackStatus

        self.window.playback_confirmed = True
        player = self.window.player
        episode = self.client.episode
        version = "m0444444"
        uhd = Stream("https://stream.example.invalid/uhd", "dash", version_pid=version)
        alternate = replace(uhd, url="https://stream.example.invalid/alternate")
        standard = Stream("https://stream.example.invalid/standard", "hls", version_pid=version)
        fresh = replace(standard, url="https://stream.example.invalid/fresh")
        standard_result = Playback((), (standard,), uhd_fallback=UHDFallback.PLAYBACK_FAILED)
        with (
            patch.object(
                self.client,
                "resolve",
                return_value=Playback((), (uhd, alternate), selector="authenticated-uhd"),
            ) as resolve,
            patch.object(
                self.client,
                "resolve_after_uhd_failure",
                side_effect=(standard_result, replace(standard_result, streams=(fresh,))),
            ) as recover,
            patch.object(player.engine, "play") as play,
            patch.object(player, "inhibit"),
        ):
            self.window.play_episode(episode)
            self.wait_for(lambda: play.call_count == 1)
            choices = {Gst.StreamType.AUDIO: ("audio description", "en")}
            player.engine._track_choices.update(choices)
            error = PlaybackStatus(width=3840, position=37, duration=120, error="Interrupted")
            player.update(error)
            player.finished(False)
            play.assert_called_with(
                alternate.url,
                start=37,
                subtitle_sidecar=None,
                vulkan_sdr=True,
                paused=False,
                live=False,
            )
            recover.assert_not_called()

            player.update(replace(error, position=41, paused=True))
            player.finished(False)
            self.wait_for(lambda: play.call_count == 3)
            recover.assert_called_once_with(episode.pid, version_pid=version)
            self.assertEqual(play.call_args.args, (standard.url,))
            self.assertEqual(play.call_args.kwargs["start"], 41)
            self.assertTrue(play.call_args.kwargs["paused"])
            self.assertEqual(player.engine._track_choices, choices)
            self.assertEqual(player._selector, "standard")
            self.assertEqual(player._uhd_fallback, UHDFallback.PLAYBACK_FAILED)

            player.stream = replace(standard, expires="2000-01-01T00:00:00Z")
            player.update(
                replace(error, width=1280, position=49, access_denied=True, error="Expired")
            )
            player.finished(False)
            self.wait_for(lambda: play.call_count == 4)
            self.assertEqual(recover.call_args_list, [call(episode.pid, version_pid=version)] * 2)
            resolve.assert_called_once_with(episode.pid, version_pid=None)
            self.assertEqual(play.call_args.args, (fresh.url,))
            self.assertEqual(play.call_args.kwargs["start"], 49)

            player.update(PlaybackStatus(error="Interrupted"))
            player.finished(False)
            self.assertTrue(self.has_label("Playback Unavailable"))
            self.assertEqual(play.call_count, 4)
            self.assertEqual(recover.call_count, 2)

    def test_uhd_access_denial_does_not_trigger_standard_playback(self):
        from limegrove.playback import PlaybackStatus

        self.window.playback_confirmed = True
        player = self.window.player
        episode = self.client.episode
        stream = Stream(
            "https://stream.example.invalid/uhd", "dash", version_pid=episode.versions[0].pid
        )
        alternate = replace(stream, url="https://stream.example.invalid/alternate")
        with (
            patch.object(
                self.client,
                "resolve",
                return_value=Playback((), (stream, alternate), selector="authenticated-uhd"),
            ),
            patch.object(self.client, "resolve_after_uhd_failure") as recover,
            patch.object(player.engine, "play") as play,
        ):
            self.window.play_episode(episode)
            self.wait_for(lambda: play.call_count == 1)
            player.update(PlaybackStatus(error="Access denied", access_denied=True))
            player.finished(False)
            self.assertTrue(self.has_label("Playback Unavailable"))
            recover.assert_not_called()
            self.assertEqual(play.call_count, 1)

    def test_expiring_cdn_response_refreshes_once_over_http(self):
        expiry_reached = threading.Event()
        requests = []

        class CDN(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                requests.append(self.path)
                if self.path == "/expiring.mpd":
                    expiry_reached.set()
                self.send_error(403)

        server = ThreadingHTTPServer(("127.0.0.1", 0), CDN)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        origin = f"http://127.0.0.1:{server.server_port}"
        player = self.window.player
        player.engine._allow_loopback = True
        episode = self.client.episode
        original = episode.versions[0].pid
        now = datetime.now(UTC)
        old = Stream(
            origin + "/expiring.mpd",
            "dash",
            expires=(now + timedelta(hours=1)).isoformat(),
            version_pid=original,
        )
        fresh = replace(
            old, url=origin + "/fresh.mpd", expires=(now + timedelta(hours=3)).isoformat()
        )
        is_expired = Stream.is_expired

        def expiry(stream):
            clock = now + timedelta(hours=2) if expiry_reached.is_set() else now
            return is_expired(stream, now=clock)

        self.window.playback_confirmed = True
        with (
            patch.object(
                self.client, "resolve", side_effect=(Playback((), (old,)), Playback((), (fresh,)))
            ) as resolve,
            patch.object(Stream, "is_expired", expiry),
        ):
            self.window.play_episode(episode)
            self.wait_for(lambda: self.has_label("Playback Unavailable"))
            self.assertEqual(
                resolve.call_args_list,
                [call(episode.pid, version_pid=None), call(episode.pid, version_pid=original)],
            )
            self.assertEqual(tuple(dict.fromkeys(requests)), ("/expiring.mpd", "/fresh.mpd"))
            self.assertTrue(player.status.access_denied)

    def test_expiry_refresh_keeps_position_pause_and_rejects_stale_candidates(self):
        from limegrove.playback import PlaybackStatus

        self.window.playback_confirmed = True
        player = self.window.player
        episode = self.client.episode
        original = episode.versions[0].pid
        old = Stream("https://stream.example.invalid/old", "dash", version_pid=original)
        stale = replace(
            old, url="https://stream.example.invalid/stale", expires="2000-01-01T00:00:00Z"
        )
        fresh = replace(old, url="https://stream.example.invalid/fresh")
        with (
            patch.object(
                self.client,
                "resolve",
                side_effect=(
                    Playback((), (old,), selector="authenticated-uhd"),
                    Playback((), (stale, fresh), uhd_fallback=UHDFallback.NO_DASH_CANDIDATE),
                ),
            ) as resolve,
            patch.object(player.engine, "play") as play,
            patch.object(player, "inhibit"),
        ):
            self.window.play_episode(episode)
            self.wait_for(lambda: play.call_count == 1)
            player.stream = replace(old, expires=stale.expires)
            player.update(
                PlaybackStatus(
                    width=3840,
                    duration=120,
                    position=41,
                    paused=True,
                    error="Access denied",
                    access_denied=True,
                )
            )
            player.finished(False)
            self.wait_for(lambda: play.call_count == 2)
            resolve.assert_called_with(episode.pid, version_pid=original)
            self.assertEqual(resolve.call_count, 2)
            self.assertEqual(play.call_args.args, (fresh.url,))
            self.assertEqual(play.call_args.kwargs["start"], 41)
            self.assertTrue(play.call_args.kwargs["paused"])
            self.assertEqual(player._selector, "standard")
            self.assertEqual(player._uhd_fallback, UHDFallback.NO_DASH_CANDIDATE)

    def test_skip_controls_follow_playing_version_and_resume_position(self):
        from limegrove.playback import PlaybackStatus

        self.window.playback_confirmed = True
        player = self.window.player
        button = player.skip_button
        episode = self.client.episode
        self.state.record_progress(episode.pid, episode.title, 8, 120)
        original, described = episode.versions
        streams = (
            Stream(
                "https://stream.example.invalid/original",
                "hls",
                version_pid=original.pid,
                skip_segments=(
                    SkipSegment(0, 18, "intro"),
                    SkipSegment(24, 36, "recap"),
                    SkipSegment(50, 121, "intro"),
                ),
            ),
            Stream("https://stream.example.invalid/described", "hls", version_pid=described.pid),
        )
        playing = PlaybackStatus(width=1280, duration=120, position=8)
        with (
            patch.object(self.client, "resolve", return_value=Playback(episode.versions, streams)),
            patch.object(player.engine, "play") as play,
            patch.object(player.engine, "seek") as seek,
            patch.object(player, "inhibit"),
        ):
            self.window.play_episode(episode)
            self.wait_for(lambda: play.call_count == 1)
            self.assertEqual(play.call_args.kwargs["start"], 8)
            player.update(replace(playing, position=0, seeking=True))
            self.assertFalse(button.get_visible())

            player.update(playing)
            self.assertTrue(button.get_visible())
            self.assertEqual(button.get_label(), "Skip Intro")
            self.assertEqual(button.get_accessible_role(), self.Gtk.AccessibleRole.BUTTON)
            button.emit("clicked")
            seek.assert_called_once_with(18)
            player.update(replace(playing, seeking=True))
            self.assertFalse(button.get_visible())
            player.update(replace(playing, position=18))
            self.assertFalse(button.get_visible())

            player.update(replace(playing, position=24, paused=True))
            self.assertTrue(button.get_visible())
            self.assertEqual(button.get_label(), "Skip Recap")
            button.emit("clicked")
            seek.assert_called_with(36)
            player.update(replace(playing, position=50))
            self.assertFalse(button.get_visible())

            player.update(playing)
            self.assertTrue(button.get_visible())
            player.update(replace(playing, error="Transient stream error"))
            player.finished(False)
            self.assertTrue(play.call_args.args[0].endswith("/described"))
            player.update(playing)
            self.assertFalse(button.get_visible())
            button.emit("clicked")
            self.assertEqual(seek.call_count, 2)

    def test_episode_actions_follow_viewing_progress(self):
        from limegrove.playback import PlaybackStatus

        self.window.playback_confirmed = True
        player = self.window.player
        episode = self.client.episode
        self.window.open_programme(episode)
        self.wait_for(lambda: self.has_label("The description of the episode."))
        page = self.window.navigation.get_visible_page()

        def action(label):
            return next(
                widget
                for widget in self.widgets(page)
                if isinstance(widget, self.Gtk.Button)
                and (
                    widget.get_tooltip_text() == label
                    or (
                        isinstance(child := widget.get_child(), self.Adw.ButtonContent)
                        and child.get_label() == label
                    )
                )
            )

        with patch.object(player.engine, "play") as play, patch.object(player, "inhibit"):
            self.assertFalse(action("Restart").get_visible())
            action("Play").emit("clicked")
            self.wait_for(lambda: play.call_count == 1 and not page.get_mapped())
            player.update(PlaybackStatus(width=1280, duration=120, position=42))
            self.assertIsNone(self.state.progress(episode.pid))
            self.assertTrue(self.window.navigation.pop())
            self.wait_for(lambda: self.has_label("Resume", page))
            self.assertTrue(action("Restart").get_visible())
            self.assertEqual(self.state.progress(episode.pid).position, 42)

            player.update(PlaybackStatus(width=1280, duration=120, position=43))
            action("Resume").emit("clicked")
            self.wait_for(lambda: play.call_count == 2 and not page.get_mapped())
            self.assertEqual(play.call_args.kwargs["start"], 43)
            self.assertTrue(self.window.navigation.pop())
            self.wait_for(page.get_mapped)
            action("Restart").emit("clicked")
            self.wait_for(lambda: play.call_count == 3 and not page.get_mapped())
            self.assertEqual(play.call_args.kwargs["start"], 0)

            player.finished(True)
            self.wait_for(lambda: self.has_label("Play", page))
            self.assertFalse(action("Restart").get_visible())
            self.assertIsNone(self.state.progress(episode.pid))

    def test_tone_mapping_preference_applies_to_next_playback(self):
        player = self.window.player
        streams = self.client.resolve(self.client.episode.pid).streams
        settings = self.Gtk.Settings.get_default()
        self.addCleanup(
            settings.set_property,
            "gtk-enable-animations",
            settings.get_property("gtk-enable-animations"),
        )
        settings.set_property("gtk-enable-animations", False)
        with (
            patch.dict(os.environ, {"LIMEGROVE_VULKAN_SDR": ""}),
            patch.object(player.engine, "_start_playback") as start,
        ):
            player.play_streams(Playback((), streams), None, 0, None)
            self.assertTrue(start.call_args.kwargs["use_tone_map"])

            self.window.preferences()
            dialog = self.window.get_visible_dialog()
            tone_map = next(
                item
                for item in self.widgets(dialog)
                if isinstance(item, self.Adw.SwitchRow)
                and item.get_title() == "Tone Map HLG to SDR"
            )
            self.assertTrue(tone_map.get_active())
            self.wait_for(tone_map.get_sensitive)
            switch = next(
                item for item in self.widgets(tone_map) if isinstance(item, self.Gtk.Switch)
            )
            self.assertTrue(switch.activate())
            self.wait_for(lambda: not self.window.vulkan_sdr)
            self.assertEqual(start.call_count, 1)
            dialog.force_close()

            player.play_streams(Playback((), streams), None, 0, None)
            self.assertFalse(start.call_args.kwargs["use_tone_map"])

    def test_uhd_identity_picker_and_clear_apply_without_relaunch(self):
        self.window.preferences()
        dialog = self.window.get_visible_dialog()
        row = next(
            widget
            for widget in self.widgets(dialog)
            if isinstance(widget, self.Adw.ActionRow) and widget.get_title() == "UHD Identity"
        )
        controls = {
            item.get_tooltip_text() or item.get_label(): item
            for item in self.widgets(row)
            if isinstance(item, self.Gtk.Button)
        }
        choose, clear = controls["Import…"], controls["Clear UHD Identity"]
        self.wait_for(choose.get_sensitive)
        self.assertFalse(clear.get_sensitive())

        file = self.Gio.File.new_for_path("/synthetic/certificate.yaml")
        picker = Mock()
        picker.open_finish.return_value = file
        self.identity_store.import_file.return_value = Mock()
        with patch.object(self.Gtk, "FileDialog", return_value=picker):
            choose.emit("clicked")
            parent, _cancellable, selected = picker.open.call_args.args
            self.assertIs(parent, self.window)
            selected(picker, None)
        self.wait_for(clear.get_sensitive)
        self.identity_store.import_file.assert_called_once_with(
            file.get_path(), self.window.identity_cancellable
        )
        self.assertTrue(self.client.uhd_identity_configured)
        self.assertIn("Saved", row.get_subtitle())

        clear.emit("clicked")
        self.wait_for(choose.get_sensitive)
        self.identity_store.clear.assert_called_once_with(self.window.identity_cancellable)
        self.assertFalse(clear.get_sensitive())
        self.assertFalse(self.client.uhd_identity_configured)
