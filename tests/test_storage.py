import tempfile
import unittest
from pathlib import Path

from limegrove.storage import State


class StateTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.sqlite3"
        self.state = State(self.path)

    def test_saved_programmes_are_idempotent_and_persistent(self):
        self.state.save_programme("p0123456", "Series")
        self.state.save_programme("p0123456", "New title")
        saved = State(self.path).saved()
        self.assertEqual([(entry.pid, entry.title) for entry in saved], [("p0123456", "New title")])
        self.state.remove_programme("p0123456")
        self.assertEqual(self.state.saved(), [])

    def test_resume_and_completion(self):
        self.state.record_progress("p0123456", "Episode", 10, 50)
        self.state.record_progress("p0123456", "Episode", 11, 50)
        self.state.record_progress("p0123456", "Episode", float("inf"), 50)
        self.assertEqual(State(self.path).progress("p0123456").position, 11)
        self.assertEqual(len(self.state.continue_watching()), 1)
        self.state.clear_progress("p0123456")
        self.assertIsNone(self.state.progress("p0123456"))

    def test_forget_and_undo_preserve_recency_saved_and_newer_playback(self):
        self.state.save_programme("series", "Series")
        for i in range(5):
            self.state.record_progress(
                f"pid{i}", f"Episode {i}", 15, 60, "https://example.invalid/image"
            )
        entries = self.state.continue_watching()
        self.assertEqual(self.state.continue_watching(limit=3), entries[:3])
        removed = entries[2]
        self.assertTrue(self.state.forget_progress(removed))
        self.assertIsNone(self.state.progress(removed.pid))
        self.assertFalse(self.state.forget_progress(removed))
        self.assertTrue(self.state.restore_progress(removed))
        self.assertEqual(State(self.path).continue_watching(), entries)
        self.assertTrue(self.state.is_saved("series"))
        self.state.record_progress(removed.pid, removed.title, 42, 60)
        self.assertFalse(self.state.forget_progress(removed))
        self.assertFalse(self.state.restore_progress(removed))
        self.assertEqual(self.state.progress(removed.pid).position, 42)

    def test_live_or_unknown_duration_is_not_resumable(self):
        self.state.record_progress("p0123456", "Live", 10, 0)
        self.assertEqual(self.state.continue_watching(), [])

    def test_autoplay_setting_persists(self):
        self.assertTrue(self.state.autoplay_next())
        self.state.set_autoplay_next(False)
        self.assertFalse(State(self.path).autoplay_next())

    def test_tv_licence_confirmation_persists_until_cleared(self):
        self.assertFalse(self.state.tv_licence_confirmed())
        self.state.set_tv_licence_confirmed(True)
        reopened = State(self.path)
        self.assertTrue(reopened.tv_licence_confirmed())
        reopened.set_tv_licence_confirmed(False)
        self.assertFalse(State(self.path).tv_licence_confirmed())

    def test_vulkan_sdr_defaults_on_and_persists_an_explicit_choice(self):
        self.assertTrue(self.state.vulkan_sdr())
        self.state.set_autoplay_next(False)
        self.assertTrue(State(self.path).vulkan_sdr())

        self.state.set_vulkan_sdr(False)
        reopened = State(self.path)
        self.assertFalse(reopened.vulkan_sdr())
        self.assertFalse(reopened.autoplay_next())

        reopened.set_vulkan_sdr(True)
        self.assertTrue(State(self.path).vulkan_sdr())
