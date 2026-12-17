"""Viewport and focus behaviour on long catalogue and episode pages."""

from dataclasses import replace
from unittest.mock import patch

from test_gtk import GTKWindowTest


class CatalogueScaleTest(GTKWindowTest):
    def setUp(self):
        super().setUp()
        self.window.set_default_size(480, 600)
        self.wait_for(lambda: self.window.compact_layout and self.window.get_width() == 480)

    def test_long_grid_bounds_pictures_and_reuses_visible_artwork_on_return(self):
        from gi.repository import GdkPixbuf

        self.wait_for(lambda: self.has_label("Featured"))
        items = tuple(
            replace(
                self.client.episode, pid=f"m{i:07d}", image_url=f"https://example.invalid/{i}.jpg"
            )
            for i in range(120)
        )

        def decode(_stream, width, *_args):
            return GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, width, 88)

        with (
            patch.object(self.client, "fetch_artwork", return_value=b"image") as fetch,
            patch.object(GdkPixbuf.Pixbuf, "new_from_stream_at_scale", decode),
        ):
            self.window.render_home(items)
            grid = next(w for w in self.widgets() if isinstance(w, self.Gtk.FlowBox))
            adjustment = grid.get_ancestor(self.Gtk.ScrolledWindow).get_vadjustment()

            def loaded(cell):
                return any(
                    isinstance(w, self.Gtk.Picture) and w.get_paintable()
                    for w in self.widgets(cell)
                )

            self.wait_for(lambda: loaded(grid.get_child_at_index(0)))
            for count in range(24, 121, 24):
                cell = grid.get_child_at_index(count - 1)
                self.wait_for(lambda cell=cell: cell.get_height() > 0)
                adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())
                self.wait_for(lambda cell=cell: loaded(cell))
                if count < 120:
                    self.wait_for(lambda count=count: grid.get_child_at_index(count) is not None)
            self.assertFalse(loaded(grid.get_child_at_index(0)))
            self.wait_for(lambda: not self.window.artwork_requests)
            self.assertLess(fetch.call_count, len(items))
            calls = fetch.call_count
            self.window.stack.set_visible_child_name("live")
            self.wait_for(lambda: not grid.get_mapped())
            self.assertFalse(loaded(cell))
            self.window.stack.set_visible_child_name("home")
            self.wait_for(lambda cell=cell: loaded(cell))
            self.assertEqual(fetch.call_count, calls)
