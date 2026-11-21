"""Offline coverage for signalled stream formats and protection."""

import json
import unittest

from limegrove.manifests import (
    ManifestError,
    Protection,
    dash_audio_labels,
    inspect_manifest,
    parse_manifest,
)


class DashManifestTests(unittest.TestCase):
    def test_audio_labels_use_roles_and_unambiguous_track_ids(self):
        period = """<Period>
            <AdaptationSet id="232" mimeType="audio/mp4" lang="en">
              <Accessibility schemeIdUri="urn:tva:metadata:cs:AudioPurposeCS:2007" value="1"/>
              <Role schemeIdUri="urn:mpeg:dash:role:2011" value="alternate"/>
              <AudioChannelConfiguration
                schemeIdUri="urn:mpeg:dash:23003:3:audio_channel_configuration:2011" value="2"/>
              <Representation codecs="mp4a.40.2"/>
            </AdaptationSet>
            <AdaptationSet id="1" mimeType="audio/mp4" lang="en">
              <Role schemeIdUri="urn:mpeg:dash:role:2011" value="main"/>
              <AudioChannelConfiguration
                schemeIdUri="urn:mpeg:dash:23003:3:audio_channel_configuration:2011" value="2"/>
              <Representation codecs="mp4a.40.2"/>
            </AdaptationSet>
            <AdaptationSet id="3" mimeType="audio/mp4" lang="en">
              <Role schemeIdUri="urn:mpeg:dash:role:2011" value="alternate"/>
              <Representation codecs="mp4a.40.2"/>
            </AdaptationSet>
            </Period>"""
        self.assertEqual(
            dash_audio_labels(f'<MPD type="dynamic">{period}</MPD>'),
            {"1": "Main Stereo", "232": "Audio Description Stereo"},
        )
        self.assertEqual(dash_audio_labels(f"<MPD>{period}{period}</MPD>"), {})
        duplicated = period.replace('id="3"', 'id="232"')
        self.assertEqual(dash_audio_labels(f"<MPD>{duplicated}</MPD>"), {"1": "Main Stereo"})
        unspecified_codec = period.replace(' codecs="mp4a.40.2"', "", 1)
        self.assertEqual(dash_audio_labels(f"<MPD>{unspecified_codec}</MPD>"), {"1": "Main Stereo"})

    def test_reports_inherited_colour_and_main_10(self):
        report = parse_manifest(
            """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">
            <Period>
              <AdaptationSet mimeType="video/mp4" frameRate="50">
                <EssentialProperty schemeIdUri="urn:mpeg:mpegB:cicp:ColourPrimaries" value="9"/>
                <EssentialProperty schemeIdUri="urn:mpeg:mpegB:cicp:TransferCharacteristics" value="14"/>
                <SupplementalProperty schemeIdUri="urn:mpeg:mpegB:cicp:TransferCharacteristics" value="18"/>
                <Representation id="ignored" width="3840" height="2160" bandwidth="20000000"
                                codecs="hvc1.2.4.L153.B0" />
              </AdaptationSet>
              <AdaptationSet mimeType="audio/mp4">
                <Representation codecs="mp4a.40.2" />
              </AdaptationSet>
            </Period>
            </MPD>"""
        )
        video, audio = report.representations
        self.assertEqual(report.kind, "dash")
        self.assertEqual(report.protection, Protection.CLEAR)
        self.assertFalse(report.dynamic)
        self.assertEqual(video.kind, "video")
        self.assertEqual((video.width, video.height, video.frame_rate), (3840, 2160, 50))
        self.assertEqual(video.codecs, ("hvc1.2.4.L153.B0",))
        self.assertEqual(video.bandwidth, 20_000_000)
        self.assertEqual(video.video_profile, "HEVC Main 10")
        self.assertEqual(video.color_primaries, "BT.2020")
        self.assertEqual(video.transfer, "HLG")
        self.assertEqual(audio.kind, "audio")
        self.assertIsNone(audio.transfer)

    def test_uhd_dimensions_do_not_imply_hdr_or_main_10(self):
        report = parse_manifest(
            """<MPD type="dynamic"><Period><AdaptationSet>
            <Representation width="3840" height="2160" codecs="hev1.1.6.L150"
                            frameRate="24000/1001"/>
            </AdaptationSet></Period></MPD>"""
        )
        video = report.representations[0]
        self.assertTrue(report.dynamic)
        self.assertEqual(video.video_profile, "HEVC Main")
        self.assertAlmostEqual(video.frame_rate, 24000 / 1001)
        self.assertIsNone(video.transfer)

    def test_protection_at_representation_and_adaptation_levels(self):
        report = parse_manifest(
            """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" xmlns:cenc="urn:mpeg:cenc:2013">
            <Period>
              <AdaptationSet contentType="video">
                <ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011"/>
                <Representation codecs="avc1.640028"/>
              </AdaptationSet>
              <AdaptationSet>
                <Representation codecs="mp4a.40.2">
                  <ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed">
                    <cenc:pssh>synthetic-key-data</cenc:pssh>
                  </ContentProtection>
                </Representation>
              </AdaptationSet>
              <AdaptationSet><Representation mimeType="text/vtt"/></AdaptationSet>
            </Period>
            </MPD>"""
        )
        self.assertEqual(report.protection, Protection.PROTECTED)
        self.assertEqual(report.protection_methods, ("MPEG-4 protection", "Widevine"))
        self.assertEqual(
            [rep.protection for rep in report.representations],
            [Protection.PROTECTED, Protection.PROTECTED, Protection.CLEAR],
        )
        self.assertNotIn("synthetic-key-data", json.dumps(report.as_dict()))

    def test_rejects_dtd_foreign_xml_and_empty_presentation(self):
        for document in (
            b'<!DOCTYPE MPD [<!ENTITY uri "https://invalid.example/private">]><MPD/>',
            b"<html>Error</html>",
            b"<MPD><Period>",
            b"<MPD><Period /></MPD>",
            b"\xff\xfe<\x00",
            b"a" * 4_000_001,
        ):
            with self.subTest(document=document[:15]), self.assertRaises(ManifestError):
                parse_manifest(document)


