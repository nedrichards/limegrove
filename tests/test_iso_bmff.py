"""Inspect ISO BMFF metadata without decoding video or contacting a service."""

import json
import unittest
from struct import pack, pack_into

from limegrove.iso_bmff import (
    MAX_INITIALIZATION_BYTES,
    DashMetadataPrefix,
    InitializationError,
    inspect_fragment_protection,
    inspect_hevc_initialization,
)


def box(kind, contents=b""):
    return pack(">I4s", len(contents) + 8, kind) + contents


def configuration(*, profile=2, bit_depth=10, num_arrays=1):
    contents = bytearray(23)
    contents[0] = 1
    contents[1] = profile
    contents[17] = 0xF8 | (bit_depth - 8)
    contents[22] = num_arrays
    # One VPS NAL unit. Only the decoder configuration header is inspected.
    return box(b"hvcC", contents + b"\x20\x00\x01\x00\x02\x40\x01")


def colour(primaries=9, transfer=18):
    return box(b"colr", pack(">4sHHHB", b"nclx", primaries, transfer, 9, 0))


def video(*children, kind=b"hvc1"):
    contents = bytearray(78)
    pack_into(">HH", contents, 24, 3840, 2160)
    return box(kind, bytes(contents) + b"".join(children))


def movie(*entries, extra=b"", count=None):
    count = len(entries) if count is None else count
    contents = pack(">II", 0, count) + b"".join(entries)
    for kind in (b"stsd", b"stbl", b"minf", b"mdia", b"trak"):
        contents = box(kind, contents)
    return box(b"moov", extra + contents)


class InitializationTests(unittest.TestCase):
    def test_streaming_prefix_handles_split_headers_and_stops_before_media(self):
        body = movie(video(configuration(), colour()))
        extended_movie = pack(">I4sQ", 1, b"moov", len(body) + 8) + body[8:]
        prefix = box(b"ftyp", b"iso6") + extended_movie + box(b"pssh", b"fixture-private")
        # Only the media header is needed, even for a large fragment.
        for kind in (b"styp", b"moof", b"mdat"):
            with self.subTest(kind=kind):
                capture = DashMetadataPrefix()
                header = pack(">I4sQ", 1, kind, MAX_INITIALIZATION_BYTES * 2)
                for value in prefix + header[:-1]:
                    capture.push(bytes((value,)))
                    self.assertIsNone(capture.read_initialization())
                capture.push(header[-1:] + b"media")
                observed = capture.read_initialization()
                self.assertEqual(observed, prefix)
                self.assertTrue(inspect_hevc_initialization(observed)["protection_signalled"])

    def test_streaming_prefix_is_bounded(self):
        capture = DashMetadataPrefix()
        capture.push(pack(">I4s", MAX_INITIALIZATION_BYTES + 1, b"moov"))
        with self.assertRaisesRegex(InitializationError, "box size"):
            capture.read_initialization()
        capture = DashMetadataPrefix()
        capture.push(box(b"free", b"\0" * (MAX_INITIALIZATION_BYTES - 8)))
        with self.assertRaisesRegex(InitializationError, "size limit"):
            capture.read_initialization()

    def test_reads_main_10_hlg_from_the_video_sample_description(self):
        data = box(b"ftyp", b"iso6\0\0\0\0iso6") + movie(video(configuration(), colour()))
        self.assertEqual(
            inspect_hevc_initialization(data),
            {
                "width": 3840,
                "height": 2160,
                "profile": "HEVC Main 10",
                "bit_depth": 10,
                "color_primaries": "BT.2020",
                "transfer": "HLG",
                "protection_signalled": False,
            },
        )

    def test_ignores_colour_boxes_outside_the_video_sample_entry(self):
        data = movie(video(configuration(profile=1, bit_depth=8), kind=b"hev1"), extra=colour())
        report = inspect_hevc_initialization(data + box(b"free", colour()))
        self.assertEqual((report["profile"], report["bit_depth"]), ("HEVC Main", 8))
        self.assertIsNone(report["color_primaries"])
        self.assertIsNone(report["transfer"])

    def test_reads_pq_and_extended_box_sizes(self):
        data = movie(video(configuration(), colour(transfer=16)))
        header = pack(">I4sQ", 1, b"moov", len(data) + 8)
        self.assertEqual(inspect_hevc_initialization(header + data[8:])["transfer"], "PQ")

    def test_reports_protection_signals_without_outputting_protection_data(self):
        private_data = b"omit-this-data"
        pssh = box(b"pssh", private_data)
        sinf = box(b"sinf", private_data)
        encrypted = movie(video(sinf, kind=b"encv"))
        protected = movie(video(configuration(), sinf))
        clear = movie(video(configuration()))
        with_pssh = movie(video(configuration()), extra=pssh)
        for data in (encrypted, protected, pssh + clear, with_pssh):
            with self.subTest(size=len(data)):
                report = inspect_hevc_initialization(data)
                self.assertTrue(report["protection_signalled"])
                self.assertNotIn(private_data.decode(), json.dumps(report))

    def test_rejects_unsupported_or_malformed_initialization(self):
        valid = movie(video(configuration(), colour()))
        examples = (
            b"",
            valid[:-1],
            movie(box(b"avc1")),
            movie(video(colour())),
            movie(video(configuration()), count=2),
            movie(video(configuration(num_arrays=2))),
            movie(video(configuration(), colour(), colour())),
            movie(video(configuration(), box(b"colr", b"nclx"))),
            movie(video(configuration()), video(configuration())),
            box(b"free", valid),
        )
        for data in examples:
            with self.subTest(size=len(data)):
                with self.assertRaises(InitializationError):
                    inspect_hevc_initialization(data)

    def test_carries_known_protection_when_metadata_cannot_be_read(self):
        broken = box(b"hvcC", b"")
        for data in (
            movie(video(broken), extra=box(b"pssh")),
            movie(video(broken, kind=b"encv")),
            movie(video(broken, box(b"sinf"))),
            movie(video(broken), box(b"enca")),
        ):
            with self.subTest(size=len(data)), self.assertRaises(InitializationError) as error:
                inspect_hevc_initialization(data)
            self.assertTrue(error.exception.protection_signalled)

    def test_rejects_an_initialization_larger_than_the_transfer_limit(self):
        with self.assertRaisesRegex(InitializationError, "exceeds the size limit"):
            inspect_hevc_initialization(b"\0" * (MAX_INITIALIZATION_BYTES + 1))


