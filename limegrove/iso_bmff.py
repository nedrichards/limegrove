"""Read bounded HEVC initialization and ISO BMFF fragment metadata."""

from collections.abc import Iterator
from struct import unpack_from

MAX_INITIALIZATION_BYTES = 1024 * 1024

_HEVC_PROFILES = {1: "HEVC Main", 2: "HEVC Main 10", 3: "HEVC Main Still Picture"}
_PRIMARIES = {1: "BT.709", 9: "BT.2020", 12: "Display P3"}
_TRANSFER = {1: "BT.709", 16: "PQ", 18: "HLG"}
_SAMPLE_TABLE_PATH = (b"trak", b"mdia", b"minf", b"stbl", b"stsd")
_VISUAL_SAMPLE_ENTRY_SIZE = 78
_MEDIA_BOXES = {b"styp", b"moof", b"mdat"}
_CENC_SCHEMES = {b"cenc", b"cens", b"cbc1", b"cbcs"}


class InitializationError(ValueError):
    """Malformed or unsupported ISO BMFF metadata."""

    protection_signalled = False


def _box_header(data, offset):
    size, kind = unpack_from(">I4s", data, offset)
    header = 8
    if size == 1:
        if len(data) - offset < 16:
            return None
        size = unpack_from(">Q", data, offset + 8)[0]
        if not size:
            raise InitializationError("Invalid extended initialization box size")
        header = 16
    if kind == b"uuid":
        header += 16
    return size, kind, header


def _boxes(data: memoryview) -> Iterator[tuple[bytes, memoryview]]:
    offset = 0
    while offset < len(data):
        remaining = len(data) - offset
        if remaining < 8:
            raise InitializationError("Truncated initialization box header")
        box = _box_header(data, offset)
        if box is None:
            raise InitializationError("Truncated extended initialization box header")
        size, kind, header = box
        size = size or remaining
        if not header <= size <= remaining:
            raise InitializationError("Invalid initialization box size")
        yield kind, data[offset + header : offset + size]
        offset += size


class DashMetadataPrefix:
    """Collect DASH metadata through the first movie fragment under a shared byte limit."""

    def __init__(self):
        self._data = bytearray()
        self._offset = 0
        self._media_offset = None

    @property
    def initialized(self):
        return self._media_offset is not None

    @property
    def remaining(self):
        return MAX_INITIALIZATION_BYTES - len(self._data)

    def push(self, data: bytes):
        self._data.extend(data[: self.remaining])

    def _read_until(self, before, *, through=None):
        while len(self._data) - self._offset >= 8:
            box = _box_header(self._data, self._offset)
            if box is None:
                break
            size, kind, header = box
            if kind in before:
                if size and size < header:
                    raise InitializationError("Invalid DASH box size")
                return kind
            if not header <= size <= MAX_INITIALIZATION_BYTES - self._offset:
                raise InitializationError("Invalid bounded DASH metadata box size")
            if self._offset + size > len(self._data):
                break
            self._offset += size
            if kind == through:
                return kind
        if not self.remaining:
            raise InitializationError("No complete DASH metadata within the size limit")
        return None

    def read_initialization(self) -> bytes | None:
        if self._read_until(_MEDIA_BOXES) is not None:
            self._media_offset = self._offset
            return bytes(self._data[: self._offset])
        return None

    def read_fragment(self) -> bytes | None:
        kind = self._read_until({b"mdat", b"ftyp", b"moov"}, through=b"moof")
        if kind is None:
            return None
        if kind != b"moof":
            raise InitializationError("First movie fragment unavailable")
        return bytes(self._data[self._media_offset : self._offset])


def _boxes_at(data: memoryview, path: tuple[bytes, ...]) -> Iterator[memoryview]:
    if not path:
        yield data
        return
    for kind, contents in _boxes(data):
        if kind == path[0]:
            yield from _boxes_at(contents, path[1:])


def _sample_entries(movie: memoryview) -> Iterator[tuple[bytes, memoryview]]:
    for table in _boxes_at(movie, _SAMPLE_TABLE_PATH):
        if len(table) < 8 or table[0] != 0:
            raise InitializationError("Invalid initialization sample description table")
        expected = unpack_from(">I", table, 4)[0]
        count = 0
        for entry in _boxes(table[8:]):
            count += 1
            yield entry
        if count != expected:
            raise InitializationError("Initialization sample description count does not match")