class HlsManifestTests(unittest.TestCase):
    def test_master_reports_formats_and_defers_protection(self):
        playlist = (
            "#EXTM3U\r\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1920x1080,FRAME-RATE=25.000,"
            'CODECS="avc1.640028,mp4a.40.2",VIDEO-RANGE=SDR\r\n'
            "hd.m3u8?token=synthetic-access-token\r\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=20000000,RESOLUTION=3840x2160,FRAME-RATE=50.000,"
            'CODECS="hev1.2.4.L153.B0,mp4a.40.2",VIDEO-RANGE=HLG\r\n'
            "https://cdn.invalid/private/uhd.m3u8\r\n"
        ).encode("utf-8-sig")
        report = parse_manifest(playlist)
        self.assertEqual(report.kind, "hls")
        self.assertEqual(report.protection, Protection.UNKNOWN)
        self.assertIsNone(report.dynamic)
        hd, uhd = report.representations
        self.assertEqual((hd.height, hd.transfer, hd.frame_rate), (1080, "SDR", 25))
        self.assertEqual(hd.codecs, ("avc1.640028", "mp4a.40.2"))
        self.assertEqual((uhd.height, uhd.transfer, uhd.frame_rate), (2160, "HLG", 50))
        self.assertEqual(uhd.video_profile, "HEVC Main 10")
        self.assertNotIn("synthetic-access-token", json.dumps(report.as_dict()))
        self.assertNotIn("cdn.invalid", repr(report))

    def test_media_detects_keys_even_if_later_segments_are_clear(self):
        report = parse_manifest(
            "#EXTM3U\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.invalid/key?token=a,b"\n'
            "#EXTINF:4,\na.ts\n"
            "#EXT-X-KEY:METHOD=NONE\n"
            "#EXTINF:4,\nb.ts\n#EXT-X-ENDLIST\n"
        )
        self.assertEqual(report.protection, Protection.PROTECTED)
        self.assertEqual(report.protection_methods, ("AES-128",))
        self.assertFalse(report.dynamic)
        self.assertEqual(report.representations, ())

    def test_live_media_reports_clear_without_keys(self):
        report = parse_manifest("#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\nclip.ts\n")
        self.assertEqual(report.protection, Protection.CLEAR)
        self.assertTrue(report.dynamic)

    def test_master_session_key_is_protected(self):
        report = parse_manifest(
            "#EXTM3U\n#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES,"
            'KEYFORMAT="com.apple.streamingkeydelivery",URI="skd://secret"\n'
            "#EXT-X-STREAM-INF:BANDWIDTH=100\nvideo.m3u8"
        )
        self.assertEqual(report.protection, Protection.PROTECTED)
        self.assertEqual(report.protection_methods, ("FairPlay Streaming", "SAMPLE-AES"))
        self.assertNotIn("secret", repr(report))

    def test_malformed_playlist(self):
        for playlist in (
            "#EXTM3U",
            "#EXTM3U\n#EXT-X-KEY:URI=secret",
            "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1",
            "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,BANDWIDTH=2\nvideo.m3u8",
            '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="unterminated',
        ):
            with self.subTest(playlist=playlist), self.assertRaises(ManifestError):
                parse_manifest(playlist)