def fragment(*fields, extra=b""):
    tfhd = box(b"tfhd", pack(">II", 0, 1))
    trun = box(b"trun", pack(">II", 0, 1))
    return box(b"moof", extra + box(b"traf", tfhd + trun + b"".join(fields)))


class FragmentTests(unittest.TestCase):
    def test_capture_reuses_coalesced_bytes_and_handles_a_split_fragment(self):
        initialization = movie(video(configuration(), colour()))
        media = box(b"styp", b"msdh") + box(b"sidx") + fragment()
        for split in (8, len(media) - 1, len(media)):
            with self.subTest(split=split):
                capture = DashMetadataPrefix()
                capture.push(initialization + media[:split])
                self.assertEqual(capture.read_initialization(), initialization)
                if split < len(media):
                    self.assertIsNone(capture.read_fragment())
                capture.push(media[split:] + box(b"mdat", b"sample data"))
                self.assertEqual(capture.read_fragment(), media)
        self.assertFalse(inspect_fragment_protection(media))

    def test_capture_stops_at_mdat_reinitialization_or_size_limit(self):
        initialization = movie(video(configuration()))
        for media in (
            box(b"mdat"),
            box(b"styp") + initialization,
            pack(">I4s", MAX_INITIALIZATION_BYTES, b"moof"),
        ):
            with self.subTest(media=media):
                capture = DashMetadataPrefix()
                capture.push(initialization + media)
                self.assertEqual(capture.read_initialization(), initialization)
                with self.assertRaises(InitializationError):
                    capture.read_fragment()

    def test_reports_recognized_fragment_protection_signals(self):
        pssh = box(b"pssh", b"\0" * 24)
        for data in (
            box(b"styp") + pssh + fragment(),
            fragment(extra=pssh),
            fragment(box(b"senc", b"\0" * 8)),
            fragment(box(b"sgpd", pack(">I4sI", 0, b"seig", 0))),
            fragment(box(b"sbgp", pack(">I4sI", 0, b"seig", 0))),
            fragment(box(b"saiz", pack(">I4sIBI", 1, b"cenc", 0, 8, 1))),
            fragment(box(b"saio", pack(">I4sIII", 1, b"cbcs", 0, 1, 0))),
        ):
            with self.subTest(data=data):
                self.assertTrue(inspect_fragment_protection(data))

    def test_generic_auxiliary_information_and_later_fragments_are_out_of_scope(self):
        later = fragment(box(b"senc", b"\0" * 8))
        self.assertFalse(
            inspect_fragment_protection(
                fragment(
                    box(b"saiz", pack(">IBI", 0, 8, 1)),
                    box(b"saio", pack(">I4sIII", 1, b"stai", 0, 1, 0)),
                    box(b"sbgp", pack(">I4sI", 0, b"roll", 0)),
                )
                + box(b"mdat", later)
                + later
            )
        )

    def test_absent_or_truncated_fragment_is_unavailable(self):
        for data in (
            fragment()[:-1],
            fragment(box(b"senc")),
            fragment(box(b"saio", pack(">I4s", 1, b"cenc"))),
            box(b"styp"),
            box(b"moof"),
            box(b"moof", box(b"traf")),
        ):
            with self.subTest(data=data), self.assertRaises(InitializationError):
                inspect_fragment_protection(data)
