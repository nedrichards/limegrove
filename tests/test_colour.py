"""Opt-in readback of a BT.2020 HLG texture rendered to sRGB under GTK."""

import os
import struct
import subprocess
import unittest
from itertools import pairwise


@unittest.skipUnless(os.environ.get("LIMEGROVE_COLOUR_TESTS") == "1", "requires GTK with Vulkan")
class ColourTest(unittest.TestCase):
    def test_hlg_to_srgb_readback(self):
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Gdk", "4.0")
        gi.require_version("Gsk", "4.0")
        gi.require_version("Graphene", "1.0")
        from gi.repository import Gdk, GLib, Graphene, Gsk, Gtk

        self.assertTrue(Gtk.init_check())
        params = Gdk.CicpParams.new()
        params.set_color_primaries(9)
        params.set_transfer_function(18)
        params.set_matrix_coefficients(0)  # RGB
        params.set_range(Gdk.CicpRange.FULL)

        values = (0, 32768, 49152, 65535)
        pixels = b"".join(struct.pack("=HHHH", value, value, value, 65535) for value in values)
        texture = Gdk.MemoryTextureBuilder.new()
        texture.set_width(len(values))
        texture.set_height(1)
        texture.set_stride(len(pixels))
        texture.set_format(Gdk.MemoryFormat.R16G16B16A16)
        texture.set_bytes(GLib.Bytes.new(pixels))
        texture.set_color_state(params.build_color_state())

        source = texture.build()

        def read_srgb(image):
            downloader = Gdk.TextureDownloader.new(image)
            downloader.set_format(Gdk.MemoryFormat.R8G8B8A8)
            downloader.set_color_state(Gdk.ColorState.get_srgb())
            data, _stride = downloader.download_bytes()
            return tuple(data.get_data()[0 : len(values) * 4 : 4])

        direct = read_srgb(source)
        window = Gtk.Window()
        window.present()
        self.addCleanup(window.destroy)
        bounds = Graphene.Rect().init(0, 0, len(values), 1)
        renderer = window.get_renderer()
        output = renderer.render_texture(Gsk.TextureNode.new(source, bounds), bounds)
        rendered = read_srgb(output)
        for samples in (direct, rendered):
            self.assertEqual(samples[0], 0)
            self.assertTrue(0 < samples[1] < 255 and samples[1] != 128, samples)
            self.assertEqual(tuple(sorted(samples)), samples)
        print(f"Direct GDK texture conversion: {direct}")
        print(f"{type(renderer).__name__} HLG to sRGB readback: {rendered}")


@unittest.skipUnless(os.environ.get("LIMEGROVE_COLOUR_TESTS") == "1", "requires recent FFmpeg")
class SDRReferenceTest(unittest.TestCase):
    def test_perceptual_mapping_preserves_hlg_highlight_steps(self):
        width, height = 64, 16
        levels = (64, 502, 721, 940)
        row = [level for level in levels for _ in range(width // len(levels))]
        luma = row * height
        chroma = [512] * (width * height // 2)
        planes = luma + chroma
        source = struct.pack(f"<{len(planes)}H", *planes)

        def read_luma(intent):
            # CICP 9/18 is BT.2020 HLG and 1/1 is BT.709.
            conversion = (
                "scale=in_range=tv:out_range=tv:in_color_matrix=bt2020:"
                "out_color_matrix=bt709:in_primaries=9:out_primaries=1:"
                f"in_transfer=18:out_transfer=1:intent={intent}"
            )
            frame = subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "rawvideo",
                    "-pixel_format",
                    "yuv420p10le",
                    "-video_size",
                    f"{width}x{height}",
                    "-i",
                    "pipe:0",
                    "-vf",
                    conversion,
                    "-frames:v",
                    "1",
                    "-pix_fmt",
                    "yuv420p",
                    "-f",
                    "rawvideo",
                    "pipe:1",
                ],
                input=source,
                stdout=subprocess.PIPE,
                check=True,
                timeout=10,
            ).stdout
            self.assertEqual(len(frame), len(planes))
            return tuple(frame[x] for x in range(8, width, 16))

        clipped = read_luma("relative_colorimetric")
        mapped = read_luma("perceptual")
        self.assertTrue(all(low < high for low, high in pairwise(mapped)), mapped)
        self.assertGreater(mapped[-1] - mapped[-2], clipped[-1] - clipped[-2] + 16)
        print(f"FFmpeg BT.709 luma, relative colorimetric: {clipped}, perceptual: {mapped}")
