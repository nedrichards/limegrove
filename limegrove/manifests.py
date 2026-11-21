"""Inspect DASH and HLS signalling without retaining manifest resource URLs."""

import re
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from urllib.parse import urljoin, urlsplit

MAX_MANIFEST_BYTES = 4_000_000
_CICP = "urn:mpeg:mpegb:cicp:"
_TRANSFER = {"1": "BT.709", "16": "PQ", "18": "HLG"}
_PRIMARIES = {"1": "BT.709", "9": "BT.2020", "12": "Display P3"}
_CODEC_TYPES = {
    "avc1": "video",
    "avc3": "video",
    "av01": "video",
    "hvc1": "video",
    "hev1": "video",
    "vp09": "video",
    "mp4a": "audio",
    "ac-3": "audio",
    "ec-3": "audio",
    "opus": "audio",
    "flac": "audio",
    "wvtt": "text",
    "stpp": "text",
}
_CODEC_SUFFIX = re.compile(r"(?:\.[0-9A-Fa-fHLMhlm]{1,12}){0,9}")
_HLS_ATTRIBUTE = re.compile(r'([A-Z0-9-]+)=("[^"\r\n]*"|[^,"]+)(?:,|$)')
_DASH_PROTECTION = {
    "urn:mpeg:dash:mp4protection:2011": "MPEG-4 protection",
    "urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed": "Widevine",
    "urn:uuid:9a04f079-9840-4286-ab92-e65be0885f95": "PlayReady",
}
_INIT_TEMPLATE_PART = re.compile(r"(\$\$|\$RepresentationID\$|\$Bandwidth\$)")
_REPRESENTATION_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}")
_MAX_INIT_URL = 8192
_DASH_ROLE = "urn:mpeg:dash:role:2011"
_DASH_AUDIO_PURPOSE = "urn:tva:metadata:cs:AudioPurposeCS:2007"
_DASH_CHANNELS = "urn:mpeg:dash:23003:3:audio_channel_configuration:2011"
_DASH_AAC_CODECS = {"mp4a.40.2", "mp4a.40.5", "mp4a.40.29"}


class ManifestError(ValueError):
    """A malformed or unsupported manifest."""


class Protection(StrEnum):
    """Encryption or protection signalled by the inspected manifest."""

    CLEAR = "clear"
    PROTECTED = "protected"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Representation:
    kind: str
    codecs: tuple[str, ...]
    width: int | None = None
    height: int | None = None
    bandwidth: int | None = None
    frame_rate: float | None = None
    color_primaries: str | None = None
    transfer: str | None = None
    video_profile: str | None = None
    protection: Protection = Protection.UNKNOWN


@dataclass(frozen=True)
class ManifestReport:
    kind: str
    protection: Protection
    representations: tuple[Representation, ...] = ()
    dynamic: bool | None = None
    protection_methods: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        """Return JSON-compatible metadata without inputs such as URIs or track IDs."""
        return asdict(self)

    def has_clear_uhd_hevc(self) -> bool:
        return (
            self.kind == "dash"
            and self.protection == Protection.CLEAR
            and any(_uhd_hevc(entry) for entry in self.representations)
        )


@dataclass(frozen=True)
class VariantInspection:
    representation: Representation
    media: ManifestReport


@dataclass(frozen=True)
class ManifestInspection:
    manifest: ManifestReport
    variants: tuple[VariantInspection, ...] = ()
    playable_url: str | None = field(default=None, repr=False)
    initialization_url: str | None = field(default=None, repr=False)

    def as_dict(self) -> dict:
        report = self.manifest.as_dict()
        if self.variants:
            report["inspected_variants"] = [asdict(variant) for variant in self.variants]
        return report


@dataclass(frozen=True)
class _HlsVariant:
    representation: Representation
    separate_media: bool
    uri: str = field(repr=False)


def parse_manifest(data: bytes | str) -> ManifestReport:
    """Classify the manifest and report signalled properties, not decoded format."""
    return _parse_manifest(data)[0]


