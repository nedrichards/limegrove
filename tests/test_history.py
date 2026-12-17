"""Exercise Continue Watching with a temporary SQLite database."""

from unittest.mock import patch

from test_gtk import GTKWindowTest


class HistoryTest(GTKWindowTest):
    def populate(self, count):
        for index in range(count):
            self.state.record_progress(f"m{index:07}", f"Test & Episode {index}", index + 1, 300)
        entries = self.state.continue_watching()
        self.window.refresh_continue()
        self.wait_for(lambda: self.window.home_history.entries == entries[:3])
        return entries

    def forget_button(self, row):
        return next(
            widget
            for widget in self.widgets(row)
            if isinstance(widget, self.Gtk.Button)
            and (widget.get_tooltip_text() or "").startswith("Forget Progress")
        )

    def undo(self):
        def find():
            return next(
                (
                    widget
                    for widget in self.widgets(self.window.overlay)
                    if isinstance(widget, self.Gtk.Button)
                    and widget.get_label() == "Undo"
                    and widget.get_mapped()
                ),
                None,
            )

        self.wait_for(find)
        find().emit("clicked")

    def test_history_limit_and_undo(self):
        window = self.window
        window.set_default_size(360, 360)
        entries = self.populate(5)
        self.wait_for(lambda: window.get_width() == 360)
        home = window.home_history
        self.assertTrue(home.more.get_visible())
        self.assertIsNone(home.rows.get_row_at_index(3))
        home.more.emit("clicked")
        self.wait_for(lambda: window.full_history.entries == entries)
        full = window.full_history
        self.assertEqual(window.navigation.get_visible_page_tag(), "history")
        self.assertIsNotNone(full.rows.get_row_at_index(4))
        control = self.forget_button(full.rows.get_row_at_index(2))
        self.assertIn(entries[2].title, control.get_tooltip_text())
        control.grab_focus()
        control.emit("clicked")
        self.wait_for(lambda: len(full.entries) == 4)
        self.assertIsNone(self.state.progress(entries[2].pid))
        self.assertTrue(full.rows.get_row_at_index(2).has_focus())
        self.undo()
        self.wait_for(lambda: full.entries == entries)
        self.assertIsNotNone(full.rows.get_row_at_index(4))
        self.assertEqual(self.state.continue_watching(), entries)
        self.assertTrue(window.navigation.pop())
        self.wait_for(home.rows.get_mapped)
        self.assertEqual(home.entries, entries[:3])

    def scroll_to_row(self, rows, index):
        scroll = rows.get_ancestor(self.Gtk.ScrolledWindow).get_vadjustment()
        while rows.get_row_at_index(index) is None:
            last = rows.get_last_child()
            self.wait_for(
                lambda last=last: (
                    last.get_height() > 0 and scroll.get_upper() > scroll.get_page_size()
                )
            )
            scroll.set_value(scroll.get_upper() - scroll.get_page_size())
            self.wait_for(lambda last=last: rows.get_last_child() is not last)

    def test_short_history_can_grow_past_the_first_batch(self):
        self.window.set_default_size(360, 360)
        entries = self.populate(5)
        self.window.home_history.more.emit("clicked")
        view = self.window.full_history
        self.wait_for(lambda: view.entries == entries)
        for index in range(5, 35):
            self.state.record_progress(f"m{index:07}", f"Episode {index}", 10, 300)
        self.window.refresh_continue()
        self.wait_for(lambda: len(view.entries) == 35)
        self.scroll_to_row(view.rows, 34)
        self.assertIsNone(view.rows.get_row_at_index(35))

    def test_history_deep_removal_preserves_neighbours(self):
        entries = self.populate(50)
        self.window.home_history.more.emit("clicked")
        view = self.window.full_history
        self.wait_for(lambda: view.entries == entries)
        rows = view.rows
        self.assertIsNone(rows.get_row_at_index(49))
        self.scroll_to_row(rows, 25)
        neighbour = rows.get_row_at_index(25)
        self.forget_button(rows.get_row_at_index(24)).emit("clicked")
        self.wait_for(lambda: len(view.entries) == 49)
        self.assertIs(rows.get_row_at_index(24), neighbour)
        self.assertEqual(view.entries[24], entries[25])
        self.undo()
        self.wait_for(lambda: view.entries == entries)
        self.assertIs(rows.get_row_at_index(25), neighbour)

    def test_history_active_episode_protected_and_last_removal(self):
        window = self.window
        episode = self.client.episode
        window.playback_confirmed = True
        self.state.record_progress(episode.pid, episode.title, 40, 60)
        with patch.object(window.player.engine, "play") as play:
            window.play_episode(episode)
            self.wait_for(lambda: play.called)
            window.navigation.pop()
            view = window.home_history
            self.wait_for(lambda: view.entries and view.active == episode.pid)
            self.assertFalse(view.more.get_visible())
            control = self.forget_button(view.rows.get_row_at_index(0))
            self.assertFalse(control.get_sensitive())
            self.assertIn("Stop playback", view.rows.get_row_at_index(0).get_subtitle())
            control.emit("clicked")
            window.stop_playback()
            self.wait_for(lambda: view.active is None)
        self.assertIsNotNone(self.state.progress(episode.pid))
        self.forget_button(view.rows.get_row_at_index(0)).emit("clicked")
        self.wait_for(lambda: not view.body.get_visible())
        self.assertIsNone(self.state.progress(episode.pid))
        self.undo()
        self.wait_for(view.body.get_visible)
        self.assertEqual(self.state.progress(episode.pid).position, 40)

    def test_history_write_failure_keeps_control_and_position(self):
        entries = self.populate(1)
        control = self.forget_button(self.window.home_history.rows.get_row_at_index(0))
        with (
            patch.object(self.state, "forget_progress", side_effect=OSError),
            patch.object(self.window, "toast") as toast,
        ):
            control.emit("clicked")
            self.wait_for(lambda: toast.called)
            self.assertTrue(control.get_sensitive())
        self.assertEqual(self.state.continue_watching(), entries)
