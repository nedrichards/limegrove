"""Offline BBC service tests using reduced recordings and a loopback origin."""

from __future__ import annotations

import json
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from limegrove.bbc import BBCClient, BBCError, Programme, SkipSegment, UHDFallback, parse_pid
from limegrove.bbc_http import BBCTransport

FIXTURES = Path(__file__).with_name("fixtures")
EPISODE = "p0f0tcfq"
PROGRAMME = "p0f0t5dp"
VERSION = "p0fjpd2b"
CHANNEL = "bbc_one_london"
CATALOGUE = "https://catalogue.example.invalid"
SELECTOR = "https://selector.example.invalid"
WEBSITE = "https://www.bbc.co.uk"
VOD_XML = f"/mediaset/iptv-all/vpid/{VERSION}/format/xml"
VOD_JSON = f"/mediaset/pc/vpid/{VERSION}/format/json"
LIVE_JSON = f"/mediaset/pc/vpid/{CHANNEL}/format/json"


def fixture(name):
    return (FIXTURES / f"bbc_{name}").read_bytes()


def skip_interaction(kind, start, end):
    return {
        "type": "skip",
        "subtype": kind,
        "interaction_points": {"show_from": start, "skip_to": end},
    }


class FixtureTransport:
    allow_loopback = False

    def __init__(self, replies):
        self.replies = replies
        self.requests = []

    def get(self, url, *, limit=None, same_origin=False):
        self.requests.append(url)
        result = self.replies.get(urlsplit(url).path)
        if result is None:
            raise BBCError("Missing test response.", status=404)
        if isinstance(result, BBCError):
            raise result
        if isinstance(result, dict):
            return json.dumps(result).encode()
        return result

    def get_with_url(self, url, *, limit=None, follow_redirects=True, same_origin=False):
        return self.get(url, limit=limit, same_origin=same_origin), url


def replies():
    catalogue = json.loads(fixture("catalogue.json"))
    return {
        f"/episodes/{EPISODE}": catalogue["episode"],
        f"/episodes/{PROGRAMME}": {"episodes": []},
        f"/programmes/{PROGRAMME}/episodes": catalogue["series"],
        f"/programmes/{EPISODE}/episodes": catalogue["single"],
        "/categories": catalogue["categories"],
        "/categories/drama-and-soaps/programmes": catalogue["category"],
        "/channels": catalogue["channels"],
        "/new-search": catalogue["search"],
        "/iplayer": fixture("featured.html"),
        VOD_XML: fixture("vod_selector.xml"),
        VOD_JSON: fixture("vod_selector.json"),
        LIVE_JSON: fixture("live_selector.json"),
    }


