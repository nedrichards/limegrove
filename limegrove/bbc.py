"""BBC catalogue and standard media-selector integration, independent of GTK."""

import json
import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from html.parser import HTMLParser
from typing import Protocol
from urllib.parse import urlencode, urljoin, urlsplit

from .bbc_http import BBCError, BBCTransport, safe_url
from .manifests import ManifestError, parse_manifest
from .subtitles import MAX_CAPTION_BYTES
from .uhd_identity import configured_selector

CATALOGUE = "https://ibl.api.bbc.co.uk/ibl/v1"
SELECTOR = "https://open.live.bbc.co.uk/mediaselector/6/select/version/2.0"
EVENT_SELECTOR = "https://open.live.bbc.co.uk/mediaselector/6/select/version/3.0"
WEBSITE = "https://www.bbc.co.uk"
SCHEDULES = "https://ess.api.bbci.co.uk/schedules"
RED_BUTTON = "red_button_one"
UHD_LIST = "/iplayer/help/questions/programme-availability/uhd-content/"
BBC_HOSTS = {"bbc.co.uk", "www.bbc.co.uk", "bbc.com", "www.bbc.com"}
ARTWORK_HOSTS = {"ichef.bbci.co.uk"}
PID = re.compile("[a-z0-9]{8}")
KEY = re.compile("[a-z0-9][a-z0-9_-]{0,63}")
URL_PID = re.compile(r"/(?:iplayer/(episode|episodes)|programmes)/([a-z0-9]{8})(?:/|$)")
_LINK = re.compile(
    r"//|\b(?:https?|www)(?:[.:/]|$)|\b[a-z][a-z0-9+.-]*:\S|"
    r"\b(?:localhost|[\w-]+\.[a-z]{2,}|\d+(?:\.\d+){3})(?:[/:?#]|$)",
    re.I,
)
EPISODE_NUMBER = re.compile(r"(?:Episode (\d+)\b|(\d+)\.)", re.I)
RESERVED_SERIES = re.compile(r"(?:Series|Season) \d+|\d{4}", re.I)
STANDARD_VERSION_KINDS = {"editorial", "original", "technical-replacement"}
_ENVIRONMENT_IDENTITY = object()


def _artwork_url_allowed(url: str) -> bool:
    return safe_url(url) and urlsplit(url).hostname in ARTWORK_HOSTS


def _programme_ref(value: str) -> tuple[str, str]:
    value = value.strip()
    if PID.fullmatch(value):
        return value, "unknown"
    try:
        parts = urlsplit(value)
        match = URL_PID.match(parts.path)
        if (
            match
            and parts.scheme in {"http", "https"}
            and parts.hostname in BBC_HOSTS
            and parts.netloc.lower() == parts.hostname
        ):
            kinds = {"episodes": "programme", "episode": "episode", None: "unknown"}
            return match[2], kinds[match[1]]
    except ValueError:
        pass
    raise BBCError("Enter an eight-character BBC PID or a BBC programme URL.")


def parse_pid(value: str) -> str:
    return _programme_ref(value)[0]


def search_reference(query: str) -> str | None:
    """Return a minimal programme reference or None for an ordinary title."""
    if PID.fullmatch(query):
        return query
    if not _LINK.search(query):
        return None
    try:
        pid, kind = _programme_ref(query)
    except BBCError:
        raise BBCError(
            "Enter a programme title or a BBC iPlayer programme or episode link."
        ) from None
    # Keep explicit links distinct from ambiguous eight-character titles.
    path = {"episode": "iplayer/episode", "programme": "iplayer/episodes", "unknown": "programmes"}
    return f"{WEBSITE}/{path[kind]}/{pid}"


@dataclass(frozen=True)
class SkipSegment:
    start: float
    end: float
    kind: str


@dataclass(frozen=True, slots=True)
class Version:
    pid: str
    kind: str
    hd: bool = False
    uhd: bool = False
    hdr: bool = False
    available_from: str = ""
    available_until: str = ""
    duration: str = ""
    skip_segments: tuple[SkipSegment, ...] = ()