class ManifestInspectionTests(unittest.TestCase):
    def test_dash_initialization_selects_highest_hevc_representation_at_effective_origin(self):
        manifest = """
        <MPD type="static">
          <BaseURL>video/</BaseURL>
          <Period><BaseURL>programme/</BaseURL>
            <AdaptationSet contentType="video" codecs="hvc1.2.4.L153.B0">
              <SegmentTemplate initialization="$RepresentationID$/IS-$Bandwidth$.mp4"/>
              <Representation id="lower" width="3840" height="2160" bandwidth="10000000"/>
              <Representation id="higher" width="3840" height="2160" bandwidth="20000000">
                <SegmentTemplate duration="4000"/>
                <BaseURL>representations/</BaseURL>
              </Representation>
            </AdaptationSet>
          </Period>
        </MPD>
        """
        url = "https://cdn.invalid/redirected/film.mpd?signature=fixture"
        result = inspect_manifest(manifest, url, self.fail, include_initialization=True)
        self.assertEqual(
            result.initialization_url,
            "https://cdn.invalid/redirected/video/programme/representations/higher/IS-20000000.mp4",
        )
        self.assertNotIn("cdn.invalid", repr(result))
        self.assertNotIn("higher", json.dumps(result.as_dict()))
        self.assertIsNone(inspect_manifest(manifest, url, self.fail).initialization_url)

    def test_dash_initialization_skips_unsuitable_addresses_and_presentations(self):
        manifest = """
        <MPD type="{kind}"><Period><AdaptationSet>
          {element}
          <Representation id="4k" codecs="hev1.2.4.L153.B0" height="2160"/>
        </AdaptationSet></Period></MPD>
        """
        for kind, element in (
            ("static", '<SegmentTemplate initialization="//other.invalid/init.mp4"/>'),
            ("static", '<SegmentTemplate initialization="//cdn.invalid:444/init.mp4"/>'),
            ("static", '<SegmentTemplate initialization="init-$Number$.mp4"/>'),
            ("static", '<SegmentTemplate initialization="movie.mpd?alternate=fixture"/>'),
            ("static", '<SegmentBase><Initialization range="0-512"/></SegmentBase>'),
            ("static", '<ContentProtection/><SegmentTemplate initialization="init.mp4"/>'),
            ("dynamic", '<SegmentTemplate initialization="init.mp4"/>'),
        ):
            with self.subTest(kind=kind, element=element):
                result = inspect_manifest(
                    manifest.format(kind=kind, element=element),
                    "https://cdn.invalid/movie.mpd",
                    self.fail,
                    include_initialization=True,
                )
                self.assertIsNone(result.initialization_url)

    def test_selects_verified_child_against_effective_master_url(self):
        master = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080\n1080.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720\n"
            "720.m3u8?token=fixture-child-token\n"
        )
        requested = []

        def fetch(url):
            requested.append(url)
            if "1080.m3u8" in url:
                return b"#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=private\n#EXTINF:4,\na.ts", url
            return (
                b"#EXTM3U\n#EXTINF:4,\nb.ts\n#EXT-X-ENDLIST",
                "https://cdn.invalid/resolved.m3u8?token=fixture-effective-token",
            )

        result = inspect_manifest(master, "https://cdn.invalid/redirected/master.m3u8", fetch)
        self.assertEqual(
            requested,
            [
                "https://cdn.invalid/redirected/1080.m3u8",
                "https://cdn.invalid/redirected/720.m3u8?token=fixture-child-token",
            ],
        )
        self.assertEqual(result.manifest.protection, Protection.UNKNOWN)
        self.assertEqual(
            [
                (variant.representation.height, variant.media.protection)
                for variant in result.variants
            ],
            [(1080, Protection.PROTECTED), (720, Protection.CLEAR)],
        )
        self.assertEqual(
            result.playable_url, "https://cdn.invalid/resolved.m3u8?token=fixture-effective-token"
        )
        self.assertNotIn("token", json.dumps(result.as_dict()))
        self.assertNotIn("token", repr(result))

    def test_rejects_cross_origin_unavailable_and_separate_renditions(self):
        master = (
            "#EXTM3U\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=5,AUDIO="audio"\nseparate.m3u8\n'
            "#EXT-X-STREAM-INF:BANDWIDTH=4\n//elsewhere.invalid/out.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=3\nredirect.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2\nunavailable.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1\nclear.m3u8\n"
        )
        requested = []

        def fetch(url):
            requested.append(url)
            if url.endswith("redirect.m3u8"):
                return b"#EXTM3U\n#EXTINF:4,\nsegment.ts", "https://elsewhere.invalid/out.m3u8"
            return None

        result = inspect_manifest(master, "https://cdn.invalid/master.m3u8", fetch, max_children=2)
        self.assertEqual(
            requested,
            ["https://cdn.invalid/redirect.m3u8", "https://cdn.invalid/unavailable.m3u8"],
        )
        self.assertIsNone(result.playable_url)
        self.assertEqual(result.variants, ())

    def test_clear_and_protected_primary_manifests_need_no_child_fetch(self):
        def unexpected_fetch(_url):
            self.fail("Received an unexpected child request")

        url = "https://cdn.invalid/test.m3u8"
        clear = inspect_manifest("#EXTM3U\n#EXTINF:4,\na.ts", url, unexpected_fetch)
        self.assertEqual(clear.playable_url, url)
        protected = inspect_manifest(
            "#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=secret\n#EXTINF:4,\na.ts",
            url,
            unexpected_fetch,
        )
        self.assertIsNone(protected.playable_url)