def inspect_manifest(
    data: bytes | str,
    effective_url: str,
    fetch_child: Callable[[str], tuple[bytes, str] | None],
    *,
    max_children: int = 3,
    include_initialization: bool = False,
) -> ManifestInspection:
    """Check bounded HLS variants and return an inspected clear playback target."""
    manifest, variants, initialization_url = _parse_manifest(
        data, initialization_base=effective_url if include_initialization else None
    )
    origin = _origin(effective_url)
    if not origin or manifest.protection == Protection.PROTECTED:
        return ManifestInspection(manifest)
    if manifest.protection == Protection.CLEAR:
        return ManifestInspection(
            manifest, playable_url=effective_url, initialization_url=initialization_url
        )

    candidates = sorted(
        (variant for variant in variants if not variant.separate_media),
        key=lambda variant: (
            variant.representation.height or 0,
            variant.representation.bandwidth or 0,
        ),
        reverse=True,
    )
    checked = []
    requested = {effective_url}
    for variant in candidates:
        if len(requested) - 1 >= max_children:
            break
        try:
            if _unsafe_reference(variant.uri):
                continue
            url = urljoin(effective_url, variant.uri)
        except ValueError:
            continue
        if _origin(url) != origin or url in requested:
            continue
        requested.add(url)
        result = fetch_child(url)
        if result is None:
            continue
        child, child_url = result
        if _origin(child_url) != origin:
            continue
        try:
            media = parse_manifest(child)
        except ManifestError:
            continue
        if media.kind != "hls" or media.dynamic is None:
            continue
        checked.append(VariantInspection(variant.representation, media))
        if media.protection == Protection.CLEAR:
            return ManifestInspection(manifest, tuple(checked), child_url)
    return ManifestInspection(manifest, tuple(checked))


def _unsafe_reference(url: str) -> bool:
    return any(
        character.isspace() or ord(character) < 32 or character in "\\\x7f" for character in url
    )


def _origin(url: str) -> tuple[str, str, int] | None:
    if _unsafe_reference(url):
        return None
    try:
        parts = urlsplit(url)
        if not parts.hostname or parts.username is not None or parts.fragment or parts.port == 0:
            return None
        if parts.scheme == "https":
            return parts.scheme, parts.hostname, parts.port or 443
        if parts.scheme == "http" and parts.hostname in {"127.0.0.1", "::1"}:
            return parts.scheme, parts.hostname, parts.port or 80
    except ValueError:
        pass
    return None


def _parse_manifest(
    data: bytes | str, *, initialization_base: str | None = None
) -> tuple[ManifestReport, tuple[_HlsVariant, ...], str | None]:
    document = _manifest_text(data)
    if document.startswith("<"):
        manifest, initialization_url = _dash(_dash_root(document), initialization_base)
        return manifest, (), initialization_url
    if document.split("\n", 1)[0].rstrip("\r") == "#EXTM3U":
        manifest, variants = _hls(document)
        return manifest, variants, None
    raise ManifestError("Unrecognized manifest format")


def _manifest_text(data: bytes | str) -> str:
    if len(data) > MAX_MANIFEST_BYTES:
        raise ManifestError("Manifest exceeds the size limit")
    try:
        if isinstance(data, str):
            data = data.encode("utf-8")
        if len(data) > MAX_MANIFEST_BYTES:
            raise ManifestError("Manifest exceeds the size limit")
        return data.decode("utf-8-sig").strip()
    except UnicodeError:
        raise ManifestError("Manifest is not valid UTF-8") from None


def _integer(value: str | None) -> int | None:
    if value and re.fullmatch(r"[0-9]{1,12}", value):
        return int(value) or None
    return None


def _rate(value: str | None) -> float | None:
    if not value or not re.fullmatch(r"[0-9]{1,8}(?:[/.][0-9]{1,8})?", value):
        return None
    numerator, separator, denominator = value.partition("/")
    if separator and not int(denominator):
        return None
    return (float(numerator) / (int(denominator) if separator else 1)) or None


def _codecs(value: str) -> tuple[str, ...]:
    codecs = []
    for raw in value.split(","):
        family, dot, suffix = raw.strip().partition(".")
        family = family.lower()
        if family not in _CODEC_TYPES:
            continue
        if dot and _CODEC_SUFFIX.fullmatch(f".{suffix}"):
            codecs.append(f"{family}.{suffix}")
        else:
            codecs.append(family)
    return tuple(codecs)