class BBCServiceTest(unittest.TestCase):
    def setUp(self):
        self.transport = FixtureTransport(replies())
        self.client = BBCClient(
            transport=self.transport,
            catalogue=CATALOGUE,
            selector=SELECTOR,
            event_selector=SELECTOR,
            website=WEBSITE,
            uhd_selector=None,
        )

    def test_red_button_only_lists_current_programme(self):
        now = datetime.now(UTC)
        self.transport.replies["/schedules"] = {
            "service": {"name": "Red Button One"},
            "items": [
                {
                    "episode": {"title": "Expired"},
                    "published_time": {
                        "start": (now - timedelta(hours=2)).isoformat(),
                        "end": (now - timedelta(hours=1)).isoformat(),
                    },
                },
                {
                    "episode": {"title": "Current Event"},
                    "published_time": {
                        "start": (now - timedelta(hours=1)).isoformat(),
                        "end": (now + timedelta(hours=1)).isoformat(),
                    },
                },
            ],
        }
        (channel,) = self.client.live_specials()
        self.assertEqual(
            (channel.id, channel.title, channel.event),
            ("red_button_one", "Red Button One", "Current Event"),
        )
        self.assertEqual(channel.ends_at, now + timedelta(hours=1))
        self.assertTrue(self.transport.requests[-1].endswith("serviceId=red_button_one"))
        self.transport.replies["/schedules"]["items"].pop()
        self.assertEqual(self.client.live_specials(), ())

    def test_red_button_prefers_native_hd_with_standard_fallback(self):
        native = "/mediaset/iptv-native-hd/cvid/urn:bbc:pips:pid:red_button_one/format/json/cors/1"
        standard = "/mediaset/pc/vpid/red_button_one/format/json"
        self.transport.replies[native] = {
            "media": [
                {
                    "kind": "video",
                    "height": "720",
                    "encoding": "h264",
                    "connection": [
                        {"href": "https://example.invalid/live.m3u8", "transferFormat": "hls"}
                    ],
                },
                {
                    "kind": "video",
                    "height": "1080",
                    "encoding": "h265",
                    "connection": [
                        {"href": "https://example.invalid/live.mpd", "transferFormat": "dash"}
                    ],
                },
            ]
        }
        streams = self.client.resolve_live("red_button_one").streams
        self.assertEqual(
            [(stream.height, stream.format) for stream in streams], [(1080, "dash"), (720, "hls")]
        )
        del self.transport.replies[native]
        self.transport.replies[standard] = self.transport.replies[LIVE_JSON]
        self.assertTrue(self.client.resolve_live("red_button_one").streams)
        self.assertTrue(self.transport.requests[-1].endswith(standard))

    def test_pid_parsing(self):
        for value in (
            EPISODE,
            f" https://www.bbc.co.uk/iplayer/episode/{EPISODE}/wild-isles?q=ignored ",
            f"http://bbc.com/programmes/{EPISODE}",
        ):
            with self.subTest(value=value):
                self.assertEqual(parse_pid(value), EPISODE)
        self.assertEqual(
            parse_pid(f"https://www.bbc.co.uk/iplayer/episodes/{PROGRAMME}"), PROGRAMME
        )
        for value in (
            "https://bbc.co.uk.attacker.invalid/iplayer/episode/p0f0tcfq",
            "https://user:secret@bbc.co.uk/iplayer/episode/p0f0tcfq",
            "https://www.bbc.co.uk/iplayer/episode/p0f0tcfqbad",
            "file:///iplayer/episode/p0f0tcfq",
            "https://[boom",
        ):
            with self.subTest(value=value):
                with self.assertRaises(BBCError):
                    parse_pid(value)

    def test_discovery_and_series_metadata(self):
        self.assertEqual(self.client.featured()[0].title, "BBC Children in Need")
        self.assertEqual(self.client.collections()[0].id, "m001bm54")
        self.assertEqual(self.client.search(" ")[0:1], ())
        results = self.client.search("wild isles & 5")
        self.assertIn("q=wild+isles+%26+5", self.transport.requests[-1])
        self.assertEqual(
            [(item.pid, item.kind) for item in results],
            [
                (PROGRAMME, "programme"),
                (EPISODE, "episode"),
            ],
        )
        self.assertEqual(self.client.category("drama-and-soaps")[0].pid, PROGRAMME)
        self.assertEqual(self.client.categories()[0].id, "drama-and-soaps")
        self.assertEqual(self.client.programme(PROGRAMME).title, "Wild Isles")
        episode, extra = self.client.episodes(PROGRAMME)
        self.assertEqual(episode.pid, EPISODE)
        self.assertEqual(episode.series_title, "Series 1")
        self.assertEqual(extra.series_title, "Extras")
        self.assertTrue(episode.requires_sign_in and episode.requires_tv_licence)
        self.assertTrue(episode.uhd)
        self.assertEqual(episode.available_until, "2099-01-01T00:00:00Z")
        self.assertEqual(self.client.episodes(EPISODE), (episode,))
        self.assertEqual(
            self.client.programme(f"https://www.bbc.co.uk/iplayer/episodes/{EPISODE}"),
            episode,
        )

    def test_episode_pages_publish_playable_entries_before_a_later_error(self):
        first = self.transport.replies[f"/programmes/{PROGRAMME}/episodes"]["programme_episodes"]
        playable = next(entry for entry in first["elements"] if entry["id"] == EPISODE)
        first = {**first, "per_page": 1, "count": 2, "elements": [playable]}
        on_partial = Mock()

        def page(_pid, number):
            if number == 1:
                return first
            self.assertEqual(on_partial.call_args.args[0][0].pid, EPISODE)
            raise BBCError("A later page is unavailable.")

        with patch.object(self.client, "_episode_page", side_effect=page):
            with self.assertRaisesRegex(BBCError, "later page"):
                self.client.episodes(PROGRAMME, on_partial=on_partial)
        self.assertEqual(on_partial.call_args.args[0][0].pid, EPISODE)

    def test_collection_and_uhd_listing(self):
        results = self.transport.replies["/new-search"]["new_search"]["results"]
        group = json.dumps({"entities": {"elements": results}})
        self.transport.replies["/iplayer/group/m001bm54"] = (
            f"<script>window.__IPLAYER_REDUX_STATE__ = {group}</script>".encode()
        )
        self.assertEqual(self.client.collection("m001bm54")[0].pid, PROGRAMME)
        self.transport.replies["/iplayer/help/questions/programme-availability/uhd-content/"] = b"""
        <ul><li><a href="/iplayer/episodes/p0f0t5dp"><b>Wild Isles</b></a></li>
        <li><a href="/iplayer/episode/p0f0tcfq">Example &amp; episode</a></li>
        <li><a href="https://other.invalid/iplayer/episode/p0f0tcfq">Wrong</a></li></ul>
        """
        programme, episode = self.client.uhd()
        self.assertEqual((programme.pid, programme.kind), (PROGRAMME, "programme"))
        self.assertEqual(episode.title, "Example & episode")
        self.assertTrue(programme.uhd and episode.uhd)
        self.assertFalse(programme.image_url or episode.image_url)
        image_path = "/images/ic/832x468/example.jpg"
        self.transport.replies[image_path] = b"fixture image"
        for item, expected_metadata_path in (
            (programme, f"/programmes/{PROGRAMME}/episodes"),
            (episode, f"/episodes/{EPISODE}"),
        ):
            self.transport.requests.clear()
            self.assertEqual(self.client.fetch_artwork(item), b"fixture image")
            self.assertEqual(
                [urlsplit(url).path for url in self.transport.requests],
                [expected_metadata_path, image_path],
            )

    def test_selector_formats_expiration_and_safe_repr(self):
        playback = self.client.resolve(f"https://www.bbc.co.uk/iplayer/episode/{EPISODE}")
        self.assertEqual(tuple(stream.format for stream in playback.streams), ("hls", "dash"))
        self.assertEqual(playback.streams[0].height, 1080)
        self.assertEqual(playback.streams[0].expires, "2090-01-01T00:00:00Z")
        self.assertEqual(playback.streams[0].version_pid, VERSION)
        self.assertEqual(len(playback.subtitles), 1)
        self.assertEqual(playback.versions[0].kind, "editorial")
        self.assertNotIn("example.invalid", repr(playback))
        (channel,) = self.client.live_channels()
        self.assertEqual(channel.id, CHANNEL)
        live = self.client.resolve_live(channel.id)
        self.assertEqual(tuple(stream.format for stream in live.streams), ("hls", "dash"))
        self.assertEqual(live.subtitles, ())
        self.assertTrue(all(not stream.skip_segments for stream in live.streams))

    def test_stream_expiry_uses_earlier_media_deadline(self):
        self.transport.replies[VOD_XML] = self.transport.replies[VOD_XML].replace(
            b'expires="2099-01-01T00:00:00Z"', b'expires="2080-01-01T00:00:00Z"', 1
        )
        playback = self.client.resolve(EPISODE)
        for stream in playback.streams:
            self.assertEqual(stream.expires, "2080-01-01T00:00:00Z")
            self.assertFalse(stream.is_expired(now=datetime(2079, 12, 31, tzinfo=UTC)))
            self.assertTrue(stream.is_expired(now=datetime(2080, 1, 1, tzinfo=UTC)))

    def test_skip_segments_are_sorted_and_ignore_malformed_interactions(self):
        versions = self.transport.replies[f"/episodes/{EPISODE}"]["episodes"][0]["versions"]
        versions[0]["interactions"] = [
            skip_interaction("intro", 37.5, 50),
            skip_interaction("recap", 0, 32.25),
            skip_interaction("credits", 5, 10),
            skip_interaction("intro", -1, 3),
            skip_interaction("intro", 20, 19),
            skip_interaction("intro", 1, 1),
            skip_interaction("intro", "20", 35),
            skip_interaction("intro", False, 2),
            skip_interaction("intro", float("nan"), 40),
            skip_interaction("intro", 3, float("inf")),
            skip_interaction("intro", 1, 10**400),
            {"type": "skip", "subtype": "recap", "interaction_points": []},
            dict(skip_interaction("intro", 2, 3), type="other"),
            "malformed",
        ]
        versions[1]["interactions"] = {"type": "skip"}
        expected = (SkipSegment(0, 32.25, "recap"), SkipSegment(37.5, 50, "intro"))

        episode = self.client.programme(EPISODE)
        self.assertEqual(episode.versions[0].skip_segments, expected)
        self.assertEqual(episode.versions[1].skip_segments, ())
        playback = self.client.resolve(EPISODE)
        self.assertTrue(all(stream.skip_segments == expected for stream in playback.streams))

    def test_authenticated_uhd_resolution_checks_manifest_on_public_transport(self):
        media = {
            "media": [
                {
                    "kind": "video",
                    "height": "2160",
                    "encoding": "h265",
                    "connection": [
                        {
                            "href": "https://cdn.example.invalid/uhd.mpd?secret=fixture",
                            "transferFormat": "dash",
                        },
                    ],
                },
            ],
        }
        selector = Mock(return_value=json.dumps(media).encode())
        client = BBCClient(
            transport=self.transport, catalogue=CATALOGUE, selector=SELECTOR, uhd_selector=selector
        )
        self.transport.replies["/uhd.mpd"] = (
            b'<MPD><Period><AdaptationSet contentType="video">'
            b'<Representation codecs="hvc1.2.4.L153.B0" height="2160" width="3840"/>'
            b"</AdaptationSet></Period></MPD>"
        )
        version = self.transport.replies[f"/episodes/{EPISODE}"]["episodes"][0]["versions"][0]
        version["interactions"] = [skip_interaction("intro", 1, 60)]
        expected = (SkipSegment(1, 60, "intro"),)
        playback = client.resolve(EPISODE)
        selector.assert_called_once_with(VERSION)
        self.assertEqual(playback.selector, "authenticated-uhd")
        self.assertIsNone(playback.uhd_fallback)
        self.assertEqual(playback.streams[0].height, 2160)
        self.assertEqual(playback.streams[0].skip_segments, expected)
        self.assertNotIn("secret", repr(playback))
        self.assertTrue(any(urlsplit(url).path == "/uhd.mpd" for url in self.transport.requests))
        self.assertFalse(any(urlsplit(url).path == VOD_XML for url in self.transport.requests))

        self.transport.replies["/uhd.mpd"] = self.transport.replies["/uhd.mpd"].replace(
            b"<Representation", b"<ContentProtection/><Representation"
        )
        playback = client.resolve(EPISODE)
        self.assertEqual(playback.selector, "standard")
        self.assertEqual(playback.uhd_fallback, UHDFallback.MANIFEST_UNVERIFIED)
        self.assertEqual(playback.streams[0].skip_segments, expected)

        self.transport.replies["/uhd.mpd"] = BBCError("Manifest unavailable", status=403)
        self.transport.requests.clear()
        with self.assertRaisesRegex(BBCError, "Manifest unavailable"):
            client.resolve(EPISODE)
        self.assertFalse(any(urlsplit(url).path == VOD_XML for url in self.transport.requests))

        media["media"][0]["height"] = "1080"
        selector.return_value = json.dumps(media).encode()
        self.transport.requests.clear()
        playback = client.resolve(EPISODE)
        self.assertEqual(playback.selector, "standard")
        self.assertEqual(playback.uhd_fallback, UHDFallback.NO_DASH_CANDIDATE)
        self.assertFalse(any(urlsplit(url).path == "/uhd.mpd" for url in self.transport.requests))

        selector.side_effect = BBCError("The BBC UHD selector returned HTTP 403.", status=403)
        self.transport.requests.clear()
        with self.assertRaisesRegex(BBCError, "HTTP 403"):
            client.resolve(EPISODE)
        self.assertFalse(any(urlsplit(url).path == VOD_XML for url in self.transport.requests))

    def test_imported_identity_is_used_for_new_requests_and_can_be_removed(self):
        selector = Mock(side_effect=BBCError("No UHD streams", unavailable=True))
        self.client.set_imported_uhd_selector(selector)
        self.assertTrue(self.client.uhd_identity_configured)
        playback = self.client.resolve(EPISODE)
        self.assertEqual(playback.selector, "standard")
        self.assertEqual(playback.uhd_fallback, UHDFallback.SELECTOR_UNAVAILABLE)
        selector.assert_called_once_with(VERSION)
        self.client.set_imported_uhd_selector(None)
        self.assertFalse(self.client.uhd_identity_configured)
        playback = self.client.resolve(EPISODE)
        self.assertEqual(playback.selector, "standard")
        self.assertEqual(playback.uhd_fallback, UHDFallback.NO_IDENTITY)
        selector.assert_called_once_with(VERSION)

        self.assertIsNone(self.client.resolve_live(CHANNEL).uhd_fallback)

    def test_uhd_replacement_precedes_compatible_hd_versions(self):
        episode = self.transport.replies[f"/episodes/{EPISODE}"]["episodes"][0]
        editorial = dict(episode["versions"][0], kind="editorial", uhd=False)
        replacement = dict(
            editorial,
            id="p0repl42",
            kind="technical-replacement",
            uhd=True,
            interactions=[skip_interaction("intro", 8, 27)],
        )
        signed = dict(replacement, id="p0sign42", kind="signed")
        episode["versions"] = [editorial, replacement, signed]

        manifest_url = "https://cdn.example.invalid/replacement.mpd"
        self.transport.replies["/replacement.mpd"] = (
            b'<MPD><Period><AdaptationSet contentType="video">'
            b'<Representation codecs="hvc1.2.4.L153.B0" height="2160" width="3840"/>'
            b"</AdaptationSet></Period></MPD>"
        )
        media = json.dumps(
            {
                "media": [
                    {
                        "kind": "video",
                        "height": "2160",
                        "encoding": "h265",
                        "connection": [{"href": manifest_url, "transferFormat": "dash"}],
                    }
                ]
            }
        ).encode()

        def select(pid):
            if pid == replacement["id"]:
                return media
            raise BBCError("No UHD streams", unavailable=True)

        selector = Mock(side_effect=select)
        self.client.set_imported_uhd_selector(selector)
        for is_uhd in (False, True):
            with self.subTest(editorial_is_uhd=is_uhd):
                editorial["uhd"] = is_uhd
                selector.reset_mock()
                self.transport.requests.clear()
                playback = self.client.resolve(EPISODE)
                self.assertEqual(
                    [args[0] for args, _ in selector.call_args_list],
                    [VERSION, replacement["id"]] if is_uhd else [replacement["id"]],
                )
                self.assertEqual(playback.selector, "authenticated-uhd")
                self.assertIsNone(playback.uhd_fallback)
                self.assertEqual(playback.streams[0].version_pid, replacement["id"])
                self.assertEqual(playback.streams[0].skip_segments, (SkipSegment(8, 27, "intro"),))
                self.assertNotIn(SELECTOR + VOD_XML, self.transport.requests)

        editorial["uhd"] = False
        selector.reset_mock()
        playback = self.client.resolve(EPISODE, version_pid=VERSION)
        selector.assert_not_called()
        self.assertEqual(playback.streams[0].version_pid, VERSION)
        self.assertIsNone(playback.uhd_fallback)

        selector.side_effect = BBCError("No UHD streams", unavailable=True)
        playback = self.client.resolve(EPISODE)
        selector.assert_called_once_with(replacement["id"])
        self.assertEqual(playback.streams[0].version_pid, VERSION)
        self.assertEqual(playback.uhd_fallback, UHDFallback.SELECTOR_UNAVAILABLE)

    def test_standard_playback_recovery_uses_the_failed_uhd_version(self):
        episode = self.transport.replies[f"/episodes/{EPISODE}"]["episodes"][0]
        replacement = dict(
            episode["versions"][0],
            id="p0repl42",
            kind="technical-replacement",
            interactions=[skip_interaction("recap", 8, 27)],
        )
        episode["versions"].append(replacement)
        vpid = replacement["id"]
        route = VOD_XML.replace(VERSION, vpid)
        self.transport.replies[route] = fixture("vod_selector.xml")
        secure = Mock()
        self.client.set_imported_uhd_selector(secure)

        playback = self.client.resolve_after_uhd_failure(EPISODE, version_pid=vpid)
        secure.assert_not_called()
        self.assertEqual(playback.selector, "standard")
        self.assertEqual(playback.uhd_fallback, UHDFallback.PLAYBACK_FAILED)
        self.assertEqual(playback.streams[0].version_pid, vpid)
        self.assertEqual(playback.streams[0].skip_segments, (SkipSegment(8, 27, "recap"),))
        self.assertEqual(self.transport.requests[-1], SELECTOR + route)

        self.transport.replies[route] = BBCError("Denied", status=403)
        with self.assertRaisesRegex(BBCError, "Denied"):
            self.client.resolve_after_uhd_failure(EPISODE, version_pid=vpid)
        secure.assert_not_called()
        self.assertEqual(self.transport.requests[-1], SELECTOR + route)

    def test_expired_urls_reresolve_and_standard_pc_fallback(self):
        self.transport.replies[VOD_XML] = fixture("vod_selector.xml").replace(
            b"2090-01-01T00:00:00Z", b"2000-01-01T00:00:00Z"
        )
        routes = json.loads(fixture("vod_selector.json"))
        for item in routes["media"]:
            for connection in item["connection"]:
                connection["href"] += "?ticket=first-example"
        self.transport.replies[VOD_JSON] = routes
        first = self.client.resolve(EPISODE)
        self.assertTrue(first.streams[0].url.endswith("first-example"))
        self.assertNotIn("first-example", repr(first))
        second_routes = deepcopy(routes)
        for item in second_routes["media"]:
            for connection in item["connection"]:
                connection["href"] = connection["href"].replace("first", "second")
        self.transport.replies[VOD_JSON] = second_routes
        second = self.client.resolve(EPISODE)
        self.assertTrue(second.streams[0].url.endswith("second-example"))

    def test_expired_versions_and_unavailable_episode(self):
        reply = self.transport.replies[f"/episodes/{EPISODE}"]
        episode = reply["episodes"][0]
        for version in episode["versions"]:
            version["availability"] = {"end": "2000-01-01T00:00:00Z"}
        with self.assertRaisesRegex(BBCError, "no currently available version"):
            self.client.resolve(EPISODE)
        self.assertFalse(any("/mediaset/" in request for request in self.transport.requests))
        episode["status"] = "unavailable"
        with self.assertRaisesRegex(BBCError, "episode is unavailable"):
            self.client.resolve(EPISODE)

    def test_media_selector_access_rejection_does_not_trigger_fallback(self):
        self.transport.replies[VOD_XML] = {"result": "geolocation"}
        with self.assertRaisesRegex(BBCError, "denied access") as error:
            self.client.resolve(EPISODE)
        self.assertEqual(error.exception.status, 403)
        self.assertFalse(any(request.endswith(VOD_JSON) for request in self.transport.requests))

    def test_unavailable_uhd_version_falls_back_to_editorial_hd(self):
        episode = self.transport.replies[f"/episodes/{EPISODE}"]["episodes"][0]
        preferred = episode["versions"][0]
        preferred["interactions"] = [skip_interaction("intro", 20, 40)]
        original = dict(
            preferred,
            id="p0abc123",
            kind="original",
            uhd=False,
            interactions=[skip_interaction("recap", 1, 12)],
        )
        episode["versions"].append(original)
        self.transport.replies[VOD_XML] = {"result": "notavailable"}
        self.transport.replies[VOD_JSON] = {"result": "notavailable"}
        self.transport.replies[VOD_XML.replace(VERSION, original["id"])] = fixture(
            "vod_selector.xml"
        )
        playback = self.client.resolve(EPISODE)
        self.assertTrue(playback.versions[0].uhd)
        self.assertEqual(playback.streams[0].version_pid, original["id"])
        self.assertEqual(playback.streams[0].height, 1080)
        self.assertEqual(playback.streams[0].skip_segments, (SkipSegment(1, 12, "recap"),))
        with self.assertRaisesRegex(BBCError, "No stream"):
            self.client.resolve(EPISODE, version_pid=VERSION)

    def test_malformed_responses_and_missing_subtitles(self):
        self.transport.replies["/new-search"] = b"broken{ must-not-be-disclosed"
        with self.assertRaisesRegex(BBCError, "malformed JSON") as error:
            self.client.search("example")
        self.assertNotIn("must-not-be-disclosed", str(error.exception))
        version = json.loads(fixture("vod_selector.json"))
        version["media"] = [item for item in version["media"] if item["kind"] == "video"]
        self.transport.replies[VOD_XML] = version
        self.assertEqual(self.client.resolve(EPISODE).subtitles, ())

    def test_artwork_requires_known_https_host(self):
        bad = Programme("p0f0tcfq", "Example", image_url="https://other.invalid/abc")
        self.assertIsNone(self.client.fetch_artwork(bad))
        self.assertEqual(self.transport.requests, [])
        self.transport.replies["/images/ic/832x468/example.jpg"] = b"image"
        self.assertEqual(self.client.fetch_artwork(self.client.programme(EPISODE)), b"image")

    def test_uhd_artwork_skips_disallowed_programme_cover(self):
        metadata_path = f"/programmes/{PROGRAMME}/episodes"
        image_path = "/images/ic/832x468/example.jpg"
        self.transport.replies[metadata_path]["programme_episodes"]["programme"]["images"] = {
            "standard": "https://other.invalid/cover.jpg"
        }
        self.transport.replies[image_path] = b"episode artwork"
        listing = Programme(PROGRAMME, "Wild Isles", kind="programme", uhd=True)

        self.assertEqual(self.client.fetch_artwork(listing), b"episode artwork")
        self.assertEqual(
            [urlsplit(url).path for url in self.transport.requests],
            [metadata_path, image_path],
        )