@dataclass(frozen=True, slots=True)
class Programme:
    pid: str
    title: str
    synopsis: str = ""
    image_url: str = field(default="", repr=False)
    subtitle: str = ""
    available_until: str = ""
    versions: tuple[Version, ...] = ()
    kind: str = "episode"
    uhd: bool = False
    series_id: str = ""
    series_title: str = ""
    parent_pid: str = ""
    duration: str = ""
    requires_sign_in: bool = False
    requires_tv_licence: bool = False
    position: int = 0
    released_at: str = ""


@dataclass(frozen=True)
class Category:
    id: str
    title: str


@dataclass(frozen=True)
class LiveChannel:
    id: str
    title: str
    event: str = ""
    ends_at: datetime | None = None


@dataclass(frozen=True)
class Stream:
    url: str = field(repr=False)
    format: str
    bitrate: int = 0
    width: int = 0
    height: int = 0
    encoding: str = ""
    expires: str = ""
    version_pid: str = ""
    priority: int = 0
    skip_segments: tuple[SkipSegment, ...] = ()

    def is_expired(self, *, now: datetime | None = None) -> bool:
        deadline = _instant(self.expires)
        return deadline is not None and deadline <= (now or datetime.now(UTC))


class UHDFallback(StrEnum):
    NO_IDENTITY = "identity-unavailable"
    SELECTOR_UNAVAILABLE = "selector-unavailable"
    NO_DASH_CANDIDATE = "no-uhd-dash-candidate"
    MANIFEST_UNVERIFIED = "uhd-manifest-unverified"
    PLAYBACK_FAILED = "uhd-playback-failed"


@dataclass(frozen=True)
class Playback:
    versions: tuple[Version, ...]
    streams: tuple[Stream, ...]
    subtitles: tuple[str, ...] = field(default=(), repr=False)
    selector: str = "standard"
    uhd_fallback: UHDFallback | None = None


class Transport(Protocol):
    allow_loopback: bool

    def get(self, url: str, *, limit: int = ..., same_origin: bool = ...) -> bytes: ...

    def get_with_url(
        self, url: str, *, limit: int = ..., follow_redirects: bool = ..., same_origin: bool = ...
    ) -> tuple[bytes, str]: ...


