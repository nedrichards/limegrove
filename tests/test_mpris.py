"""Exercise the desktop MPRIS interface on a private session bus."""

import os
import subprocess
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock


@unittest.skipUnless(os.environ.get("LIMEGROVE_MPRIS_TESTS") == "1", "requires a private D-Bus")
class MediaControlsTest(unittest.TestCase):
    def test_properties_and_media_key_methods(self):
        from gi.repository import GLib

        from limegrove.mpris import MediaControls

        engine = Mock()
        present, stop, set_volume = Mock(), Mock(), Mock()
        controls = MediaControls(engine, present=present, stop=stop, set_volume=set_volume)
        self.addCleanup(controls.close)
        controls.new_track()
        controls.update(
            SimpleNamespace(
                position=10.0, timeline_position=10.0, duration=60.0, error=None, paused=False
            ),
            "Test episode",
        )
        loop = GLib.MainLoop()
        results = []

        def call(*args):
            return subprocess.run(
                [
                    "gdbus",
                    "call",
                    "--session",
                    "--dest",
                    "org.mpris.MediaPlayer2.com.nedrichards.Limegrove",
                    "--object-path",
                    "/org/mpris/MediaPlayer2",
                    "--method",
                    *args,
                ],
                text=True,
                capture_output=True,
                check=True,
                timeout=5,
            ).stdout

        def client():
            try:
                results.append(
                    call("org.freedesktop.DBus.Properties.GetAll", "org.mpris.MediaPlayer2.Player")
                )
                call("org.mpris.MediaPlayer2.Player.Pause")
                call("org.mpris.MediaPlayer2.Player.Play")
                call("org.mpris.MediaPlayer2.Player.Seek", "--", "-2000000")
                call("org.mpris.MediaPlayer2.Player.Seek", "60000000")
                call(
                    "org.mpris.MediaPlayer2.Player.SetPosition",
                    "/com/nedrichards/Limegrove/Track/1",
                    "42000000",
                )
                call(
                    "org.freedesktop.DBus.Properties.Set",
                    "org.mpris.MediaPlayer2.Player",
                    "Rate",
                    "<0.0>",
                )
                results.append(
                    call(
                        "org.freedesktop.DBus.Properties.Get",
                        "org.mpris.MediaPlayer2.Player",
                        "Rate",
                    )
                )
                call(
                    "org.freedesktop.DBus.Properties.Set",
                    "org.mpris.MediaPlayer2.Player",
                    "Volume",
                    "<0.4>",
                )
                call("org.mpris.MediaPlayer2.Raise")
                call("org.mpris.MediaPlayer2.Player.Stop")
            except (OSError, subprocess.SubprocessError) as error:
                results.append(error)
            finally:
                GLib.idle_add(loop.quit)

        def start():
            threading.Thread(target=client, daemon=True).start()
            return GLib.SOURCE_REMOVE

        GLib.timeout_add(300, start)
        loop.run()
        self.assertEqual(len(results), 2, results)
        self.assertIn("Test episode", results[0])
        self.assertIn("'Playing'", results[0])
        self.assertIn("/com/nedrichards/Limegrove/Track/1", results[0])
        self.assertEqual(results[1].strip(), "(<1.0>,)")
        self.assertEqual(engine.pause.call_count, 2)
        engine.resume.assert_called_once_with()
        self.assertEqual([call.args for call in engine.seek.call_args_list], [(8.0,), (42.0,)])
        set_volume.assert_called_once_with(0.4)
        present.assert_called_once_with()
        stop.assert_called_once_with()