class LoopbackServiceTest(unittest.TestCase):
    def test_resolution_retry_and_redirect_over_http(self):
        data = replies()
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                path = urlsplit(self.path).path
                requests.append(path)
                if path == VOD_XML and requests.count(VOD_XML) == 1:
                    self.send_error(503)
                    return
                if path == "/master.m3u8":
                    self.send_response(302)
                    self.send_header("Location", "/redirected.m3u8")
                    self.end_headers()
                    return
                if path == "/secure-to-file":
                    self.send_response(302)
                    self.send_header("Location", "file:///unreadable")
                    self.end_headers()
                    return
                item = data.get(path)
                if item is None:
                    self.send_error(404)
                    return
                if isinstance(item, dict):
                    item = json.dumps(item).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(item)))
                self.end_headers()
                self.wfile.write(item)

        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        except PermissionError:
            self.skipTest("this execution environment restricts loopback sockets")
        with server:
            root = f"http://127.0.0.1:{server.server_port}"
            data[VOD_XML] = data[VOD_XML].replace(b"https://media.example.invalid", root.encode())
            data["/redirected.m3u8"] = b"#EXTM3U\n#EXT-X-VERSION:6\n"
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                client = BBCClient(
                    transport=BBCTransport(allow_loopback=True),
                    catalogue=root,
                    selector=root,
                    uhd_selector=None,
                )
                playback = client.resolve(EPISODE)
                content, final_url = client.fetch_manifest_with_url(playback.streams[0])
                self.assertTrue(content.startswith(b"#EXTM3U"))
                self.assertEqual(final_url, f"{root}/redirected.m3u8")
                self.assertEqual(requests.count(VOD_XML), 2)
                with self.assertRaises(BBCError):
                    client.fetch_manifest(root + "/secure-to-file")
                requests.clear()
                with self.assertRaisesRegex(BBCError, "initialization request was redirected"):
                    client.fetch_initialization(root + "/master.m3u8", limit=1024)
                self.assertEqual(requests, ["/master.m3u8"])
                with self.assertRaisesRegex(BBCError, "exceeded the size limit"):
                    client.fetch_initialization(root + "/redirected.m3u8", limit=1)
            finally:
                server.shutdown()
                worker.join()