def _hevc_format(config: memoryview) -> tuple[str | None, int]:
    if len(config) < 23 or config[0] != 1:
        raise InitializationError("Invalid HEVC configuration record")
    offset = 23
    for _ in range(config[22]):
        if len(config) - offset < 3:
            raise InitializationError("Truncated HEVC configuration array")
        units = unpack_from(">H", config, offset + 1)[0]
        offset += 3
        for _ in range(units):
            if len(config) - offset < 2:
                raise InitializationError("Truncated HEVC configuration unit")
            size = unpack_from(">H", config, offset)[0]
            offset += 2 + size
            if size < 2 or offset > len(config):
                raise InitializationError("Invalid HEVC configuration unit size")
    if offset != len(config):
        raise InitializationError("Invalid HEVC configuration record size")

    # The upper two profile byte bits select the profile space.
    profile = _HEVC_PROFILES.get(config[1] & 31) if not config[1] & 0xC0 else None
    return profile, 8 + (config[17] & 7)


def _video_metadata(kind, sample, fields):
    width, height = unpack_from(">HH", sample, 24)
    if not width or not height:
        raise InitializationError("Invalid initialization video dimensions")
    config = None
    colour = None
    for child, contents in fields:
        if child == b"hvcC":
            if config is not None:
                raise InitializationError("Multiple HEVC configuration records")
            config = contents
        elif child == b"colr" and contents[:4] in (b"nclx", b"nclc"):
            minimum_size = 11 if contents[:4] == b"nclx" else 10
            if len(contents) < minimum_size or colour is not None:
                raise InitializationError("Invalid initialization video colour metadata")
            colour = unpack_from(">HH", contents, 4)
    if config is None and kind != b"encv":
        raise InitializationError("Initialization video has no HEVC configuration record")
    profile, bit_depth = _hevc_format(config) if config is not None else (None, None)
    primaries, transfer = colour if colour is not None else (None, None)
    return {
        "width": width,
        "height": height,
        "profile": profile,
        "bit_depth": bit_depth,
        "color_primaries": _PRIMARIES.get(primaries),
        "transfer": _TRANSFER.get(transfer),
    }


def inspect_hevc_initialization(data: bytes) -> dict:
    """Report initialization metadata, without decoding or checking media samples."""
    if len(data) > MAX_INITIALIZATION_BYTES:
        raise InitializationError("Initialization segment exceeds the size limit")

    movie = None
    protected = False
    try:
        for kind, contents in _boxes(memoryview(data)):
            if kind == b"moov":
                if movie is not None:
                    raise InitializationError("Multiple initialization movie boxes")
                movie = contents
            elif kind == b"pssh":
                protected = True
        if movie is None:
            raise InitializationError("Initialization segment contains no movie box")
        for kind, _ in _boxes(movie):
            protected |= kind == b"pssh"

        entries = []
        for kind, contents in _sample_entries(movie):
            protected |= kind in {b"encv", b"enca"}
            if kind in {b"hvc1", b"hev1", b"encv"}:
                entries.append((kind, contents))
        if len(entries) != 1:
            raise InitializationError("Expected one HEVC or protected video sample entry")
        kind, sample = entries[0]
        if len(sample) < _VISUAL_SAMPLE_ENTRY_SIZE:
            raise InitializationError("Truncated initialization video sample entry")

        fields = []
        for child, contents in _boxes(sample[_VISUAL_SAMPLE_ENTRY_SIZE:]):
            protected |= child == b"sinf"
            if child in {b"hvcC", b"colr"}:
                fields.append((child, contents))
        return {**_video_metadata(kind, sample, fields), "protection_signalled": protected}
    except InitializationError as error:
        error.protection_signalled = protected
        raise


def _track_fragment_protection(track: memoryview) -> bool:
    have_header = False
    protected = False
    for kind, payload in _boxes(track):
        if kind == b"tfhd":
            have_header = len(payload) >= 8
        elif kind in {b"senc", b"sgpd", b"sbgp", b"saiz", b"saio"}:
            if len(payload) < 8:
                raise InitializationError("Truncated DASH fragment metadata")
            if kind == b"senc":
                protected = True
            elif kind in {b"sgpd", b"sbgp"}:
                protected |= payload[4:8] == b"seig"
            elif payload[3] & 1:
                if len(payload) < 12:
                    raise InitializationError("Truncated DASH auxiliary information type")
                protected |= bytes(payload[4:8]) in _CENC_SCHEMES
    if not have_header:
        raise InitializationError("DASH fragment has no complete track header")
    return protected


def inspect_fragment_protection(data: bytes) -> bool:
    """Check protection signals through the first moof, across all its tracks."""
    if len(data) > MAX_INITIALIZATION_BYTES:
        raise InitializationError("DASH fragment metadata exceeds the size limit")

    protected = False
    for kind, contents in _boxes(memoryview(data)):
        protected |= kind == b"pssh"
        if kind != b"moof":
            continue
        have_track = False
        for child, payload in _boxes(contents):
            protected |= child == b"pssh"
            if child == b"traf":
                protected |= _track_fragment_protection(payload)
                have_track = True
        if have_track:
            return protected
        break
    raise InitializationError("No movie fragment with track metadata")
