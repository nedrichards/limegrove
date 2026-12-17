"""Decode generated adaptive media in GTK when LIMEGROVE_MEDIA_TESTS=1."""

import functools
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from contextlib import suppress
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from struct import pack
from unittest.mock import Mock, patch

from limegrove.bbc import BBCClient
from limegrove.bbc_http import BBCTransport
from limegrove.iso_bmff import MAX_INITIALIZATION_BYTES, inspect_hevc_initialization
from limegrove.manifests import inspect_manifest

_THROTTLED_SEGMENTS = {
    "/abr-high-04.ts": ("/abr-low-", "/abr-high-"),
    "/abr-dash-1-00005.m4s": ("/abr-dash-0-", "/abr-dash-1-"),
}


class QuietFiles(SimpleHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append(self.path)
        if self.path.startswith("/denied.mpd"):
            self.send_error(403)
            return
        if self.path == "/stalled.mpd":
            self.send_response(200)
            self.send_header("Content-Type", "application/dash+xml")
            self.end_headers()
            self.server.release_stall.wait(8)
            return
        if self.path == "/live.m3u8" and self.server.requests.count(self.path) == 2:
            Path(self.directory, "live.m3u8").write_text(self.server.live_update)
        if self.path == "/live3.ts" and self.server.requests.count(self.path) == 1:
            self.send_error(503)
            return
        if self.path == "/recover3.ts":
            attempts = self.server.recovery_requests
            attempts.append(time.monotonic())
            if attempts[-1] - attempts[0] < 0.35:
                self.send_error(503)
                return
        if self.path == "/interrupted-00006.m4s":
            self.send_error(503)
            return
        if self.path.startswith("/scrub") and self.path.endswith(".ts"):
            time.sleep(0.08)
            # A flushing seek cancels downloads from the old segment.
            with suppress(BrokenPipeError, ConnectionResetError):
                super().do_GET()
            return
        super().do_GET()

    def copyfile(self, source, outputfile):
        if not any(
            self.path.startswith(prefixes) and trigger in self.server.requests
            for trigger, prefixes in _THROTTLED_SEGMENTS.items()
        ):
            return super().copyfile(source, outputfile)
        # Let the player build a high-bitrate buffer, then limit delivery to 800 kbit/s.
        while chunk := source.read(8192):
            time.sleep(len(chunk) * 8 / 800_000)
            outputfile.write(chunk)

    def log_message(self, *_args):
        pass


@unittest.skipUnless(os.environ.get("LIMEGROVE_MEDIA_TESTS") == "1", "requires GTK and ffmpeg")
class MediaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import GLib, Gtk

        from limegrove.playback import PlaybackEngine

        if not Gtk.init_check():
            raise RuntimeError("A GTK display is required for media tests")
        if shutil.which("ffmpeg") is None:
            raise RuntimeError("ffmpeg is required for media tests")
        cls.GLib = GLib
        cls.Gtk = Gtk
        cls.engine_type = PlaybackEngine
        workspace = tempfile.TemporaryDirectory()
        cls.addClassCleanup(workspace.cleanup)
        cls.path = Path(workspace.name)
        handler = functools.partial(QuietFiles, directory=workspace.name)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.server.requests = []
        cls.addClassCleanup(cls.server.server_close)
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(cls.server.shutdown)

    def _generate(self, dimensions, fps, codec, options, mux, *, solid_colour=False, duration=4):
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c=0x2e5376:size={dimensions}:rate={fps},format=yuv420p10le"
                if solid_colour
                else f"testsrc2=size={dimensions}:rate={fps}",
                "-t",
                str(duration),
                "-an",
                "-c:v",
                codec,
                "-preset",
                "ultrafast",
                "-threads",
                "2",
                "-g",
                str(fps),
                *options,
                *mux,
            ],
            cwd=self.path,
            check=True,
            timeout=120,
        )

    def _play(
        self,
        filename,
        expected,
        subtitle=None,
        start=0.0,
        *,
        live=False,
        switch_audio=False,
        observe=None,
        expected_error=None,
    ):
        from limegrove.subtitles import parse_captions

        loop = self.GLib.MainLoop()
        picture = self.Gtk.Picture()
        window = self.Gtk.Window(default_width=320, default_height=180)
        window.set_child(self.Gtk.GraphicsOffload(child=picture, black_background=True))
        window.present()
        self.addCleanup(window.destroy)
        statuses = []
        completions = []
        positions = []
        landed_seeks = []
        pause_samples = []
        requested_audio = []

        def status_update(status):
            statuses.append(status)
            if observe is not None:
                observe(engine, status)
            if (
                switch_audio
                and not requested_audio
                and status.audio_index is not None
                and status.rendered
            ):
                alternative = next(
                    (
                        track.index
                        for track in status.audio_tracks
                        if track.index != status.audio_index
                    ),
                    None,
                )
                if alternative is not None:
                    requested_audio.append(alternative)
                    self.GLib.idle_add(lambda: engine.select_audio(alternative))
            if status.width and not status.paused and status.position > 0:
                positions.append(status.position)
            if (
                live
                and positions
                and positions[-1] >= 2.3
                and self.server.requests.count("/live3.ts") >= 2
            ):
                loop.quit()

        def finished(ended):
            completions.append(ended)
            loop.quit()

        engine = self.engine_type(picture, status_update, finished, allow_loopback=True)
        self.addCleanup(engine.stop)

        def seeked(position):
            landed_seeks.append(position)
            engine.pause()
            pause_samples.append(statuses[-1].position)

            def resume():
                pause_samples.append(statuses[-1].position)
                engine.resume()
                return self.GLib.SOURCE_REMOVE

            self.GLib.timeout_add(500, resume)

        engine.on_seeked = seeked
        base = "http://127.0.0.1:" + str(self.server.server_port)
        engine.play(
            f"{base}/{filename}",
            start=start,
            subtitle_sidecar=parse_captions(subtitle) if subtitle else None,
            live=live,
        )

        def timeout():
            loop.quit()
            return self.GLib.SOURCE_CONTINUE

        timer = self.GLib.timeout_add_seconds(25, timeout)
        try:
            loop.run()
        finally:
            self.GLib.source_remove(timer)
        observed = sorted(
            {(s.width, s.height, s.codec, s.transfer, s.fps) for s in statuses if s.width}
        )
        self.assertEqual(
            completions,
            [] if live else [expected_error is None],
            (statuses[-1:], self.server.requests[-20:]),
        )
        self.assertEqual(statuses[-1].error, expected_error)
        if live:
            self.assertGreater(len(positions), 1)
            self.assertGreaterEqual(positions[-1], 2.3, self.server.requests)
            self.assertGreaterEqual(self.server.requests.count("/live.m3u8"), 2)
            self.assertGreaterEqual(
                self.server.requests.count("/live3.ts"), 2, self.server.requests
            )
        self.assertIn(expected, observed)
        self.assertTrue(any(s.decoder and s.rendered and s.dropped is not None for s in statuses))
        if subtitle:
            self.assertTrue(any(s.subtitle_tracks for s in statuses))
        if start:
            self.assertTrue(statuses[0].seeking)
            self.assertTrue(any(not s.seeking and abs(s.position - start) < 0.2 for s in statuses))
            self.assertTrue(
                any(abs(position - start) < 0.2 for position in landed_seeks), landed_seeks
            )
            self.assertEqual(len(pause_samples), 2)
            self.assertLess(abs(pause_samples[1] - pause_samples[0]), 0.15, pause_samples)
        if switch_audio:
            self.assertTrue(requested_audio)
            self.assertTrue(
                any(
                    s.audio_index == requested_audio[0] and s.width and s.position > 1.0
                    for s in statuses
                )
            )
        return next(s for s in reversed(statuses) if s.decoder)

    def _check_adaptive_switch(self, filename, expected, lower_height, low_prefix, trigger):
        deliveries = []

        def observe(_engine, status):
            if (
                status.delivery
                and status.delivery.rendered > 0
                and (not deliveries or status.height != deliveries[-1].height)
            ):
                deliveries.append(status)

        request_start = len(self.server.requests)
        self._play(filename, expected, observe=observe)
        requests = self.server.requests[request_start:]
        self.assertIn(trigger, requests)
        throttle = requests.index(trigger)
        self.assertTrue(any(path.startswith(low_prefix) for path in requests[:throttle]), requests)
        self.assertTrue(any(path.startswith(low_prefix) for path in requests[throttle:]), requests)
        # The initial low rendition can be shorter than the sampling interval.
        self.assertEqual([status.height for status in deliveries[-2:]], [expected[1], lower_height])
        high, low = deliveries[-2:]
        self.assertLess(high.position, low.position)
        return high, low

    def test_paused_scrubbing_lands_on_latest_hls_target_and_retimes_captions(self):
        from limegrove.playback import PROGRAMME_CAPTIONS
        from limegrove.subtitles import parse_captions

        self._generate(
            "320x180",
            25,
            "libx264",
            ["-sc_threshold", "0"],
            ["-f", "hls", "-hls_time", "1", "-hls_playlist_type", "vod", "scrub.m3u8"],
            duration=10,
        )
        loop = self.GLib.MainLoop()
        captions = []
        landed = []
        accepted = []
        engine = self.engine_type(
            self.Gtk.Picture(), lambda _status: None, lambda _eos: loop.quit(), allow_loopback=True
        )
        self.addCleanup(engine.stop)
        engine.on_caption = captions.append
        engine.on_seeked = landed.append
        engine.play(
            f"http://127.0.0.1:{self.server.server_port}/scrub.m3u8",
            paused=True,
            subtitle_sidecar=parse_captions(
                b"WEBVTT\n\n00:00.000 --> 00:02.000\nStart\n\n00:06.000 --> 00:08.000\nLast\n"
            ),
        )

        def scrub():
            status = engine._status
            if not status.duration or not status.subtitle_tracks:
                return self.GLib.SOURCE_CONTINUE
            if not accepted:
                engine.select_subtitle(PROGRAMME_CAPTIONS.index)
                accepted.extend(engine.seek(2 + step / 10) for step in range(50))
            elif landed:
                loop.quit()
            return self.GLib.SOURCE_CONTINUE

        timer = self.GLib.timeout_add(50, scrub)
        deadline = self.GLib.timeout_add_seconds(
            10, lambda: loop.quit() or self.GLib.SOURCE_CONTINUE
        )
        try:
            loop.run()
        finally:
            self.GLib.source_remove(timer)
            self.GLib.source_remove(deadline)
        self.assertEqual(accepted, [True] * 50)
        self.assertEqual(len(landed), 1, (engine._status, self.server.requests))
        self.assertAlmostEqual(landed[0], 6.9, delta=0.2)
        self.assertEqual(captions[-1], "Last")
        self.assertTrue(engine._status.paused)
        self.assertIsNone(engine._timer)

    def test_hls_avc_1080p_25_with_ttml(self):
        from limegrove.playback import PROGRAMME_CAPTIONS

        self._generate(
            "1920x1080",
            25,
            "libx264",
            [
                "-pix_fmt",
                "yuv420p",
                "-color_trc",
                "bt709",
                "-colorspace",
                "bt709",
                "-color_primaries",
                "bt709",
                "-bsf:v",
                "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1",
            ],
            ["-f", "hls", "-hls_time", "1", "-hls_playlist_type", "vod", "avc.m3u8"],
        )
        caption = b"""<tt><body><div>
        <p begin="0.9s" end="2s">First caption</p>
        <p begin="2.15s" end="3.9s">Second caption</p>
        </div></body></tt>"""
        texts = []
        selection = []

        def check_captions(engine, status):
            if not status.rendered or not status.subtitle_tracks:
                return
            if not selection or selection[-1] != status.subtitle_index:
                selection.append(status.subtitle_index)
            if len(selection) == 1 and engine.on_caption is None:
                self.assertIsNone(engine._player.get_property("suburi"))

                def caption_changed(text):
                    texts.append(text)
                    if text == "Second caption":
                        self.GLib.idle_add(engine.select_subtitle, None)

                engine.on_caption = caption_changed
                self.GLib.idle_add(engine.select_subtitle, PROGRAMME_CAPTIONS.index)

        with patch.dict(os.environ, {"LIMEGROVE_VULKAN_SDR": "1"}):
            status = self._play(
                "avc.m3u8",
                (1920, 1080, "video/x-h264", "bt709", 25.0),
                caption,
                1.0,
                observe=check_captions,
            )
        self.assertFalse(status.tone_mapped, status)
        self.assertEqual(selection, [None, PROGRAMME_CAPTIONS.index, None])
        self.assertEqual(texts, ["First caption", "", "Second caption", ""])

    def test_hls_webvtt_selects_named_renditions_and_finishes_after_switching(self):
        from limegrove.playback import Gst

        self._generate(
            "320x180",
            25,
            "libx264",
            [
                "-sc_threshold",
                "0",
                "-bsf:v",
                "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1",
            ],
            ["-f", "hls", "-hls_time", "1", "-hls_playlist_type", "vod", "sub-video.m3u8"],
            duration=10,
        )
        master = ["#EXTM3U", "#EXT-X-VERSION:3"]
        for prefix, name, default in (
            ("plain", "English", "YES"),
            ("cc", "English / Captions", "NO"),
        ):
            master.append(
                '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",LANGUAGE="en",AUTOSELECT=YES,'
                f'NAME="{name}",DEFAULT={default},URI="sub-{prefix}.m3u8"'
            )
            playlist = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:1"]
            for second in range(10):
                filename = f"sub-{prefix}-{second}.vtt"
                playlist.extend(("#EXTINF:1.0,", filename))
                (self.path / filename).write_text(
                    "WEBVTT\nX-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:126000\n\n"
                    f"00:00:{second:02}.050 --> 00:00:{second:02}.850\n{prefix} cue\n"
                )
            (self.path / f"sub-{prefix}.m3u8").write_text(
                "\n".join(playlist + ["#EXT-X-ENDLIST", ""])
            )
        master.extend(
            (
                '#EXT-X-STREAM-INF:BANDWIDTH=450000,CODECS="avc1.42c015,wvtt",SUBTITLES="subs"',
                "sub-video.m3u8",
                "",
            )
        )
        (self.path / "sub-master.m3u8").write_text("\n".join(master))

        cues, overlays, requests, states = set(), set(), [], []

        def cue_received(_pad, info):
            buffer = info.get_buffer()
            cues.add(buffer.extract_dup(0, min(32, buffer.get_size())).rstrip(b"\0"))
            return Gst.PadProbeReturn.OK

        def observe(engine, status):
            overlay = engine._subtitle_overlay
            if overlay is None or not status.rendered or len(status.subtitle_tracks) != 2:
                return
            if overlay not in overlays:
                overlay.get_static_pad("subtitle_sink").add_probe(
                    Gst.PadProbeType.BUFFER, cue_received
                )
                overlays.add(overlay)
            first, second = status.subtitle_tracks
            selection = status.subtitle_index, overlay.get_property("silent")
            if not states or states[-1] != selection:
                states.append(selection)
            if not requests:
                target = first.index
            elif len(requests) == 1 and status.position >= 3 and b"plain cue" in cues:
                target = second.index
            elif len(requests) == 2 and status.position >= 6 and b"cc cue" in cues:
                target = None
            else:
                return
            requests.append(target)
            self.GLib.idle_add(engine.select_subtitle, target)

        status = self._play(
            "sub-master.m3u8", (320, 180, "video/x-h264", "bt709", 25.0), observe=observe
        )
        first, second = status.subtitle_tracks
        self.assertEqual((first.label, second.label), ("English", "English / Captions"))
        self.assertEqual(requests, [first.index, second.index, None])
        self.assertEqual(
            states, [(None, True), (first.index, False), (second.index, False), (None, True)]
        )
        self.assertEqual(cues, {b"plain cue", b"cc cue"})
        self.assertGreaterEqual(status.position, 9.5, status)

    def test_hls_adapts_to_download_bandwidth(self):
        for rendition, dimensions, peak in (
            ("low", "256x144", "300k"),
            ("high", "960x540", "2000k"),
        ):
            self._generate(
                dimensions,
                25,
                "libx264",
                [
                    "-maxrate",
                    peak,
                    "-bufsize",
                    peak,
                    "-sc_threshold",
                    "0",
                    "-bsf:v",
                    "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1",
                ],
                [
                    "-f",
                    "hls",
                    "-hls_time",
                    "1",
                    "-hls_playlist_type",
                    "vod",
                    "-hls_segment_filename",
                    f"abr-{rendition}-%02d.ts",
                    f"abr-{rendition}.m3u8",
                ],
                duration=11,
            )
        (self.path / "abr.m3u8").write_text(
            "#EXTM3U\n#EXT-X-VERSION:3\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=480000,RESOLUTION=256x144,CODECS="avc1.42c015"\n'
            "abr-low.m3u8\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=2600000,RESOLUTION=960x540,CODECS="avc1.42c01f"\n'
            "abr-high.m3u8\n"
        )
        self._check_adaptive_switch(
            "abr.m3u8",
            (960, 540, "video/x-h264", "bt709", 25.0),
            144,
            "/abr-low-",
            "/abr-high-04.ts",
        )

    def test_dash_adapts_hlg_video_to_download_bandwidth(self):
        self._generate(
            "1280x720",
            25,
            "libx265",
            [
                "-filter_complex_threads",
                "2",
                "-filter_complex",
                "[0:v]split[full][crop];[crop]scale=320:180[small]",
                "-map",
                "[small]",
                "-map",
                "[full]",
                "-pix_fmt",
                "yuv420p10le",
                "-x265-params",
                "pools=1:frame-threads=1:log-level=error:keyint=25:min-keyint=25:scenecut=0",
                "-b:v:0",
                "250k",
                "-b:v:1",
                "1600k",
                "-maxrate:v:0",
                "300k",
                "-maxrate:v:1",
                "2000k",
                "-bufsize:v:0",
                "300k",
                "-bufsize:v:1",
                "2000k",
                "-tag:v",
                "hvc1",
                "-bsf:v",
                "hevc_metadata=colour_primaries=9:transfer_characteristics=18:matrix_coefficients=9",
            ],
            [
                "-f",
                "dash",
                "-seg_duration",
                "1",
                "-adaptation_sets",
                "id=0,streams=v",
                "-init_seg_name",
                "abr-dash-init-$RepresentationID$.m4s",
                "-media_seg_name",
                "abr-dash-$RepresentationID$-$Number%05d$.m4s",
                "abr-dash.mpd",
            ],
            duration=11,
        )
        high, low = self._check_adaptive_switch(
            "abr-dash.mpd",
            (1280, 720, "video/x-h265", "arib-std-b67", 25.0),
            180,
            "/abr-dash-0-",
            "/abr-dash-1-00005.m4s",
        )
        initial = inspect_hevc_initialization((self.path / "abr-dash-init-0.m4s").read_bytes())
        for status in (high, low):
            self.assertEqual((status.profile, status.bit_depth), ("main-10", 10))
            self.assertEqual((status.primaries, status.transfer), ("bt2020", "arib-std-b67"))
            self.assertEqual(status.dash_initialization, initial)
            self.assertIs(status.dash_fragment_protection, False)
            self.assertEqual(max(rep.height for rep in status.dash_manifest.representations), 720)
        self.assertEqual(self.server.requests.count("/abr-dash.mpd"), 1)

    @unittest.skipUnless(
        os.environ.get("LIMEGROVE_REQUIRE_INTEL_VA") == "1"
        and os.environ.get("LIMEGROVE_VULKAN_SDR") == "1",
        "requires Intel VA and the Vulkan tone-mapping plug-in",
    )
    def test_hlg_chroma_siting_reaches_the_vulkan_filter_from_hevc(self):
        from limegrove.playback import GstVideo

        width, height = 320, 180
        raw = pack("<H", 502) * (width * height)
        for right in (596, 412):
            row = pack("<H", 512) * (width // 4) + pack("<H", right) * (width // 4)
            raw += row * (height // 2)
        (self.path / "chroma-edge.yuv").write_bytes(raw)
        ffmpeg = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
        subprocess.run(
            ffmpeg
            + [
                "-stream_loop",
                "-1",
                "-f",
                "rawvideo",
                "-pixel_format",
                "yuv420p10le",
                "-video_size",
                f"{width}x{height}",
                "-framerate",
                "25",
                "-i",
                "chroma-edge.yuv",
                "-t",
                "1.6",
                "-c:v",
                "libx265",
                "-preset",
                "ultrafast",
                "-tag:v",
                "hvc1",
                "-x265-params",
                "pools=2:frame-threads=2:qp=1:log-level=error",
                "-bsf:v",
                "hevc_metadata=colour_primaries=9:transfer_characteristics=18:matrix_coefficients=9",
                "-movflags",
                "+faststart",
                "chroma-edge.mp4",
            ],
            cwd=self.path,
            check=True,
            timeout=30,
        )

        def edge(file):
            pixels = []

            def observe(engine, status):
                if pixels or not (status.tone_mapped and status.rendered):
                    return
                sample = engine._sink.get_property("last-sample")
                if sample is None:
                    return
                buffer = sample.get_buffer()
                meta = GstVideo.buffer_get_video_meta(buffer)
                if meta is None:
                    return
                row_start = meta.offset[0] + height // 2 * meta.stride[0]
                for x in (width // 4, width // 2 - 1, width // 2, 3 * width // 4):
                    pixels.append(tuple(buffer.extract_dup(row_start + x * 4, 3)))

            status = self._play(
                file, (width, height, "video/x-h265", "arib-std-b67", 25.0), observe=observe
            )
            self.assertTrue(status.decoder.startswith("vah265"), status)
            self.assertEqual(status.sink_format, "AB24")
            self.assertEqual(len(pixels), 4, status)
            return pixels

        nearest = edge("chroma-edge.mp4")
        signalled = []
        for location in (0, 1):
            filename = f"chroma-edge-{location}.mp4"
            subprocess.run(
                ffmpeg
                + [
                    "-i",
                    "chroma-edge.mp4",
                    "-c",
                    "copy",
                    "-bsf:v",
                    f"hevc_metadata=chroma_sample_loc_type={location}",
                    "-movflags",
                    "+faststart",
                    filename,
                ],
                cwd=self.path,
                check=True,
                timeout=10,
            )
            signalled.append(edge(filename))

        cosited, centred = signalled
        self.assertAlmostEqual(nearest[1][0], nearest[0][0], delta=3)
        self.assertAlmostEqual(cosited[2][0], cosited[3][0], delta=3)
        self.assertGreater(nearest[1][0] - cosited[1][0], 20)
        self.assertGreater(centred[1][0] - cosited[1][0], 10)
        self.assertGreater(centred[2][0] - cosited[2][0], 20)
        for actual in signalled:
            for column in (0, 3):
                for observed, expected in zip(actual[column], nearest[column], strict=True):
                    self.assertAlmostEqual(observed, expected, delta=3)

    def test_dash_hevc_main10_2160p_50_hlg(self):
        require_hardware = os.environ.get("LIMEGROVE_REQUIRE_INTEL_VA") == "1"
        require_tone_map = require_hardware and os.environ.get("LIMEGROVE_VULKAN_SDR") == "1"
        self._generate(
            "3840x2160",
            50,
            "libx265",
            [
                "-pix_fmt",
                "yuv420p10le",
                "-profile:v",
                "main10",
                "-tag:v",
                "hvc1",
                "-color_trc",
                "arib-std-b67",
                "-colorspace",
                "bt2020nc",
                "-color_primaries",
                "bt2020",
                "-x265-params",
                "pools=2:frame-threads=2:log-level=error",
                "-bsf:v",
                "hevc_metadata=colour_primaries=9:transfer_characteristics=18:matrix_coefficients=9",
            ],
            ["-f", "dash", "-seg_duration", "1", "hevc.mpd"],
            solid_colour=True,
            duration=8 if require_hardware else 4,
        )
        client = BBCClient(transport=BBCTransport(allow_loopback=True))
        url = f"http://127.0.0.1:{self.server.server_port}/hevc.mpd"
        manifest, effective_url = client.fetch_manifest_with_url(url)
        inspected = inspect_manifest(
            manifest, effective_url, self.fail, include_initialization=True
        )
        self.assertIsNotNone(inspected.initialization_url)
        initialization = inspect_hevc_initialization(
            client.fetch_initialization(
                inspected.initialization_url, limit=MAX_INITIALIZATION_BYTES
            )
        )
        self.assertEqual((initialization["width"], initialization["height"]), (3840, 2160))
        self.assertEqual(
            (initialization["profile"], initialization["bit_depth"]), ("HEVC Main 10", 10)
        )
        # This muxer can carry HLG only in the bitstream. Check the transfer below after decode.
        self.assertFalse(initialization["protection_signalled"])

        requests_before_playback = self.server.requests.count("/hevc.mpd")
        init_path = "/" + inspected.initialization_url.rsplit("/", 1)[1]
        init_requests_before_playback = self.server.requests.count(init_path)
        status = self._play("hevc.mpd", (3840, 2160, "video/x-h265", "arib-std-b67", 50.0))
        self.assertEqual(status.dash_manifest, inspected.manifest)
        self.assertEqual(status.dash_initialization, initialization)
        self.assertIs(status.dash_fragment_protection, False)
        self.assertEqual(self.server.requests.count("/hevc.mpd"), requests_before_playback + 1)
        self.assertEqual(self.server.requests.count(init_path), init_requests_before_playback + 1)
        self.assertEqual(
            (status.profile, status.bit_depth, status.primaries), ("main-10", 10, "bt2020")
        )
        self.assertIsNotNone(status.delivery, status)
        self.assertGreater(status.delivery.seconds, 1, status)
        self.assertGreater(status.delivery.rendered, 0, status)
        self.assertLess(status.delivery.rendered, status.rendered, status)
        if require_tone_map:
            self.assertTrue(status.tone_mapped, status)
            self.assertEqual(status.sink_memory, "DMABuf", status)
            self.assertTrue(status.sink_format and status.sink_format.startswith("AB24"), status)
        if require_hardware:
            self.assertTrue(status.decoder.startswith("vah265"), status)
            self.assertIsNotNone(status.decoded_memory, status)
            self.assertIsNotNone(status.sink_memory, status)
            self.assertIsNotNone(status.sink_format, status)
            self.assertGreaterEqual(status.position, 7, status)
            self.assertLessEqual(status.dropped, 2, status)
            self.assertIsNotNone(status.delivery, status)
            self.assertIsNotNone(status.delivery.video_seconds, status)
            self.assertGreater(status.delivery.video_seconds, 6, status)
            self.assertAlmostEqual(
                status.delivery.video_seconds, status.delivery.seconds, delta=0.4
            )
            print(
                f"{status.decoder} decoded {status.width}×{status.height} at {status.fps:g} fps, "
                f"{status.profile}, {status.bit_depth}-bit {status.primaries} / {status.transfer}. "
                f"Dropped {status.dropped} frames through {status.position:.2f}s. "
                f"Decoder memory: {status.decoded_memory}. "
                f"GTK sink: {status.sink_memory} / {status.sink_format}. "
                f"Vulkan tone mapping: {'active' if status.tone_mapped else 'inactive'}."
            )

    def test_delivery_sample_resets_at_playback_discontinuities(self):
        from limegrove.playback import Gst, VideoDelivery

        engine = self.engine_type(
            self.Gtk.Picture(), lambda _status: None, lambda _ended: None, allow_loopback=True
        )
        engine._player = Mock()
        engine._sink = Mock()
        self.addCleanup(engine.stop)
        uhd, hd = (3840, 2160), (1920, 1080)
        segment = Gst.Segment.new()
        segment.init(Gst.Format.TIME)
        segment.start = 10 * Gst.SECOND
        segment.time = 2 * Gst.SECOND
        previous = (0, 0)

        def sample(now, counts, video_format=uhd, *, reset_counts=False, pts=None):
            nonlocal previous
            buffer = Gst.Buffer.new()
            if pts is not None:
                buffer.pts = round(pts * Gst.SECOND)
            engine._sink.get_property.return_value = Gst.Sample.new(buffer, None, segment, None)
            delivery = engine._measure_delivery(
                now,
                counts,
                video_format,
                reset_counts=reset_counts,
                rendered_advanced=counts[0] > previous[0],
            )
            previous = counts
            engine._update(delivery=delivery)
            return delivery

        self.assertIsNone(sample(1, (10, 2), pts=11))
        self.assertEqual(sample(61, (3010, 2), pts=70.8), VideoDelivery(60, 3000, 0, 59.8))
        engine.pause()
        self.assertEqual(sample(90, (3010, 2), pts=100), VideoDelivery(60, 3000, 0, 59.8))
        self.assertEqual(sample(90.3, (0, 0), reset_counts=True), VideoDelivery(60, 3000, 0, 59.8))
        self.assertEqual(sample(90.7, (0, 0)), VideoDelivery(60, 3000, 0, 59.8))
        engine.resume()
        self.assertIsNone(engine._status.delivery)
        self.assertIsNone(sample(91, (0, 0)))
        self.assertIsNone(sample(91.3, (10, 0)))
        self.assertIsNone(sample(91.7, (10, 0)))
        self.assertEqual(sample(93.3, (109, 1)), VideoDelivery(2, 99, 1))

        engine.seek(28)
        self.assertIsNone(engine._status.delivery)
        self.assertIsNone(sample(94, (109, 1)))
        engine._update(seeking=False)
        self.assertIsNone(sample(94.3, (109, 1)))
        self.assertIsNone(sample(94.7, (109, 1)))
        self.assertIsNone(sample(95, (119, 1), pts=38))
        self.assertEqual(sample(96, (169, 1), pts=39), VideoDelivery(1, 50, 0, 1))

        message = Mock(type=Gst.MessageType.BUFFERING)
        message.parse_buffering.return_value = 25
        engine._message(None, message)
        self.assertIsNone(engine._status.delivery)
        message.parse_buffering.return_value = 100
        engine._message(None, message)
        self.assertIsNone(sample(100, (169, 1)))
        self.assertIsNone(sample(101, (219, 1), pts=40))
        self.assertEqual(sample(102, (269, 1), pts=41), VideoDelivery(1, 50, 0, 1))
        self.assertIsNone(sample(103, (319, 1), hd, pts=42))
        self.assertEqual(sample(104, (369, 1), hd, pts=43), VideoDelivery(1, 50, 0, 1))
        self.assertIsNone(sample(105, (10, 0), hd, reset_counts=True, pts=44))
        self.assertIsNone(sample(106, (60, 0), hd, pts=45))
        self.assertEqual(sample(107, (110, 0), hd, pts=46), VideoDelivery(1, 50, 0, 1))
        self.assertIsNone(sample(108, (160, 0), hd, pts=45.5))
        self.assertEqual(sample(109, (210, 0), hd, pts=46.5), VideoDelivery(1, 50, 0, 1))
        self.assertEqual(sample(110, (210, 0), hd, pts=99), VideoDelivery(2, 50, 0, 1))

    def _dash_with_audio_roles(self, duration):
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=320x180:rate=25",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=48000",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=660:sample_rate=48000",
                "-map",
                "0:v",
                "-map",
                "1:a",
                "-map",
                "2:a",
                "-t",
                str(duration),
                "-c:v",
                "libx264",
                "-threads",
                "1",
                "-g",
                "25",
                "-bsf:v",
                "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1",
                "-c:a",
                "aac",
                "-ac",
                "2",
                "-adaptation_sets",
                "id=0,streams=v id=1,streams=1 id=2,streams=2",
                "-seg_duration",
                "1",
                "-f",
                "dash",
                "audio-roles.mpd",
            ],
            cwd=self.path,
            check=True,
            timeout=30,
        )
        path = self.path / "audio-roles.mpd"
        mpd = ET.parse(path)
        namespace = mpd.getroot().tag.split("}")[0] + "}"
        ET.register_namespace("", namespace[1:-1])
        main, described = mpd.findall(".//{*}AdaptationSet[@contentType='audio']")
        for adaptation, number, role in ((main, "232", "main"), (described, "1", "alternate")):
            adaptation.set("id", number)
            adaptation.set("lang", "en")
            ET.SubElement(
                adaptation, namespace + "Role", schemeIdUri="urn:mpeg:dash:role:2011", value=role
            )
            ET.SubElement(
                adaptation,
                namespace + "AudioChannelConfiguration",
                schemeIdUri="urn:mpeg:dash:23003:3:audio_channel_configuration:2011",
                value="2",
            )
        ET.SubElement(
            described,
            namespace + "Accessibility",
            schemeIdUri="urn:tva:metadata:cs:AudioPurposeCS:2007",
            value="1",
        )
        mpd.write(path, encoding="utf-8", xml_declaration=True)
        return path, mpd

    def test_dash_audio_roles_follow_adaptation_ids_and_remain_selectable(self):
        path, _ = self._dash_with_audio_roles(4)

        selected_labels = []

        def observe(_engine, status):
            selected_labels.extend(
                track.label for track in status.audio_tracks if track.index == status.audio_index
            )

        self._play(
            path.name, (320, 180, "video/x-h264", "bt709", 25.0), switch_audio=True, observe=observe
        )
        self.assertEqual(
            tuple(dict.fromkeys(selected_labels)), ("Main Stereo", "Audio Description Stereo")
        )
        self.assertEqual(self.server.requests.count("/audio-roles.mpd"), 1)

    def test_dash_reopening_restores_selected_audio_and_captions_by_metadata(self):
        from limegrove.playback import Gst

        first, mpd = self._dash_with_audio_roles(8)
        period = mpd.find(".//{*}Period")
        namespace = period.tag.split("}")[0] + "}"
        for identifier, language, cue in (("301", "en", "English cue"), ("302", "cy", "Welsh cue")):
            text = ET.SubElement(
                period,
                namespace + "AdaptationSet",
                id=identifier,
                contentType="text",
                lang=language,
                mimeType="text/vtt",
            )
            representation = ET.SubElement(
                text, namespace + "Representation", id=identifier, bandwidth="2048"
            )
            ET.SubElement(
                representation,
                namespace + "SegmentTemplate",
                timescale="1",
                duration="8",
                startNumber="1",
                media=f"choice-{language}-$Number$.vtt",
            )
            (self.path / f"choice-{language}-1.vtt").write_text(
                "WEBVTT\n\n"
                + "".join(
                    f"00:00:{second:02}.030 --> 00:00:{second:02}.940\n{cue}\n\n"
                    for second in range(8)
                )
            )
        mpd.write(first, encoding="utf-8", xml_declaration=True)

        alternate = self.path / "choices-alternate.mpd"
        tracks = [
            node
            for node in period.findall("{*}AdaptationSet")
            if node.get("contentType") in {"audio", "text"}
        ]
        for node, identifier in zip(reversed(tracks), (401, 402, 403, 404), strict=True):
            period.remove(node)
            node.set("id", str(identifier))
            period.append(node)
        mpd.write(alternate, encoding="utf-8", xml_declaration=True)

        window = self.Gtk.Window(default_width=320, default_height=180)
        picture = self.Gtk.Picture()
        window.set_child(picture)
        window.present()
        self.addCleanup(window.destroy)
        loop = self.GLib.MainLoop()
        overlays = set()
        cues = set()
        requested = []
        saved = []
        resumed = []
        errors = []
        origin = f"http://127.0.0.1:{self.server.server_port}"

        def capture_cue(_pad, info, route):
            buffer = info.get_buffer()
            cues.add((route, buffer.extract_dup(0, min(buffer.get_size(), 32)).rstrip(b"\0")))
            return Gst.PadProbeReturn.OK

        def choose(audio, subtitle):
            engine.select_audio(audio)
            engine.select_subtitle(subtitle)
            return self.GLib.SOURCE_REMOVE

        def reopen(position):
            engine.play(f"{origin}/{alternate.name}", start=position)
            return self.GLib.SOURCE_REMOVE

        def observe(status):
            if status.error:
                errors.append(status.error)
                loop.quit()
            if not (status.rendered and status.audio_tracks and len(status.subtitle_tracks) == 2):
                return
            overlay = engine._subtitle_overlay
            route = bool(saved)
            if overlay is not None and overlay not in overlays:
                overlays.add(overlay)
                overlay.get_static_pad("subtitle_sink").add_probe(
                    Gst.PadProbeType.BUFFER, capture_cue, route
                )
            audio = next(
                track for track in status.audio_tracks if track.label == "Audio Description Stereo"
            )
            caption = next(track for track in status.subtitle_tracks if track.label == "cy")
            if not route and not requested:
                requested.append(True)
                self.GLib.idle_add(choose, audio.index, caption.index)
            if (status.audio_index, status.subtitle_index) != (audio.index, caption.index):
                return
            if (route, b"Welsh cue") not in cues:
                return
            if not route and status.position >= 1.0:
                saved.append((audio.index, caption.index, status.position))
                self.GLib.idle_add(reopen, status.position)
            elif route and not status.seeking and status.position >= saved[0][2]:
                resumed.append((audio.index, caption.index, status.position))
                loop.quit()

        engine = self.engine_type(picture, observe, lambda _: loop.quit(), allow_loopback=True)
        self.addCleanup(engine.stop)
        timer = self.GLib.timeout_add_seconds(
            15, lambda: (loop.quit(), self.GLib.SOURCE_CONTINUE)[1]
        )
        try:
            engine.play(f"{origin}/{first.name}")
            loop.run()
        finally:
            self.GLib.source_remove(timer)
        self.assertFalse(errors, errors)
        self.assertTrue(resumed, (saved, cues, self.server.requests[-15:]))
        self.assertNotEqual(saved[0][:2], resumed[0][:2])
        self.assertIn(f"/{alternate.name}", self.server.requests)

    def test_live_hls_playlist_decodes_without_ending(self):
        self._generate(
            "1280x720",
            25,
            "libx264",
            [
                "-bsf:v",
                "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1",
            ],
            [
                "-f",
                "hls",
                "-hls_time",
                "1",
                "-hls_list_size",
                "4",
                "-hls_flags",
                "omit_endlist",
                "live.m3u8",
            ],
        )
        manifest = self.path / "live.m3u8"
        self.server.live_update = manifest.read_text()
        lines = self.server.live_update.splitlines(keepends=True)
        self.assertEqual(lines[-1].strip(), "live3.ts")
        manifest.write_text("".join(lines[:-2]))
        self._play("live.m3u8", (1280, 720, "video/x-h264", "bt709", 25.0), live=True)

    def test_hls_vod_recovers_after_a_midstream_http_503_burst(self):
        self._generate(
            "320x180",
            25,
            "libx264",
            [
                "-bsf:v",
                "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1",
            ],
            ["-f", "hls", "-hls_time", "1", "-hls_playlist_type", "vod", "recover.m3u8"],
            duration=6,
        )
        self.server.recovery_requests = []
        pipelines = set()

        def observe(engine, status):
            if engine._player and status.rendered:
                pipelines.add(engine._player)

        status = self._play(
            "recover.m3u8", (320, 180, "video/x-h264", "bt709", 25.0), observe=observe
        )
        self.assertGreaterEqual(status.position, 5, status)
        attempts = self.server.recovery_requests
        self.assertGreaterEqual(len(attempts), 2, self.server.requests)
        self.assertGreaterEqual(attempts[-1] - attempts[0], 0.35)
        self.assertEqual(len(pipelines), 1)

    def test_dash_vod_reports_an_interruption_after_persistent_fragment_errors(self):
        self._generate(
            "320x180",
            25,
            "libx264",
            [
                "-bsf:v",
                "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1",
            ],
            [
                "-f",
                "dash",
                "-seg_duration",
                "1",
                "-media_seg_name",
                "interrupted-$Number%05d$.m4s",
                "interrupted.mpd",
            ],
            duration=8,
        )
        status = self._play(
            "interrupted.mpd",
            (320, 180, "video/x-h264", "bt709", 25.0),
            expected_error="The stream ended before the programme finished.",
        )
        self.assertEqual(status.duration, 8)
        self.assertGreaterEqual(status.position, 4)
        self.assertLessEqual(status.position, 5.1)
        self.assertFalse(status.access_denied)
        self.assertGreaterEqual(self.server.requests.count("/interrupted-00006.m4s"), 2)

    def test_cdn_authentication_rejection_is_terminal_and_sanitized(self):
        loop = self.GLib.MainLoop()
        statuses = []
        ended = []

        def finished(value):
            ended.append(value)
            loop.quit()

        engine = self.engine_type(
            self.Gtk.Picture(),
            statuses.append,
            finished,
            allow_loopback=True,
        )
        self.addCleanup(engine.stop)

        def timeout():
            loop.quit()
            return self.GLib.SOURCE_CONTINUE

        timer = self.GLib.timeout_add_seconds(8, timeout)
        try:
            engine.play(f"http://127.0.0.1:{self.server.server_port}/denied.mpd?secret=fixture")
            loop.run()
        finally:
            self.GLib.source_remove(timer)
        self.assertEqual(ended, [False])
        self.assertTrue(statuses[-1].access_denied, statuses[-1])
        self.assertNotIn("fixture", statuses[-1].error)

    def test_stalled_source_times_out_only_when_playing(self):
        from limegrove import playback

        loop = self.GLib.MainLoop()
        self.server.release_stall = threading.Event()
        self.addCleanup(self.server.release_stall.set)
        statuses = []
        completions = []
        pause_samples = []

        def finished(eos):
            completions.append(eos)
            loop.quit()

        engine = self.engine_type(
            self.Gtk.Picture(), statuses.append, finished, allow_loopback=True
        )
        self.addCleanup(engine.stop)

        def resume():
            pause_samples.append((statuses[-1].paused, statuses[-1].error))
            engine.resume()
            return self.GLib.SOURCE_CONTINUE

        def timeout():
            loop.quit()
            return self.GLib.SOURCE_CONTINUE

        with patch.object(playback, "_VIDEO_IDLE_TIMEOUT", 0.5):
            engine.play(f"http://127.0.0.1:{self.server.server_port}/stalled.mpd", paused=True)
            unpause = self.GLib.timeout_add(1000, resume)
            deadline = self.GLib.timeout_add_seconds(5, timeout)
            try:
                loop.run()
            finally:
                self.GLib.source_remove(unpause)
                self.GLib.source_remove(deadline)

        self.assertEqual(pause_samples, [(True, None)])
        self.assertEqual(completions, [False])
        self.assertIn("/stalled.mpd", self.server.requests)
        self.assertEqual(statuses[-1].error, "The stream stopped sending video.")
        self.assertFalse(statuses[-1].access_denied)
        self.assertFalse(statuses[-1].buffering)

    def test_audio_track_switch_preserves_video(self):
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=320x180:rate=25",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=880",
                "-map",
                "0:v",
                "-map",
                "1:a",
                "-map",
                "2:a",
                "-t",
                "3",
                "-c:a",
                "aac",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-bsf:v",
                "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1",
                "alternate.mkv",
            ],
            cwd=self.path,
            check=True,
            timeout=30,
        )
        self._play("alternate.mkv", (320, 180, "video/x-h264", "bt709", 25.0), switch_audio=True)