def _dictionary(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _items(value: object) -> list[dict]:
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise BBCError("Unexpected BBC service response.")
    return value


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _integer(value: object) -> int:
    if type(value) is int:
        return max(0, value)
    if isinstance(value, str) and len(value) < 12 and value.isascii() and value.isdecimal():
        return int(value)
    return 0


def _instant(value: str) -> datetime | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def _current(start: str, end: str, now: datetime) -> bool:
    starts, ends = _instant(start), _instant(end)
    return (not start or (starts is not None and starts <= now)) and (
        not end or (ends is not None and now < ends)
    )


def _json(data: bytes) -> dict:
    try:
        parsed = json.loads(data)
    except ValueError, RecursionError:
        raise BBCError("The BBC service returned malformed JSON.") from None
    if not isinstance(parsed, dict):
        raise BBCError("Unexpected BBC service response.")
    return parsed


def _parse_skip_segments(values: object) -> tuple[SkipSegment, ...]:
    if not isinstance(values, list):
        return ()
    segments = []
    for value in values:
        interaction = _dictionary(value)
        kind = _text(interaction.get("subtype"))
        if interaction.get("type") != "skip" or kind not in {"intro", "recap"}:
            continue
        points = _dictionary(interaction.get("interaction_points"))
        start, end = points.get("show_from"), points.get("skip_to")
        if type(start) not in (int, float) or type(end) not in (int, float):
            continue
        try:
            start, end = float(start), float(end)
        except OverflowError:
            continue
        if 0 <= start < end and math.isfinite(end):
            segments.append(SkipSegment(start, end, kind))
    return tuple(sorted(segments, key=lambda segment: segment.start))


def _parse_versions(values: object, now: datetime) -> tuple[Version, ...]:
    versions = []
    for item in _items(values if values is not None else []):
        pid = _text(item.get("id"))
        if not PID.fullmatch(pid):
            continue
        availability = _dictionary(item.get("availability"))
        start, end = _text(availability.get("start")), _text(availability.get("end"))
        if not _current(start, end, now):
            continue
        versions.append(
            Version(
                pid=pid,
                kind=_text(item.get("kind")) or "other",
                hd=item.get("hd") is True,
                uhd=item.get("uhd") is True,
                hdr=item.get("hdr") is True,
                available_from=start,
                available_until=end,
                duration=_text(_dictionary(item.get("duration")).get("text")),
                skip_segments=_parse_skip_segments(item.get("interactions")),
            )
        )
    return tuple(dict.fromkeys(versions))


def _programme(item: dict, now: datetime) -> Programme | None:
    pid, title = _text(item.get("id")), _text(item.get("title"))
    state = item.get("status", "available")
    if not PID.fullmatch(pid) or not title or state != "available" or item.get("live") is True:
        return None

    kind = "programme" if _text(item.get("type")).startswith("programme") else "episode"
    versions = _parse_versions(item.get("versions"), now)
    synopsis = _dictionary(item.get("synopses"))
    images = _dictionary(item.get("images"))
    image_url = _text(images.get("standard")).replace("{recipe}", "832x468")
    subtitle = _text(item.get("subtitle"))
    series_title = subtitle.partition(":")[0]
    series_id = _text(item.get("slice_id"))
    if not RESERVED_SERIES.fullmatch(series_title):
        series_title = "Extras" if series_id.endswith("-extras") else ""
    parent_pid = _text(item.get("tleo_id"))
    if not PID.fullmatch(parent_pid) or parent_pid == pid:
        parent_pid = ""
    end = max((v.available_until for v in versions), default="")

    return Programme(
        pid=pid,
        title=title,
        subtitle=subtitle,
        synopsis=_text(synopsis.get("large") or synopsis.get("medium") or synopsis.get("small")),
        image_url=image_url if safe_url(image_url) else "",
        available_until=end,
        versions=versions,
        kind=kind,
        uhd=any(v.uhd for v in versions),
        series_id=series_id,
        series_title=series_title,
        parent_pid=parent_pid,
        duration=versions[0].duration if versions else "",
        requires_sign_in=item.get("requires_sign_in") is True,
        requires_tv_licence=item.get("requires_tv_licence") is True,
        position=_integer(item.get("numeric_tleo_position") or item.get("parent_position")),
        released_at=_text(item.get("release_date_time")),
    )


def _ordered(episodes: list[Programme]) -> tuple[Programme, ...]:
    def sort_key(episode: Programme):
        series, separator, title = episode.subtitle.partition(":")
        series_number = re.search(r"\d+", episode.series_title)
        match = EPISODE_NUMBER.match(
            title.strip() if separator and series == episode.series_title else episode.subtitle
        )
        return (
            episode.series_title == "Extras",
            int(series_number[0]) if series_number else 0,
            int(match[1] or match[2]) if match else episode.position or 999999,
            episode.released_at,
        )

    return tuple(sorted(episodes, key=sort_key))


def _version_order(version: Version):
    editorial = {"editorial": 0, "original": 0, "technical-replacement": 1}
    return editorial.get(version.kind, 2), not version.uhd, not version.hd


class _UHDLinks(HTMLParser):
    """Read BBC programme links from the published UHD help article."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._link = ""
        self._label: list[str] = []
        self.programmes: dict[str, Programme] = {}

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._link = dict(attrs).get("href") or ""
            self._label = []

    def handle_data(self, data):
        if self._link:
            self._label.append(data)

    def handle_endtag(self, tag):
        if tag != "a" or not self._link:
            return
        link, self._link = self._link, ""
        title = " ".join("".join(self._label).split())
        try:
            pid, kind = _programme_ref(urljoin(WEBSITE, link))
        except BBCError, ValueError:
            return
        if title and pid not in self.programmes:
            self.programmes[pid] = Programme(pid, title, kind=kind, uhd=True)


def _state(payload: bytes) -> dict:
    html = payload.decode("utf-8", errors="replace")
    marker = re.search(r"window\.__IPLAYER_REDUX_STATE__\s*=\s*", html)
    if not marker:
        raise BBCError("The BBC page did not include programme data.")
    try:
        state, _ = json.JSONDecoder().raw_decode(html[marker.end() :])
    except ValueError, RecursionError:
        raise BBCError("The BBC page returned malformed programme data.") from None
    if not isinstance(state, dict):
        raise BBCError("The BBC page did not include programme data.")
    return state


def _web_programme(entry: dict, now: datetime) -> Programme | None:
    if episode := _dictionary(entry.get("episode")):
        title = _dictionary(episode.get("title"))
        subtitle = _dictionary(episode.get("subtitle"))
        images = _dictionary(episode.get("image"))
        tleo = _dictionary(episode.get("tleo"))
        summary = {
            "id": episode.get("id"),
            "title": title.get("default") or title.get("editorial"),
            "subtitle": subtitle.get("default"),
            "images": {"standard": images.get("default")},
            "synopses": episode.get("synopsis"),
            "live": episode.get("live"),
            "tleo_id": tleo.get("id"),
        }
        programme = _programme(summary, now)
        availabilities = [
            _dictionary(version.get("availability"))
            for version in _items(episode.get("versions") or [])
        ]
        if programme is not None and availabilities:
            ends = [
                _text(item.get("end"))
                for item in availabilities
                if _current(_text(item.get("start")), _text(item.get("end")), now)
            ]
            if not ends:
                return None
            return replace(programme, available_until=max(ends))
        return programme
    props = _dictionary(entry.get("props")) or entry
    try:
        pid, kind = _programme_ref(urljoin(WEBSITE, _text(props.get("href"))))
    except BBCError, ValueError:
        return None
    return _programme(
        {
            "id": pid,
            "type": kind,
            "title": props.get("title"),
            "images": {"standard": props.get("imageTemplate")},
            "synopses": {"small": props.get("synopsis")},
            "subtitle": props.get("subtitle"),
        },
        now,
    )


def _selector(data: bytes) -> list[dict]:
    if data.lstrip().startswith(b"<"):
        if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
            raise BBCError("Unexpected declarations in the BBC selector response.")
        try:
            root = ET.fromstring(data)
        except ET.ParseError:
            raise BBCError("The BBC media selector returned malformed XML.") from None
        for tag in root:
            if tag.tag.rsplit("}", 1)[-1] == "error":
                _selector_rejection(tag.get("id"))
        if root.tag.rsplit("}", 1)[-1] != "mediaSelection":
            raise BBCError("Unexpected BBC media selector response.")
        return [
            dict(media.attrib, connection=[connection.attrib for connection in media])
            for media in root
            if media.tag.rsplit("}", 1)[-1] == "media"
        ]

    body = _json(data)
    if "result" in body:
        _selector_rejection(body["result"])
    return _items(body.get("media"))


def _selector_rejection(reason: object):
    if reason in ("geolocation", "notuk", "unauthorized", "forbidden"):
        raise BBCError("The BBC media selector denied access to this stream.", status=403)
    if reason in ("notavailable", "notfound", "no_media", "selectionunavailable"):
        raise BBCError("The BBC media selector has no stream for this version.", unavailable=True)
    raise BBCError("The BBC media selector could not resolve this stream.")


class BBCClient:
    def __init__(
        self,
        *,
        transport: Transport | None = None,
        catalogue: str = CATALOGUE,
        selector: str = SELECTOR,
        event_selector: str = EVENT_SELECTOR,
        website: str = WEBSITE,
        uhd_selector=_ENVIRONMENT_IDENTITY,
    ):
        self._http = transport if transport is not None else BBCTransport()
        self._catalogue = catalogue.rstrip("/")
        self._selector = selector.rstrip("/")
        self._event_selector = event_selector.rstrip("/")
        self._website = website.rstrip("/")
        self._uhd_selector = (
            configured_selector() if uhd_selector is _ENVIRONMENT_IDENTITY else uhd_selector
        )
        self._imported_uhd_selector = None

    @property
    def uhd_identity_configured(self) -> bool:
        return self._uhd_selector is not None or self._imported_uhd_selector is not None

    def set_imported_uhd_selector(self, selector) -> None:
        self._imported_uhd_selector = selector

    def _get_json(self, path: str, **params) -> dict:
        query = f"?{urlencode(params)}" if params else ""
        return _json(self._http.get(f"{self._catalogue}/{path}{query}"))

    def _entries(self, items: list[dict]) -> tuple[Programme, ...]:
        now = datetime.now(UTC)
        programmes: dict[str, Programme] = {}
        for item in items:
            if entry := _programme(item, now):
                programmes.setdefault(entry.pid, entry)
        return tuple(programmes.values())

    def _website_state(self, path: str) -> dict:
        return _state(self._http.get(self._website + path, limit=8 * 1024 * 1024))

    def featured(self) -> tuple[Programme, ...]:
        state = self._website_state("/iplayer")
        now = datetime.now(UTC)
        programmes: dict[str, Programme] = {}
        for bundle in _items(state.get("bundles")):
            for item in _items(bundle.get("entities") or []):
                if entry := _web_programme(item, now):
                    programmes.setdefault(entry.pid, entry)
        return tuple(programmes.values())

    def search(self, query: str) -> tuple[Programme, ...]:
        query = query.strip()
        if not query:
            return ()
        if len(query) > 200:
            raise BBCError("Search terms must be 200 characters or fewer.")
        if _LINK.search(query):
            raise BBCError("Enter a programme title.")
        response = self._get_json("new-search", q=query, size=30, sort="relevance", start=0)
        return self._entries(_items(_dictionary(response.get("new_search")).get("results")))

    def categories(self) -> tuple[Category, ...]:
        response = self._get_json("categories")
        return tuple(
            Category(item["id"], item["title"])
            for item in _items(response.get("categories"))
            if item.get("kind") == "genre"
            and KEY.fullmatch(_text(item.get("id")))
            and _text(item.get("title"))
        )

    def category(self, category_id: str, page: int = 1) -> tuple[Programme, ...]:
        return self.category_page(category_id, page)[0]

    def category_page(
        self, category_id: str, page: int = 1
    ) -> tuple[tuple[Programme, ...], int | None]:
        if not KEY.fullmatch(category_id) or type(page) is not int or page < 1:
            raise BBCError("Invalid BBC category or page number.")
        response = self._get_json(f"categories/{category_id}/programmes", page=page, per_page=30)
        category = _dictionary(response.get("category_programmes"))
        count, per_page = category.get("count"), category.get("per_page")
        if (
            category.get("page") != page
            or type(count) is not int
            or count < 0
            or type(per_page) is not int
            or not 0 < per_page <= 30
        ):
            raise BBCError("The BBC returned invalid category pagination.")
        next_page = page + 1 if page * per_page < count else None
        return self._entries(_items(category.get("elements"))), next_page

    def collections(self) -> tuple[Category, ...]:
        state = self._website_state("/iplayer")
        categories = {}
        for bundle in _items(state.get("bundles")):
            journey = _dictionary(bundle.get("journey"))
            group_id = _text(journey.get("id"))
            title = _text(_dictionary(bundle.get("title")).get("default"))
            if journey.get("type") == "group" and KEY.fullmatch(group_id) and title:
                categories[group_id] = Category(group_id, title)
        return tuple(categories.values())

    def collection(self, collection_id: str) -> tuple[Programme, ...]:
        if not KEY.fullmatch(collection_id):
            raise BBCError("Invalid BBC collection.")
        state = self._website_state(f"/iplayer/group/{collection_id}")
        return self._entries(_items(_dictionary(state.get("entities")).get("elements")))

    def uhd(self) -> tuple[Programme, ...]:
        parser = _UHDLinks()
        parser.feed(self._http.get(self._website + UHD_LIST).decode("utf-8", errors="replace"))
        parser.close()
        if not parser.programmes:
            raise BBCError("The BBC UHD listing did not include any programme links.")
        return tuple(parser.programmes.values())

    def _episode(self, pid: str) -> Programme:
        response = self._get_json(f"episodes/{pid}")
        for episode in self._entries(_items(response.get("episodes"))):
            if episode.pid == pid:
                return episode
        raise BBCError("This BBC episode is unavailable.", unavailable=True)

    def _episode_page(self, pid: str, page: int, *, per_page: int = 200) -> dict:
        response = self._get_json(f"programmes/{pid}/episodes", page=page, per_page=per_page)
        result = _dictionary(response.get("programme_episodes"))
        if not result:
            raise BBCError("Unexpected BBC episode listing.")
        per_page = result.get("per_page")
        if result.get("page") != page or type(per_page) is not int or not 0 < per_page <= 200:
            raise BBCError("Unexpected BBC episode page number.")
        return result

    def programme(self, pid: str) -> Programme:
        pid, kind = _programme_ref(pid)
        if kind != "programme":
            try:
                return self._episode(pid)
            except BBCError as error:
                if kind == "episode" or not error.unavailable:
                    raise
        try:
            info = self._episode_page(pid, 1)
        except BBCError as error:
            if kind == "programme" and error.unavailable:
                return self._episode(pid)
            raise
        if kind == "programme" and info.get("programme") is None and info.get("count") == 0:
            return self._episode(pid)
        programme = _programme(_dictionary(info.get("programme")), datetime.now(UTC))
        if programme is None or programme.pid != pid:
            raise BBCError("This BBC programme is unavailable.", unavailable=True)
        return programme

    def episodes(self, pid: str, *, on_partial=None, cancelled=None) -> tuple[Programme, ...]:
        """Collect playable episodes, optionally publishing progress for a detail page."""
        episodes = []
        try:
            for batch in self._episode_batches(pid, cancelled):
                if batch and not episodes and on_partial is not None:
                    on_partial(_ordered(list(batch)))
                episodes.extend(batch)
        except BBCError:
            if episodes and on_partial is not None:
                on_partial(_ordered(episodes))
            raise
        return _ordered(episodes)

    def _episode_batches(self, pid: str, cancelled):
        pid = parse_pid(pid)
        playable: set[str] = set()
        seen: set[str] = set()
        for page in range(1, 201):
            if cancelled is not None and cancelled():
                return
            try:
                result = self._episode_page(pid, page)
            except BBCError as error:
                if page == 1 and error.unavailable:
                    episode = self._episode(pid)
                    if episode.versions:
                        yield (episode,)
                    return
                raise
            items = _items(result.get("elements"))
            count = result.get("count")
            if type(count) is not int or count < 0:
                raise BBCError("Unexpected BBC episode count.")
            if page == 1 and count == 0 and result.get("programme") is None:
                episode = self._episode(pid)
                if episode.versions:
                    yield (episode,)
                return
            batch = tuple(
                entry
                for entry in self._entries(items)
                if entry.versions and entry.pid not in playable
            )
            playable.update(entry.pid for entry in batch)
            yield batch
            if page * result["per_page"] >= count:
                return
            new_ids = {_text(item.get("id")) for item in items} - seen - {""}
            if not new_ids:
                raise BBCError("The BBC episode listing stopped before its final page.")
            seen.update(new_ids)
        raise BBCError("The BBC episode listing exceeded the page limit.")

    def live_channels(self) -> tuple[LiveChannel, ...]:
        response = self._get_json("channels")
        return tuple(
            LiveChannel(item["id"], item["title"])
            for item in _items(response.get("channels"))
            if item.get("has_schedule") is True
            and KEY.fullmatch(_text(item.get("id")))
            and _text(item.get("title"))
        )

    def live_specials(self) -> tuple[LiveChannel, ...]:
        """Expose scheduled Red Button programming without scanning event stream IDs."""
        schedule = _json(self._http.get(f"{SCHEDULES}?{urlencode({'serviceId': RED_BUTTON})}"))
        service = _dictionary(schedule.get("service"))
        title = _text(service.get("name"))
        if not title:
            return ()
        now = datetime.now(UTC)
        for item in _items(schedule.get("items")):
            schedule_time = _dictionary(item.get("published_time"))
            start, end = (_text(schedule_time.get(key)) for key in ("start", "end"))
            if start and end and _current(start, end, now):
                event = _text(_dictionary(item.get("episode")).get("title"))
                return (LiveChannel(RED_BUTTON, title, event, _instant(end)),)
        return ()

    def resolve(self, pid: str, *, version_pid: str | None = None) -> Playback:
        return self._resolve_episode(pid, version_pid)

    def resolve_after_uhd_failure(self, pid: str, *, version_pid: str) -> Playback:
        return self._resolve_episode(pid, version_pid, uhd_fallback=UHDFallback.PLAYBACK_FAILED)

    def _resolve_episode(
        self, pid: str, version_pid: str | None, *, uhd_fallback: UHDFallback | None = None
    ) -> Playback:
        uhd_selector = self._imported_uhd_selector or self._uhd_selector
        programme = self._episode(parse_pid(pid))
        versions = tuple(sorted(programme.versions, key=_version_order))
        eligible = versions
        if version_pid is not None:
            eligible = tuple(version for version in versions if version.pid == version_pid)
        if not eligible:
            raise BBCError("This BBC episode has no currently available version.", unavailable=True)
        # Try the standard editorial alternatives without changing accessibility tracks.
        primary_kind = eligible[0].kind
        fallback_kinds = (
            STANDARD_VERSION_KINDS if primary_kind in STANDARD_VERSION_KINDS else {primary_kind}
        )
        eligible = tuple(version for version in eligible if version.kind in fallback_kinds)

        def playback(version, streams, subtitles, *, selector="standard", fallback=None):
            if version.skip_segments:
                streams = tuple(
                    replace(stream, skip_segments=version.skip_segments) for stream in streams
                )
            return Playback(versions, streams, subtitles, selector=selector, uhd_fallback=fallback)

        # A UHD technical replacement can coexist with a playable editorial HD version.
        # Check compatible UHD versions before falling back to the standard selector.
        checked_uhd_versions = set()
        for version in eligible if uhd_fallback is None else ():
            if not version.uhd or version.pid in checked_uhd_versions:
                continue
            if uhd_selector is None:
                uhd_fallback = UHDFallback.NO_IDENTITY
                break
            checked_uhd_versions.add(version.pid)
            streams, subtitles, reason = self._resolve_uhd(version.pid, uhd_selector)
            if streams:
                return playback(version, streams, subtitles, selector="authenticated-uhd")
            uhd_fallback = uhd_fallback or reason

        for version in eligible:
            try:
                streams, subtitles = self._resolve_selector(version.pid, live=False)
            except BBCError as error:
                if not error.unavailable:
                    raise
            else:
                return playback(version, streams, subtitles, fallback=uhd_fallback)
        raise BBCError("No stream is available for this episode version.", unavailable=True)

    def _resolve_uhd(self, vpid: str, select):
        try:
            media = _selector(select(vpid))
        except BBCError as error:
            if error.unavailable:
                return (), (), UHDFallback.SELECTOR_UNAVAILABLE
            raise
        streams, subtitles = self._connections(media, vpid, live=False)
        candidates = [
            stream for stream in streams if stream.format == "dash" and stream.height >= 2160
        ]
        if not candidates:
            return (), (), UHDFallback.NO_DASH_CANDIDATE
        verified = []
        for stream in candidates[:3]:
            try:
                report = parse_manifest(self.fetch_manifest(stream))
            except ManifestError:
                continue
            except BBCError as error:
                if error.status in {401, 403}:
                    raise
                continue
            if report.has_clear_uhd_hevc():
                verified.append(stream)
        return tuple(verified), subtitles, None if verified else UHDFallback.MANIFEST_UNVERIFIED

    def resolve_live(self, channel_id: str) -> Playback:
        if not KEY.fullmatch(channel_id):
            raise BBCError("Invalid BBC live channel.")
        if channel_id == RED_BUTTON:
            url = (
                f"{self._event_selector}/mediaset/iptv-native-hd"
                f"/cvid/urn:bbc:pips:pid:{channel_id}/format/json/cors/1"
            )
            try:
                media = _selector(self._http.get(url))
            except BBCError as error:
                if not error.unavailable:
                    raise
            else:
                streams, subtitles = self._connections(media, channel_id, live=True)
                if streams:
                    ranked = sorted(streams, key=lambda stream: (-stream.height, stream.priority))
                    # Put an alternate codec or transfer format near the front for decode failures.
                    best = ranked[0]
                    alternate = next(
                        (
                            stream
                            for stream in ranked[1:]
                            if (stream.encoding, stream.format) != (best.encoding, best.format)
                        ),
                        None,
                    )
                    if alternate is not None:
                        ranked.remove(alternate)
                        ranked.insert(1, alternate)
                    return Playback((), tuple(ranked), subtitles)
        streams, subtitles = self._resolve_selector(channel_id, live=True)
        return Playback((), streams, subtitles)

    def _resolve_selector(
        self, vpid: str, *, live: bool
    ) -> tuple[tuple[Stream, ...], tuple[str, ...]]:
        routes = (("pc", "json"),) if live else (("iptv-all", "xml"), ("pc", "json"))
        for media_set, serialization in routes:
            url = f"{self._selector}/mediaset/{media_set}/vpid/{vpid}/format/{serialization}"
            try:
                media = _selector(self._http.get(url))
            except BBCError as error:
                if error.unavailable:
                    continue
                raise
            streams, subtitles = self._connections(media, vpid, live=live)
            if streams:
                return streams, subtitles
        raise BBCError("No supported BBC stream is available.", unavailable=True)

    def _connections(
        self, media: list[dict], vpid: str, *, live: bool
    ) -> tuple[tuple[Stream, ...], tuple[str, ...]]:
        streams: dict[str, Stream] = {}
        subtitles: dict[str, None] = {}
        now = datetime.now(UTC)
        for item in media:
            expires = _text(item.get("expires"))
            if not _current("", expires, now):
                continue
            for connection in _items(item.get("connection") or []):
                url = _text(connection.get("href"))
                auth_expires = _text(connection.get("authExpires"))
                if not safe_url(url, allow_loopback=self._http.allow_loopback) or not _current(
                    "", auth_expires, now
                ):
                    continue
                format_name = _text(connection.get("transferFormat"))
                kind = _text(item.get("kind"))
                if kind == "captions" and format_name == "plain" and not live:
                    subtitles[url] = None
                if not kind.startswith("video") or format_name not in {"dash", "hls"}:
                    continue
                streams[url] = Stream(
                    url=url,
                    format=format_name,
                    bitrate=_integer(item.get("bitrate")),
                    width=_integer(item.get("width")),
                    height=_integer(item.get("height")),
                    encoding=_text(item.get("encoding")),
                    expires=min(filter(None, (auth_expires, expires)), key=_instant, default=""),
                    version_pid="" if live else vpid,
                    priority=_integer(connection.get("priority")),
                )
        ranked = sorted(
            streams.values(),
            key=lambda stream: (stream.priority, stream.format != "hls", -stream.bitrate),
        )
        return tuple(ranked), tuple(subtitles)

    def fetch_manifest(self, stream: Stream | str) -> bytes:
        url = stream.url if isinstance(stream, Stream) else stream
        return self._http.get(url)

    def fetch_captions(self, url: str) -> bytes:
        return self._http.get(url, limit=MAX_CAPTION_BYTES)

    def fetch_artwork(self, programme: Programme) -> bytes | None:
        url = programme.image_url
        if not url and programme.uhd:
            # The editorial UHD listing supplies links and titles. Look up the
            # image only when the catalogue grid schedules this card's artwork.
            try:
                url = self._resolve_artwork_url(programme)
            except BBCError:
                return None
        if not _artwork_url_allowed(url):
            return None
        return self._http.get(url, limit=2 * 1024 * 1024, same_origin=True)

    def _resolve_artwork_url(self, programme: Programme) -> str:
        if programme.kind == "programme":
            try:
                page = self._episode_page(programme.pid, 1, per_page=1)
            except BBCError as error:
                if not error.unavailable:
                    raise
            else:
                listing = _dictionary(page.get("programme"))
                if listing or page.get("count"):
                    candidates = self._entries([listing, *_items(page.get("elements"))])
                    return next(
                        (
                            entry.image_url
                            for entry in candidates
                            if _artwork_url_allowed(entry.image_url)
                        ),
                        "",
                    )
        return self._episode(programme.pid).image_url

    def fetch_manifest_with_url(
        self, stream: Stream | str, *, same_origin=False
    ) -> tuple[bytes, str]:
        url = stream.url if isinstance(stream, Stream) else stream
        return self._http.get_with_url(url, same_origin=same_origin)

    def fetch_initialization(self, url: str, *, limit: int) -> bytes:
        data, _ = self._http.get_with_url(url, limit=limit, follow_redirects=False)
        return data