def _profile(codecs: tuple[str, ...]) -> str | None:
    for codec in codecs:
        if re.fullmatch(r"(?:hvc1|hev1)\.[ABCabc]?2(?:\..+)?", codec):
            return "HEVC Main 10"
        if re.fullmatch(r"(?:hvc1|hev1)\.[ABCabc]?1(?:\..+)?", codec):
            return "HEVC Main"
    return None


def _media_kind(content_type: str, mime: str, codecs: tuple[str, ...]) -> str:
    for candidate in (content_type, mime.partition("/")[0]):
        if candidate in ("video", "audio", "text"):
            return candidate
    for candidate in ("video", "audio", "text"):
        if any(_CODEC_TYPES[codec.partition(".")[0]] == candidate for codec in codecs):
            return candidate
    return "unknown"


def _tag(element: ET.Element) -> str:
    return element.tag.rpartition("}")[2]


def _children(parent: ET.Element, name: str):
    return (child for child in parent if _tag(child) == name)


def _dash_colour(nodes: tuple[ET.Element, ...], descriptor: str, names: dict) -> str | None:
    scheme = _CICP + descriptor
    for node in nodes:
        # DVB may specify an essential fallback transfer and a supplemental
        # preferred transfer (for example BT.2020 OETF and HLG, respectively).
        for tag in ("SupplementalProperty", "EssentialProperty"):
            for child in _children(node, tag):
                if child.get("schemeIdUri", "").lower() == scheme:
                    return names.get(child.get("value"))
    return None


def _uhd_hevc(entry: Representation) -> bool:
    return (
        entry.kind == "video"
        and (entry.height or 0) >= 2160
        and any(codec.startswith(("hev1.", "hvc1.")) for codec in entry.codecs)
    )


def _initialization_template(nodes: tuple[ET.Element, ...]) -> str | None:
    if any(
        next(_children(node, name), None) is not None
        for node in nodes
        for name in ("SegmentList", "SegmentBase")
    ):
        return None
    for node in nodes:
        template = next(_children(node, "SegmentTemplate"), None)
        if template is not None and (pattern := template.get("initialization")):
            return pattern
    return None


def _dash_initialization(
    effective_url: str, entry: Representation, nodes: tuple[ET.Element, ...]
) -> str | None:
    origin = _origin(effective_url)
    pattern = _initialization_template(nodes)
    if origin is None or not pattern or len(pattern) > _MAX_INIT_URL:
        return None

    parts = _INIT_TEMPLATE_PART.split(pattern)
    if any("$" in literal for literal in parts[::2]):
        return None
    rep_id = nodes[0].get("id", "")
    replacements = {
        "$RepresentationID$": rep_id if _REPRESENTATION_ID.fullmatch(rep_id) else "",
        "$Bandwidth$": str(entry.bandwidth or ""),
        "$$": "$",
    }
    for index in range(1, len(parts), 2):
        parts[index] = replacements[parts[index]]
        if not parts[index]:
            return None

    base = effective_url
    references = []
    for node in reversed(nodes):
        if "{http://www.w3.org/XML/1998/namespace}base" in node.attrib:
            return None
        child = next(_children(node, "BaseURL"), None)
        if child is not None and child.text:
            references.append(child.text.strip())
    references.append("".join(parts))

    for reference in references:
        if not reference or len(reference) > _MAX_INIT_URL or _unsafe_reference(reference):
            return None
        try:
            base = urljoin(base, reference)
        except ValueError:
            return None
        if len(base) > _MAX_INIT_URL or _origin(base) != origin:
            return None
    return base if urlsplit(base).path != urlsplit(effective_url).path else None


def _dash_root(document: str) -> ET.Element:
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", document, flags=re.IGNORECASE):
        raise ManifestError("DASH manifest contains an unsupported XML declaration")
    try:
        root = ET.fromstring(document)
    except ET.ParseError:
        raise ManifestError("Malformed DASH manifest") from None
    if _tag(root) != "MPD":
        raise ManifestError("XML document is not a DASH manifest")
    return root


