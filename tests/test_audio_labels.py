import unittest

from limegrove.audio_labels import audio_track_labels


class AudioLabelsTest(unittest.TestCase):
    def test_bbc_hls_renditions_have_distinct_labels(self):
        self.assertEqual(
            audio_track_labels(
                [
                    ("fixture/audio-Main Stereo", None, "en"),
                    ("fixture/audio-Audio Description Stereo", None, "en"),
                ]
            ),
            ("Main Stereo", "Audio Description Stereo"),
        )

    def test_keeps_explicit_titles_and_languages(self):
        self.assertEqual(
            audio_track_labels(
                [
                    ("fixture/audio-Main Stereo", "Original broadcast", "en"),
                    ("fixture/audio-other", None, "cy"),
                ]
            ),
            ("Original broadcast", "cy"),
        )

    def test_numbers_unknown_duplicate_languages_without_exposing_stream_ids(self):
        self.assertEqual(
            audio_track_labels(
                [
                    ("fixture/audio-1", None, "en"),
                    ("fixture/audio-2", None, "en"),
                    ("fixture/audio-Audio Description Stereo private", None, None),
                ]
            ),
            ("en (1)", "en (2)", "Audio 3"),
        )