class PublicSmokeTest(unittest.TestCase):
    def run_smoke(self, transport, *args):
        from tests import live_bbc

        def client(**kwargs):
            return BBCClient(transport=transport, catalogue=CATALOGUE, selector=SELECTOR, **kwargs)

        stdout, stderr = StringIO(), StringIO()
        with (
            patch.object(live_bbc, "BBCClient", client),
            patch("limegrove.bbc.configured_selector") as configured,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            result = live_bbc.main(["--programme", EPISODE, *args])
            configured.assert_not_called()
        return result, stdout.getvalue(), stderr.getvalue()

    def test_metadata_only_does_not_read_selectors(self):
        transport = FixtureTransport(replies())
        result, stdout, stderr = self.run_smoke(transport)
        self.assertEqual(result, 0, stderr)
        self.assertIn(EPISODE, stdout)
        self.assertEqual(
            [urlsplit(url).path for url in transport.requests],
            ["/categories", "/channels", f"/episodes/{EPISODE}"],
        )

    def test_stream_smoke_checks_single_hls_and_dash_listings_and_fails_on_mismatch(self):
        data = replies()
        data[LIVE_JSON] = data[LIVE_JSON].replace(b"/manifest.mpd", b"/live.mpd")
        data["/master.m3u8"] = (
            b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720\n"
            b"rendition.m3u8?signed=fixture-secret\n"
        )
        data["/manifest.mpd"] = (
            b'<MPD type="static"><Period><AdaptationSet mimeType="video/mp4">'
            b'<Representation width="1280" height="720"/></AdaptationSet></Period></MPD>'
        )
        data["/live.mpd"] = data["/manifest.mpd"].replace(b"static", b"dynamic")
        transport = FixtureTransport(data)
        result, stdout, stderr = self.run_smoke(transport, "--check-streams")
        self.assertEqual(result, 0, stderr)
        self.assertEqual(stdout.count("lists video up to 720p"), 4)
        self.assertNotIn("fixture-secret", stdout)
        paths = [urlsplit(url).path for url in transport.requests]
        self.assertEqual(paths.count("/master.m3u8"), 2)
        self.assertEqual(paths.count("/manifest.mpd"), 1)
        self.assertEqual(paths.count("/live.mpd"), 1)
        self.assertNotIn("/rendition.m3u8", paths)

        data["/live.mpd"] = data["/manifest.mpd"]
        result, _stdout, stderr = self.run_smoke(transport, "--check-streams")
        self.assertEqual(result, 1)
        self.assertIn("unexpected presentation type", stderr)


if __name__ == "__main__":
    unittest.main()