def dash_audio_labels(data: bytes | str) -> dict[str, str]:
    """Read explicit playback labels indexed by unique DASH track IDs."""
    return _dash_audio_labels(_dash_root(_manifest_text(data)))


def inspect_dash_playback(data: bytes | str) -> tuple[ManifestReport | None, dict[str, str]]:
    """Read safe diagnostics and track labels from the MPD being played."""
    root = _dash_root(_manifest_text(data))
    labels = _dash_audio_labels(root)
    try:
        report, _ = _dash(root, None)
    except ManifestError:
        report = None
    return report, labels


def _dash_audio_labels(root: ET.Element) -> dict[str, str]:
    periods = tuple(_children(root, "Period"))
    if len(periods) != 1:
        return {}

    def track_id(node):
        raw = node.get("id", "")
        if not re.fullmatch(r"[0-9]{1,10}", raw):
            return None
        identifier = int(raw)
        return str(identifier) if 0 < identifier < 2**31 else None

    adaptations = []
    for node in _children(periods[0], "AdaptationSet"):
        identifier = track_id(node) or next(
            (value for child in _children(node, "ContentComponent") if (value := track_id(child))),
            None,
        )
        if identifier is not None:
            adaptations.append((identifier, node))

    counts = Counter(identifier for identifier, _ in adaptations)
    labels = {}
    for identifier, node in adaptations:
        if counts[identifier] != 1:
            continue
        representations = [node.attrib | rep.attrib for rep in _children(node, "Representation")]
        # dashdemux2 takes the track ID from the manifest for recognized codecs.
        # A track discovered later in a media container can have an unrelated ID.
        if not representations or any(
            rep.get("codecs") not in _DASH_AAC_CODECS
            or _media_kind(rep.get("contentType", ""), rep.get("mimeType", ""), ("mp4a",))
            != "audio"
            for rep in representations
        ):
            continue
        descriptors = {
            (_tag(child), child.get("schemeIdUri"), child.get("value")) for child in node
        }
        stereo = ("AudioChannelConfiguration", _DASH_CHANNELS, "2") in descriptors
        if ("Accessibility", _DASH_AUDIO_PURPOSE, "1") in descriptors or (
            "Role",
            _DASH_ROLE,
            "description",
        ) in descriptors:
            labels[identifier] = "Audio Description Stereo" if stereo else "Audio Description"
        elif ("Role", _DASH_ROLE, "main") in descriptors:
            labels[identifier] = "Main Stereo" if stereo else "Main Audio"
    return labels


def _dash(root: ET.Element, initialization_base: str | None) -> tuple[ManifestReport, str | None]:
    representations = []
    best = None
    for period in _children(root, "Period"):
        for adaptation in _children(period, "AdaptationSet"):
            for rep in _children(adaptation, "Representation"):
                nodes = (rep, adaptation, period, root)
                attributes = adaptation.attrib | rep.attrib
                codecs = _codecs(attributes.get("codecs", ""))
                kind = _media_kind(
                    attributes.get("contentType", ""), attributes.get("mimeType", ""), codecs
                )
                protection = (
                    Protection.PROTECTED
                    if any(
                        next(_children(node, "ContentProtection"), None) is not None
                        for node in nodes
                    )
                    else Protection.CLEAR
                )
                entry = Representation(
                    kind,
                    codecs,
                    width=_integer(attributes.get("width")),
                    height=_integer(attributes.get("height")),
                    bandwidth=_integer(attributes.get("bandwidth")),
                    frame_rate=_rate(attributes.get("frameRate")),
                    color_primaries=_dash_colour(nodes, "colourprimaries", _PRIMARIES),
                    transfer=_dash_colour(nodes, "transfercharacteristics", _TRANSFER),
                    video_profile=_profile(codecs),
                    protection=protection,
                )
                representations.append(entry)
                if initialization_base and _uhd_hevc(entry):
                    rank = (entry.height or 0, entry.width or 0, entry.bandwidth or 0)
                    if best is None or rank > best[0]:
                        best = rank, entry, nodes
    if not representations:
        raise ManifestError("DASH manifest contains no representations")
    methods = {
        _DASH_PROTECTION.get(element.get("schemeIdUri", "").lower(), "DASH ContentProtection")
        for element in root.iter()
        if _tag(element) == "ContentProtection"
    }
    report = ManifestReport(
        "dash",
        Protection.PROTECTED if methods else Protection.CLEAR,
        tuple(representations),
        dynamic=root.get("type") == "dynamic",
        protection_methods=tuple(sorted(methods)),
    )
    initialization_url = None
    if initialization_base and best and not methods and root.get("type", "static") == "static":
        _, entry, nodes = best
        initialization_url = _dash_initialization(initialization_base, entry, nodes)
    return report, initialization_url


