import unittest

from limegrove.subtitles import SubtitleError, parse_captions, to_webvtt


class SubtitleTest(unittest.TestCase):
    def test_ttml_clock_offsets_frames_and_line_break(self):
        ttml = b"""<tt xmlns="http://www.w3.org/ns/ttml"
          xmlns:ttp="http://www.w3.org/ns/ttml#parameter" ttp:frameRate="25">
          <body><div begin="2s">
          <p begin="00:00:01:12" dur="250ms">Hi &amp; <span>hello</span><br/>Again</p>
          </div></body>
          </tt>"""
        self.assertEqual(
            to_webvtt(ttml),
            b"WEBVTT\n\n00:00:03.480 --> 00:00:03.730\nHi &amp; hello\nAgain\n",
        )

    def test_ticks_default_to_subframes_when_frame_rate_is_declared(self):
        ttml = b"""<tt xmlns:ttp="http://www.w3.org/ns/ttml#parameter"
                         ttp:frameRate="25" ttp:subFrameRate="2">
          <body><p begin="50t" end="00:00:01:24.1">Timed</p></body>
          </tt>"""
        self.assertIn(b"00:00:01.000 --> 00:00:01.980", to_webvtt(ttml))

    def test_webvtt_passes_through(self):
        vtt = b"WEBVTT\r\n\r\n00:03.200 --> 00:04.000\r\nCaption\r\n"
        self.assertEqual(to_webvtt(vtt), vtt)
        with self.assertRaises(SubtitleError):
            to_webvtt(b"WEBVTT\r\nNo timing\r\n")

    def test_caption_timeline_handles_overlaps_gaps_and_backward_seeks(self):
        captions = parse_captions(
            b"WEBVTT\r\n\r\n"
            b"cue-1\r\n00:01.000 --> 00:03.500 line:10%\r\n<c.voice>One &amp; two</c>\r\n\r\n"
            b"00:02.000 --> 00:02.500\r\nThree\r\n\r\n"
            b"00:05.000 --> 00:07.000\r\nLast line\r\n"
        )
        self.assertEqual(captions.at(0), ("", 1))
        self.assertEqual(captions.at(1), ("One & two", 2))
        self.assertEqual(captions.at(2.25), ("One & two\nThree", 2.5))
        self.assertEqual(captions.at(3.5), ("", 5))
        self.assertEqual(captions.at(7), ("", None))
        self.assertEqual(captions.at(1.5), ("One & two", 2))

    def test_rejects_entities_and_invalid_timing(self):
        for payload in (
            b"<!DOCTYPE tt [<!ENTITY surprise SYSTEM 'file:///tmp/example'>]><tt/>",
            b"<tt><body><p begin='nonsense' end='8s'>Hello</p></body></tt>",
        ):
            with self.assertRaises(SubtitleError):
                to_webvtt(payload)
