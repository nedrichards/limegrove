"""Keep diagnostic output and process arguments free of signed stream URLs."""

import argparse
import json
import subprocess
import unittest
from unittest.mock import Mock, patch

from limegrove.bbc import BBCClient, BBCError, Playback, Programme, Stream, UHDFallback
from limegrove.diagnostic import _launch_mpv, inspect, main
from limegrove.iso_bmff import MAX_INITIALIZATION_BYTES, InitializationError

_UHD_MPD = b"""
<MPD type="static"><Period><AdaptationSet>
  <SegmentTemplate initialization="$RepresentationID$/IS.mp4?signature=init-token"/>
  <Representation id="video-fixture" codecs="hvc1.2.4.L153.B0" height="2160"/>
</AdaptationSet></Period></MPD>
"""


class DiagnosticTests(unittest.TestCase):
    def initialization_service(self):
        streams = (
            Stream("https://selector.invalid/first.mpd", "dash", height=2160),
            Stream("https://selector.invalid/second.mpd", "dash", height=2160),
        )
        client = Mock(spec=BBCClient)
        client.programme.return_value = Programme("m0032vwc", "Ocean")
        client.resolve.return_value = Playback((), streams, selector="authenticated-uhd")
        client.fetch_manifest_with_url.return_value = (
            _UHD_MPD,
            "https://cdn.invalid/redirected/movie.mpd?signature=manifest-token",
        )
        return client

    def test_inspect_reports_a_fixed_uhd_fallback_code(self):
        client = self.initialization_service()
        client.resolve.return_value = Playback(
            (),
            (Stream("https://cdn.invalid/video.mpd?signature=fixture", "dash"),),
            uhd_fallback=UHDFallback.NO_DASH_CANDIDATE,
        )
        args = argparse.Namespace(
            live=None, programme="m0032vwc", version=None, limit=1, inspect_init=False
        )
        output, _url = inspect(client, args)
        self.assertEqual(output["selector"], "standard")
        self.assertEqual(output["uhd_fallback"], "no-uhd-dash-candidate")
        self.assertNotIn("signature", json.dumps(output))

    def test_inspect_init_fetches_one_header_and_keeps_resource_addresses_private(self):
        client = self.initialization_service()
        client.fetch_initialization.return_value = b"initialization fixture"
        args = argparse.Namespace(
            live=None, programme="m0032vwc", version=None, limit=2, inspect_init=True
        )
        with patch(
            "limegrove.diagnostic.inspect_hevc_initialization",
            return_value={
                "width": 3840,
                "height": 2160,
                "transfer": "HLG",
                "protection_signalled": False,
            },
        ):
            output, url = inspect(client, args)
        client.fetch_initialization.assert_called_once_with(
            "https://cdn.invalid/redirected/video-fixture/IS.mp4?signature=init-token",
            limit=MAX_INITIALIZATION_BYTES,
        )
        self.assertIsNotNone(url)
        first, second = output["streams"]
        self.assertEqual(first["initialization"]["transfer"], "HLG")
        self.assertNotIn("initialization", second)
        for value in ("fixture", "cdn.invalid", "manifest-token", "init-token"):
            self.assertNotIn(value, json.dumps(output))

    def test_inspected_protection_vetoes_mpv(self):
        client = self.initialization_service()
        with (
            patch("limegrove.diagnostic.BBCClient", return_value=client),
            patch(
                "limegrove.diagnostic.inspect_hevc_initialization",
                return_value={"protection_signalled": True},
            ),
            patch("builtins.print"),
            patch("limegrove.diagnostic._launch_mpv") as launch,
        ):
            self.assertEqual(main(["m0032vwc", "--inspect-init", "--require-uhd", "--play"]), 1)
        launch.assert_not_called()

    def test_protection_veto_survives_incomplete_initialization_metadata(self):
        client = self.initialization_service()
        error = InitializationError("Fixture metadata error")
        error.protection_signalled = True
        args = argparse.Namespace(
            live=None, programme="m0032vwc", version=None, limit=2, inspect_init=True
        )
        with patch("limegrove.diagnostic.inspect_hevc_initialization", side_effect=error):
            output, url = inspect(client, args)
        self.assertIsNone(url)
        self.assertEqual(
            output["streams"][0]["initialization"],
            {"status": "unsupported_metadata", "protection_signalled": True},
        )

    def test_inspect_init_failure_reports_only_fixed_status_and_http_code(self):
        client = self.initialization_service()
        client.fetch_initialization.side_effect = BBCError("do not print this URL", status=403)
        args = argparse.Namespace(
            live=None, programme="m0032vwc", version=None, limit=2, inspect_init=True
        )
        output, _ = inspect(client, args)
        self.assertEqual(
            output["streams"][0]["initialization"], {"status": "request_failed", "http_status": 403}
        )
        self.assertNotIn("do not print", json.dumps(output))

    def test_require_uhd_rejects_sd_or_hd_fallback_without_launching_mpv(self):
        with (
            patch("limegrove.diagnostic.inspect", return_value=({"selector": "standard"}, "url")),
            patch("builtins.print"),
            patch("limegrove.diagnostic._launch_mpv") as launch,
        ):
            self.assertEqual(main(["m0032vwc", "--require-uhd", "--play"]), 1)
        launch.assert_not_called()

    def test_sdr_option_requests_explicit_mpv_tone_mapping(self):
        address = "https://cdn.invalid/movie.mpd?signature=fixture-token"
        with (
            patch("limegrove.diagnostic.inspect", return_value=({}, address)),
            patch("builtins.print"),
            patch("limegrove.diagnostic._mpv_command", return_value=["mpv"]),
            patch(
                "limegrove.diagnostic.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0),
            ) as run,
        ):
            self.assertEqual(main(["m0032vwc", "--play", "--sdr"]), 0)
        arguments = run.call_args.args[0]
        for option in (
            "--target-colorspace-hint=no",
            "--target-prim=bt.709",
            "--target-trc=bt.1886",
            "--tone-mapping=bt.2390",
        ):
            self.assertIn(option, arguments)
        self.assertNotIn("--target-colorspace-hint=auto", arguments)
        self.assertIn(address.encode(), run.call_args.kwargs["input"])

    def test_native_diagnostic_can_use_mpv_flatpak_without_exposing_the_address(self):
        address = "https://cdn.invalid/movie.mpd?signature=fixture-token"
        with (
            patch("limegrove.diagnostic.Path.exists", return_value=False),
            patch("limegrove.diagnostic.shutil.which", side_effect=[None, "/usr/bin/flatpak"]),
            patch(
                "limegrove.diagnostic.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0),
            ) as run,
        ):
            _launch_mpv(address)
        probe, player = run.call_args_list
        self.assertEqual(probe.args[0], ["/usr/bin/flatpak", "info", "io.mpv.Mpv"])
        self.assertEqual(player.args[0][:3], ["/usr/bin/flatpak", "run", "io.mpv.Mpv"])
        self.assertNotIn(address, " ".join(player.args[0]))
        self.assertIn(address.encode(), player.kwargs["input"])

    def test_live_hls_uses_the_inspected_variant_without_reporting_its_url(self):
        address = "https://cdn.invalid/master.m3u8?signature=master-token"
        selected = "https://cdn.invalid/high.m3u8?signature=media-token"

        class Service:
            def resolve_live(self, _channel):
                return Playback((), (Stream(address, "hls", height=720),))

            def fetch_manifest_with_url(self, source, *, same_origin=False):
                if isinstance(source, Stream):
                    return (
                        b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1280x720\n"
                        b"high.m3u8?signature=media-token\n",
                        address,
                    )
                if source == selected and same_origin:
                    return b"#EXTM3U\n#EXTINF:4,\nfragment.m4s?signature=segment-token", selected
                raise AssertionError("Requested an unexpected path")

        output, clear_url = inspect(Service(), argparse.Namespace(live="bbc_one_london", limit=2))
        self.assertEqual(clear_url, selected)
        manifest = output["streams"][0]["manifest"]
        self.assertEqual(manifest["protection"], "unknown")
        self.assertEqual(manifest["inspected_variants"][0]["media"]["protection"], "clear")
        for token in ("master-token", "media-token", "segment-token"):
            self.assertNotIn(token, json.dumps(output))

    def test_manifest_budget_reserves_a_dash_probe_after_split_hls_masters(self):
        hls = tuple(
            Stream(f"https://cdn.invalid/master{index}.m3u8?signature=hls-token", "hls")
            for index in range(4)
        )
        dash = Stream("https://cdn.invalid/manifest.mpd?signature=dash-token", "dash")
        client = Mock(spec=BBCClient)
        client.resolve_live.return_value = Playback((), (*hls, dash))
        split_hls = (
            b'#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="English",URI="audio.m3u8"\n'
            b'#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1280x720,AUDIO="audio"\nvideo.m3u8\n'
        )
        client.fetch_manifest_with_url.side_effect = (
            *((split_hls, stream.url) for stream in hls[:3]),
            (
                b'<MPD type="dynamic"><Period><AdaptationSet mimeType="video/mp4">'
                b'<Representation width="1280" height="720"/></AdaptationSet></Period></MPD>',
                dash.url,
            ),
        )

        output, clear_url = inspect(client, argparse.Namespace(live="bbc_one_london", limit=4))
        self.assertEqual(clear_url, dash.url)
        self.assertEqual(
            [call.args[0] for call in client.fetch_manifest_with_url.call_args_list],
            [*hls[:3], dash],
        )
        self.assertEqual([row["format"] for row in output["streams"]], ["hls"] * 4 + ["dash"])
        self.assertNotIn("manifest", output["streams"][3])
        self.assertNotIn("dash-token", json.dumps(output))

    def test_mpv_uses_stdin_and_discards_process_logs(self):
        address = "https://cdn.invalid/private.mpd?signature=fixture-token"
        with (
            patch("limegrove.diagnostic.shutil.which", return_value="/usr/bin/mpv"),
            patch(
                "limegrove.diagnostic.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0),
            ) as run,
        ):
            _launch_mpv(address)
        (arguments,) = run.call_args.args
        self.assertNotIn("fixture-token", " ".join(arguments))
        self.assertIn("--playlist=-", arguments)
        self.assertEqual(run.call_args.kwargs["input"], f"#EXTM3U\n{address}\n".encode())
        self.assertEqual(run.call_args.kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