def _hls_attributes(raw: str) -> dict[str, str]:
    attributes = {}
    offset = 0
    while offset < len(raw):
        match = _HLS_ATTRIBUTE.match(raw, offset)
        if match is None:
            raise ManifestError("Malformed HLS attribute list")
        key, value = match.groups()
        if key in attributes:
            raise ManifestError("Duplicate HLS attribute")
        attributes[key] = value.strip('"')
        offset = match.end()
    return attributes


def _hls_variant(values: dict[str, str]) -> Representation:
    dimensions = values.get("RESOLUTION", "").split("x", 1)
    width, height = map(_integer, dimensions) if len(dimensions) == 2 else (None, None)
    codecs = _codecs(values.get("CODECS", ""))
    return Representation(
        _media_kind("video" if height else "", "", codecs),
        codecs,
        width=width,
        height=height,
        bandwidth=_integer(values.get("BANDWIDTH")),
        frame_rate=_rate(values.get("FRAME-RATE")),
        transfer={"HLG": "HLG", "PQ": "PQ", "SDR": "SDR"}.get(values.get("VIDEO-RANGE")),
        video_profile=_profile(codecs),
    )


def _hls(document: str) -> tuple[ManifestReport, tuple[_HlsVariant, ...]]:
    master = False
    media = False
    ended = False
    methods = set()
    variants = []
    pending_variant = None
    for line in document.splitlines()[1:]:
        if pending_variant is not None:
            if not line or line.startswith("#"):
                raise ManifestError("HLS variant is missing its playlist URI")
            variants.append(
                _HlsVariant(
                    _hls_variant(pending_variant),
                    "AUDIO" in pending_variant or "VIDEO" in pending_variant,
                    line,
                )
            )
            pending_variant = None
            continue
        tag, _, attributes = line.partition(":")
        if tag == "#EXT-X-STREAM-INF":
            master = True
            pending_variant = _hls_attributes(attributes)
        elif tag in ("#EXT-X-I-FRAME-STREAM-INF", "#EXT-X-MEDIA"):
            master = True
        elif tag in ("#EXT-X-KEY", "#EXT-X-SESSION-KEY"):
            values = _hls_attributes(attributes)
            method = values.get("METHOD")
            if not method or (tag == "#EXT-X-SESSION-KEY" and method == "NONE"):
                raise ManifestError("Invalid HLS protection tag")
            if method != "NONE":
                methods.add(
                    method
                    if method in ("AES-128", "SAMPLE-AES", "SAMPLE-AES-CTR")
                    else "Other HLS encryption"
                )
                if values.get("KEYFORMAT") == "com.apple.streamingkeydelivery":
                    methods.add("FairPlay Streaming")
            if tag == "#EXT-X-SESSION-KEY":
                master = True
            else:
                media = True
        elif tag in ("#EXTINF", "#EXT-X-PART", "#EXT-X-TARGETDURATION"):
            media = True
        elif tag == "#EXT-X-ENDLIST":
            ended = True

    if pending_variant is not None:
        raise ManifestError("HLS variant is missing its playlist URI")
    if master == media:
        raise ManifestError("HLS playlist does not describe a single playlist type")
    protection = Protection.UNKNOWN if master else Protection.CLEAR
    if methods:
        protection = Protection.PROTECTED
    return ManifestReport(
        "hls",
        protection,
        tuple(variant.representation for variant in variants),
        dynamic=None if master else not ended,
        protection_methods=tuple(sorted(methods)),
    ), tuple(variants)
