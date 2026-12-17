"""Integrated playback using GStreamer playbin3 and a GTK paintable."""

import os
import re
import time
from collections import Counter
from dataclasses import dataclass, replace
from math import ceil
from pathlib import Path

import gi

from .audio_labels import audio_track_labels, audio_track_name
from .bbc_http import safe_url
from .iso_bmff import (
    DashMetadataPrefix,
    InitializationError,
    inspect_fragment_protection,
    inspect_hevc_initialization,
)
from .manifests import MAX_MANIFEST_BYTES, ManifestError, ManifestReport, inspect_dash_playback

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")

from gi.repository import GLib, Gst, GstVideo  # noqa: E402

_VIDEO_IDLE_TIMEOUT = 30.0
_EOS_TOLERANCE = 2.0
_EOS_GRACE = 1.0


def _hls_subtitle_label(stream_id, upstream_id):
    # hlsdemux2 uses the rendition NAME in the text track's ID.
    prefix = f"{upstream_id}/text-"
    if not upstream_id or not stream_id.startswith(prefix):
        return None
    name = stream_id.removeprefix(prefix).strip()
    if 0 < len(name) <= 80 and name.isprintable() and "://" not in name:
        return name
    return None


class PlaybackError(RuntimeError):
    pass


def vulkan_sdr_requested():
    return os.environ.get("LIMEGROVE_VULKAN_SDR") == "1"


@dataclass(frozen=True)
class Track:
    index: int
    label: str
    identity: tuple[str, str] | None = None


PROGRAMME_CAPTIONS = Track(-1, "Programme Captions", ("programme captions", ""))
LOADING_CAPTIONS = replace(PROGRAMME_CAPTIONS, label="Programme Captions (Loading…)")


def _track_identity(name, language):
    identity = (name or "").strip().casefold(), (language or "").strip().casefold()
    return identity if any(identity) else None


def _matching_track(tracks, identity):
    if identity is None:
        return None
    matches = [track for track in tracks if track.identity == identity]
    return matches[0] if len(matches) == 1 else None


@dataclass(frozen=True)
class VideoDelivery:
    seconds: float
    rendered: int
    dropped: int
    video_seconds: float | None = None


@dataclass(frozen=True)
class PlaybackStatus:
    position: float = 0.0
    position_known: bool = False
    duration: float = 0.0
    paused: bool = False
    buffering: bool = False
    seeking: bool = False
    seek_target: float | None = None
    width: int | None = None
    height: int | None = None
    codec: str | None = None
    transfer: str | None = None
    primaries: str | None = None
    profile: str | None = None
    bit_depth: int | None = None
    fps: float | None = None
    rendered: int | None = None
    dropped: int | None = None
    decoder: str | None = None
    decoded_memory: str | None = None
    sink_memory: str | None = None
    sink_format: str | None = None
    tone_mapped: bool = False
    audio_tracks: tuple[Track, ...] = ()
    subtitle_tracks: tuple[Track, ...] = ()
    audio_index: int | None = None
    subtitle_index: int | None = None
    error: str | None = None
    access_denied: bool = False
    delivery: VideoDelivery | None = None
    dash_manifest: ManifestReport | None = None
    dash_initialization: dict | None = None
    dash_fragment_protection: bool | None = None

    def retry_position(self, start):
        # A confirmed seek to zero supersedes any earlier resume point.
        return self.position if self.position_known or self.position > 0 else start

    @property
    def timeline_position(self):
        return self.position if self.seek_target is None else self.seek_target


class PlaybackEngine:
    def __init__(self, picture, on_status, on_finished, *, allow_loopback=False):
        Gst.init(None)
        if not allow_loopback:
            Gst.debug_set_active(False)
        self._picture = picture
        self._allow_loopback = allow_loopback
        self._on_status = on_status
        self._on_finished = on_finished
        self._player = None
        self._bus = None
        self._bus_signal = None
        self._sink = None
        self._tone_map = None
        self._url = None
        self._timer = None
        self._last_video_activity = 0.0
        self._last_frame_counts = (0, 0)
        self._delivery_start = None
        self._volume = 1.0
        self._status = PlaybackStatus()
        self._start = 0.0
        self._seek_pending = None
        self._seek_readback = None
        self.on_seeked = None
        self.on_caption = None
        self._initial_preroll = True
        self._streams = []
        self._hls_demuxer = None
        self._dash_demuxer = None
        self._dash_initialization = None
        self._dash_fragment_protection = None
        self._dash_manifest = None
        self._dash_manifest_labels = {}
        self._dash_stream_labels = None
        self._selected = set()
        self._track_choices = {}
        self._pending_tracks = set()
        self._restoration_requests = {}
        self._show_subtitles = False
        self._subtitle_overlay = None
        self._live = False
        self._live_channel = False
        self._subtitle_sidecar = None
        self._caption_loading = False
        self._sidecar_selected = False
        self._caption_text = ""
        self._caption_timer = None

    def play(
        self, url, *, start=0.0, subtitle_sidecar=None, vulkan_sdr=False, paused=False, live=False
    ):
        if not safe_url(url, allow_loopback=self._allow_loopback):
            raise PlaybackError("The stream address is invalid.")
        self._start_playback(
            url,
            start=start,
            subtitle_sidecar=subtitle_sidecar,
            paused=paused,
            use_tone_map=vulkan_sdr or vulkan_sdr_requested(),
            live=live,
        )

    def _start_playback(self, url, *, start, subtitle_sidecar, paused, use_tone_map, live):
        self.stop()
        player = Gst.ElementFactory.make("playbin3")
        sink = Gst.ElementFactory.make("gtk4paintablesink")
        if not player or not sink:
            raise PlaybackError("The GStreamer playback components are missing.")
        self._player = player
        self._sink = sink
        self._url = url
        self._pending_tracks = set(self._track_choices)
        self._restoration_requests.clear()
        self._status = PlaybackStatus(paused=paused, seeking=start > 0, seek_target=start or None)
        self._last_video_activity = time.monotonic()
        self._last_frame_counts = (0, 0)
        self._start = max(0.0, start)
        self._initial_preroll = True
        self._live = False
        self._live_channel = live
        player.set_property("video-sink", sink)
        player.connect("element-setup", self._element_setup)
        if use_tone_map and (tone_map := self._make_tone_map()) is not None:
            player.set_property("video-filter", tone_map)
            self._tone_map = tone_map
        player.set_property("volume", self._volume)
        player.set_property("uri", url)
        self._subtitle_sidecar = subtitle_sidecar
        self._sidecar_selected = (
            subtitle_sidecar is not None and Gst.StreamType.TEXT not in self._track_choices
        )
        self._picture.set_paintable(sink.get_property("paintable"))
        self._bus = player.get_bus()
        self._bus.add_signal_watch()
        self._bus_signal = self._bus.connect("message", self._message)
        result = player.set_state(Gst.State.PAUSED if paused else Gst.State.PLAYING)
        if result == Gst.StateChangeReturn.FAILURE:
            message = self._bus.pop_filtered(Gst.MessageType.ERROR)
            if message is not None:
                self._message(self._bus, message)
                return
            self.stop()
            raise PlaybackError("The playback pipeline could not start.")
        self._live = result == Gst.StateChangeReturn.NO_PREROLL
        self._sync_polling()
        self._on_status(self._status)

    @staticmethod
    def _make_tone_map():
        if element := Gst.ElementFactory.make("limegrovehlgtonemap"):
            return element
        plugin = Path(__file__).resolve().with_name("libgstlimegrove.so")
        if plugin.is_file():
            try:
                Gst.Plugin.load_file(str(plugin))
            except GLib.Error:
                return None
            return Gst.ElementFactory.make("limegrovehlgtonemap")
        return None

    def _retry_without_tone_map(self, source):
        if (
            self._tone_map is None
            or source is None
            or not (source == self._tone_map or source.has_as_ancestor(self._tone_map))
        ):
            return False
        start = (
            0.0 if self._live or self._live_channel else self._status.retry_position(self._start)
        )
        loading = self._caption_loading
        try:
            self._start_playback(
                self._url,
                start=start,
                subtitle_sidecar=self._subtitle_sidecar,
                paused=self._status.paused,
                use_tone_map=False,
                live=self._live_channel,
            )
            if loading:
                self.expect_captions()
        except PlaybackError as error:
            self._finish_error(str(error))
        return True

    def _sync_polling(self):
        if self._status.paused:
            self._stop_polling()
        elif self._timer is None:
            self._timer = GLib.timeout_add(350, self._poll, priority=GLib.PRIORITY_DEFAULT_IDLE)

    def _stop_polling(self):
        if self._timer is not None:
            GLib.source_remove(self._timer)
            self._timer = None

    def stop(self):
        self._stop_polling()
        self._cancel_seek_readback()
        if self._bus is not None:
            self._bus.disconnect(self._bus_signal)
            self._bus.remove_signal_watch()
            self._bus = None
            self._bus_signal = None
        if self._player is not None:
            self._player.set_state(Gst.State.NULL)
            self._player = None
            self._sink = None
            self._picture.set_paintable(None)
        self._subtitle_sidecar = None
        self._caption_loading = False
        self._sidecar_selected = False
        self._refresh_caption()
        self._tone_map = None
        self._url = None
        self._subtitle_overlay = None
        self._seek_pending = None
        self._delivery_start = None
        self._streams.clear()
        self._hls_demuxer = None
        self._dash_demuxer = None
        self._dash_initialization = None
        self._dash_fragment_protection = None
        self._dash_manifest = None
        self._dash_manifest_labels = {}
        self._dash_stream_labels = None
        self._selected.clear()

    def _update(self, **changes):
        status = replace(self._status, **changes)
        if status != self._status:
            self._status = status
            self._on_status(status)

    def pause(self):
        if self._player:
            self._player.set_state(Gst.State.PAUSED)
            self._update(paused=True)
            self._sync_polling()
            self._refresh_caption()

    def resume(self):
        if self._player:
            self._last_video_activity = time.monotonic()
            if not self._status.buffering:
                self._player.set_state(Gst.State.PLAYING)
            if self._status.paused:
                self._delivery_start = None
                self._update(paused=False, delivery=None)
                self._sync_polling()
                self._refresh_caption()

    def seek(self, seconds):
        if not self._player:
            return False
        seconds = max(0.0, seconds)
        if self._initial_preroll or self._seek_pending is not None:
            # Coalesce input while a previous flush is in flight. Only the
            # thumb moves until ASYNC_DONE confirms the resulting position.
            self._update(seeking=True, seek_target=seconds, delivery=None)
            return True
        accepted = self._player.seek_simple(
            Gst.Format.TIME,
            Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
            int(seconds * Gst.SECOND),
        )
        if accepted:
            self._cancel_seek_readback()
            self._seek_pending = seconds
            self._last_video_activity = time.monotonic()
            self._delivery_start = None
            self._update(seeking=True, seek_target=seconds, delivery=None)
            self._refresh_caption()
        return accepted

    def _cancel_seek_readback(self):
        if self._seek_readback is not None:
            GLib.source_remove(self._seek_readback)
            self._seek_readback = None

    def _settle_seek(self, retries):
        self._seek_readback = None
        player = self._player
        seconds = self._query_position()
        if seconds is None and retries:
            # A paused pipeline may not yet have a position at ASYNC_DONE.
            # Retry briefly, without restarting the periodic playback poll.
            self._seek_readback = GLib.timeout_add(100, self._settle_seek, retries - 1)
            return GLib.SOURCE_REMOVE
        if seconds is None:
            self._update(seeking=False, seek_target=None)
        else:
            self._update(position=seconds, position_known=True, seeking=False, seek_target=None)
            if self.on_seeked:
                self.on_seeked(seconds)
        self._refresh_caption()
        if self._player is player and self._status.paused and not self._status.seeking:
            # The initial resume seek can be the first chance to read duration
            # and decoder caps, including when position arrived on a retry.
            self._poll()
        return GLib.SOURCE_REMOVE

    def set_volume(self, value):
        self._volume = min(1.0, max(0.0, value))
        if self._player:
            self._player.set_property("volume", self._volume)

    def select_audio(self, index):
        if self._select(Gst.StreamType.AUDIO, index):
            self._remember_track(Gst.StreamType.AUDIO, self._status.audio_tracks, index)

    def expect_captions(self):
        if self._player is None:
            return
        self._caption_loading = True
        choice = self._track_choices.get(Gst.StreamType.TEXT)
        self._sidecar_selected = choice in (None, PROGRAMME_CAPTIONS.identity)
        if self._sidecar_selected:
            self._pending_tracks.discard(Gst.StreamType.TEXT)
        if self._subtitle_overlay is not None:
            self._sync_subtitle_visibility(self._subtitle_overlay)
        self._update(subtitle_tracks=(LOADING_CAPTIONS, *self._status.subtitle_tracks))
        self._update_selected_tracks()

    def attach_captions(self, timeline):
        """Replace the loading track without changing a later manual selection."""
        if self._player is None or not self._caption_loading:
            return False
        self._caption_loading = False
        self._subtitle_sidecar = timeline
        requested = self._show_subtitles and self._sidecar_selected
        embedded = tuple(
            t for t in self._status.subtitle_tracks if t.index != PROGRAMME_CAPTIONS.index
        )
        if timeline is None:
            self._sidecar_selected = False
            if self._subtitle_overlay is not None:
                self._sync_subtitle_visibility(self._subtitle_overlay)
        self._update(subtitle_tracks=(PROGRAMME_CAPTIONS, *embedded) if timeline else embedded)
        self._update_selected_tracks()
        return requested

    def select_subtitle(self, index):
        if self._player is None:
            return
        sidecar = index == PROGRAMME_CAPTIONS.index
        if sidecar and self._subtitle_sidecar is None and not self._caption_loading:
            return
        if index is not None and not sidecar and not self._select(Gst.StreamType.TEXT, index):
            return
        self._remember_track(Gst.StreamType.TEXT, self._status.subtitle_tracks, index)
        self._sidecar_selected = sidecar
        self._show_subtitles = index is not None
        if self._subtitle_overlay is not None:
            self._sync_subtitle_visibility(self._subtitle_overlay)
        self._update_selected_tracks()

    def _refresh_caption(self):
        if self._caption_timer is not None:
            GLib.source_remove(self._caption_timer)
            self._caption_timer = None
        text = ""
        delay = None
        if (
            self._status.subtitle_index == PROGRAMME_CAPTIONS.index
            and self._subtitle_sidecar is not None
            and not (self._status.seeking or self._initial_preroll)
        ):
            valid, position = self._player.query_position(Gst.Format.TIME)
            if valid and position >= 0:
                seconds = position / Gst.SECOND
                text, boundary = self._subtitle_sidecar.at(seconds)
                if boundary is not None:
                    delay = max(10, min(60_000, ceil((boundary - seconds) * 1000)))
            else:
                delay = 100
        if self._caption_loading and self._status.subtitle_index == PROGRAMME_CAPTIONS.index:
            text = "Loading programme captions…"
        if text != self._caption_text:
            self._caption_text = text
            if self.on_caption is not None:
                self.on_caption(text)
        if delay is not None and not (self._status.paused or self._status.buffering):
            self._caption_timer = GLib.timeout_add(delay, self._caption_boundary)

    def _caption_boundary(self):
        self._caption_timer = None
        self._refresh_caption()
        return GLib.SOURCE_REMOVE

    def clear_track_choices(self):
        self._track_choices.clear()
        self._pending_tracks.clear()
        self._restoration_requests.clear()

    def _remember_track(self, kind, tracks, index):
        self._pending_tracks.discard(kind)
        self._track_choices.pop(kind, None)
        selected = next((track for track in tracks if track.index == index), None)
        if selected is not None and _matching_track(tracks, selected.identity):
            self._track_choices[kind] = selected.identity

    def _element_setup(self, player, element):
        factory = element.get_factory()
        if player is not self._player or factory is None:
            return
        name = factory.get_name()
        if name in {"hlsdemux2", "dashdemux2"} and element.find_property("retry-backoff-factor"):
            # Give a temporary outage time to clear without reopening the stream.
            element.set_property("retry-backoff-factor", 0.25)
            element.set_property("retry-backoff-max", 2.0)
        if name == "subtitleoverlay":
            self._subtitle_overlay = element
            element.connect("notify::silent", self._sync_subtitle_visibility)
            self._sync_subtitle_visibility(element)
        elif name == "hlsdemux2":
            self._hls_demuxer = element
        elif (
            name == "h265parse"
            and self._tone_map is not None
            and self._tone_map.find_property("hevc-caps")
        ):
            # The parser's input preserves the original hvcC parameter sets.
            element.get_static_pad("sink").add_probe(
                Gst.PadProbeType.EVENT_DOWNSTREAM, self._observe_hevc_caps, self._tone_map
            )
        elif name == "dashdemux2":
            self._dash_demuxer = element
            # The adaptive demuxer assembles its initial manifest on the sink pad
            # and consumes it at EOS. Read the same bytes before it creates tracks.
            element.get_static_pad("sink").add_probe(
                Gst.PadProbeType.BUFFER | Gst.PadProbeType.EVENT_DOWNSTREAM,
                self._observe_dash_manifest,
                (player, bytearray()),
            )
        elif (
            name == "qtdemux"
            and self._dash_demuxer is not None
            and element.has_as_ancestor(self._dash_demuxer)
            and self._dash_initialization is None
        ):
            element.get_static_pad("sink").add_probe(
                Gst.PadProbeType.BUFFER
                | Gst.PadProbeType.EVENT_DOWNSTREAM
                | Gst.PadProbeType.EVENT_FLUSH,
                self._observe_dash_metadata,
                (player, DashMetadataPrefix()),
            )

    def _observe_hevc_caps(self, _pad, info, tone_map):
        if tone_map is not self._tone_map:
            return Gst.PadProbeReturn.REMOVE
        event = info.get_event()
        if event.type == Gst.EventType.STREAM_START:
            tone_map.set_property("hevc-caps", None)
        elif event.type == Gst.EventType.CAPS:
            tone_map.set_property("hevc-caps", event.parse_caps())
        return Gst.PadProbeReturn.OK

    def _observe_dash_manifest(self, _pad, info, state):
        player, data = state
        if player is not self._player:
            return Gst.PadProbeReturn.REMOVE
        if info.type & Gst.PadProbeType.BUFFER:
            buffer = info.get_buffer()
            size = buffer.get_size()
            if len(data) + size > MAX_MANIFEST_BYTES:
                return Gst.PadProbeReturn.REMOVE
            data.extend(buffer.extract_dup(0, size))
        else:
            event = info.get_event()
            if event.type == Gst.EventType.STREAM_START:
                data.clear()
            elif event.type == Gst.EventType.EOS:
                try:
                    report, labels = inspect_dash_playback(bytes(data))
                except ManifestError:
                    return Gst.PadProbeReturn.REMOVE
                if player is self._player:
                    self._dash_manifest = report
                    self._dash_manifest_labels = labels
                return Gst.PadProbeReturn.REMOVE
        return Gst.PadProbeReturn.OK

    def _observe_dash_metadata(self, _pad, info, state):
        player, capture = state
        if player is not self._player or (
            self._dash_initialization is not None and not capture.initialized
        ):
            return Gst.PadProbeReturn.REMOVE
        if not info.type & Gst.PadProbeType.BUFFER:
            if info.get_event().type == Gst.EventType.FLUSH_START:
                return Gst.PadProbeReturn.REMOVE
            return Gst.PadProbeReturn.OK
        buffer = info.get_buffer()
        try:
            capture.push(buffer.extract_dup(0, min(buffer.get_size(), capture.remaining)))
            if not capture.initialized:
                prefix = capture.read_initialization()
                if prefix is None:
                    return Gst.PadProbeReturn.OK
                report = inspect_hevc_initialization(prefix)
                # Audio and other video codecs also pass through qtdemux.
                if (
                    report["bit_depth"] is None
                    or player is not self._player
                    or self._dash_initialization is not None
                ):
                    return Gst.PadProbeReturn.REMOVE
                self._dash_initialization = report
            fragment = capture.read_fragment()
            if fragment is None:
                return Gst.PadProbeReturn.OK
            protected = inspect_fragment_protection(fragment)
        except InitializationError:
            return Gst.PadProbeReturn.REMOVE
        if player is self._player:
            self._dash_fragment_protection = protected
        return Gst.PadProbeReturn.REMOVE

    def _sync_subtitle_visibility(self, element, *_args):
        # Playsink can re-enable its overlay when the stream collection changes.
        visible = self._subtitles_visible() and not self._sidecar_selected
        if element is self._subtitle_overlay and element.get_property("silent") == visible:
            element.set_property("silent", not visible)

    def _subtitles_visible(self):
        return self._show_subtitles and Gst.StreamType.TEXT not in self._pending_tracks

    def _select(self, kind, index):
        accepted = self._select_streams(
            {kind: index}, force=kind in self._pending_tracks and kind in self._restoration_requests
        )
        if accepted:
            # A manual event supplies a full stream list and can supersede pending requests.
            self._restoration_requests.clear()
        return accepted

    def _select_streams(self, replacements, *, await_confirmation=False, force=False):
        if (
            self._player is None
            or not self._selected
            or any(
                index is not None
                and (
                    not 0 <= index < len(self._streams)
                    or not self._streams[index].get_stream_type() & kind
                )
                for kind, index in replacements.items()
            )
        ):
            return False
        replaced = 0
        for kind in replacements:
            replaced |= kind
        selected = [
            stream.get_stream_id()
            for i, stream in enumerate(self._streams)
            if (
                i in replacements.values()
                or (
                    stream.get_stream_id() in self._selected
                    and not stream.get_stream_type() & replaced
                )
            )
        ]
        if not selected:
            return False
        selected_ids = set(selected)
        if self._selected != selected_ids or force:
            if not self._player.send_event(Gst.Event.new_select_streams(selected)):
                return False
            if not await_confirmation:
                self._selected = selected_ids
        return True

    def _collect_tracks(self, collection):
        self._streams = [collection.get_stream(i) for i in range(collection.get_size())]
        self._label_dash_streams()
        dash_labels = self._dash_stream_labels or {}
        hls_id = (
            self._hls_demuxer.get_static_pad("sink").get_stream_id() if self._hls_demuxer else None
        )
        audio, subtitles = [], []
        for index, stream in enumerate(self._streams):
            kind = stream.get_stream_type()
            if not kind & (Gst.StreamType.AUDIO | Gst.StreamType.TEXT):
                continue
            tags = stream.get_tags()
            title, language_name, language_code = (
                tags.get_string(key)[1] if tags else None
                for key in ("title", "language-name", "language-code")
            )
            language = language_name or language_code
            identity_language = language_code or language_name
            if kind & Gst.StreamType.AUDIO:
                audio.append((index, stream, title, language, identity_language))
            else:
                rendition = _hls_subtitle_label(stream.get_stream_id(), hls_id)
                name = title or rendition
                label = name or language or f"Subtitles {len(subtitles) + 1}"
                subtitles.append(Track(index, label, _track_identity(name, identity_language)))
        multilingual = len({language for _, _, _, language, _ in audio if language}) > 1
        metadata = []
        identities = []
        for _, stream, title, language, identity_language in audio:
            dash_label = dash_labels.get(stream)
            stream_id = stream.get_stream_id()
            name = audio_track_name(stream_id, title or dash_label)
            identities.append(_track_identity(name, identity_language))
            if dash_label and language and multilingual:
                dash_label = f"{language} · {dash_label}"
            metadata.append((stream_id, title or dash_label, language))
        labels = audio_track_labels(metadata)
        if self._caption_loading:
            subtitles.insert(0, LOADING_CAPTIONS)
        self._update(
            audio_tracks=tuple(
                Track(index, label, identity)
                for (index, *_), label, identity in zip(audio, labels, identities, strict=True)
            ),
            subtitle_tracks=(
                (PROGRAMME_CAPTIONS, *subtitles)
                if self._subtitle_sidecar is not None
                else tuple(subtitles)
            ),
        )
        self._restore_track_choices()
        self._update_selected_tracks()

    def _restore_track_choices(self):
        if not self._pending_tracks or not any(
            stream.get_stream_id() in self._selected
            and stream.get_stream_type() & Gst.StreamType.VIDEO
            for stream in self._streams
        ):
            return
        replacements = {}
        requests = {}
        for kind, tracks in (
            (Gst.StreamType.AUDIO, self._status.audio_tracks),
            (Gst.StreamType.TEXT, self._status.subtitle_tracks),
        ):
            if kind not in self._pending_tracks:
                continue
            match = _matching_track(tracks, self._track_choices[kind])
            if match is None:
                continue
            if kind == Gst.StreamType.TEXT and match.index == PROGRAMME_CAPTIONS.index:
                self._sidecar_selected = True
                self._pending_tracks.discard(kind)
                continue
            stream_id = self._streams[match.index].get_stream_id()
            if stream_id in self._selected:
                self._pending_tracks.discard(kind)
            else:
                replacements[kind] = match.index
                requests[kind] = stream_id
        if any(
            self._restoration_requests.get(kind) != stream_id
            for kind, stream_id in requests.items()
        ) and self._select_streams(replacements, await_confirmation=True):
            self._restoration_requests.update(requests)
        if self._subtitle_overlay is not None:
            self._sync_subtitle_visibility(self._subtitle_overlay)

    def _label_dash_streams(self):
        if not self._dash_manifest_labels or self._dash_stream_labels is not None:
            return
        track_ids = {}
        for stream in self._streams:
            if not stream.get_stream_type() & Gst.StreamType.AUDIO or not re.fullmatch(
                r"audio-[0-9]+", stream.get_stream_id().rsplit("/", 1)[-1]
            ):
                continue
            tags = stream.get_tags()
            track_ids[stream] = (
                tags.get_string(Gst.TAG_CONTAINER_SPECIFIC_TRACK_ID)[1] if tags else None
            )
        if track_ids:
            # Bind only to the first DASH audio collection. A later period can
            # reuse the numeric IDs with a different meaning.
            counts = Counter(track_ids.values())
            self._dash_stream_labels = {
                stream: label
                for stream, identifier in track_ids.items()
                if counts[identifier] == 1 and (label := self._dash_manifest_labels.get(identifier))
            }

    def _update_selected_tracks(self):
        indices = {
            stream.get_stream_type(): index
            for index, stream in enumerate(self._streams)
            if stream.get_stream_id() in self._selected
        }
        subtitle_index = None
        if self._subtitles_visible():
            subtitle_index = (
                PROGRAMME_CAPTIONS.index
                if self._sidecar_selected
                else indices.get(Gst.StreamType.TEXT)
            )
        self._update(audio_index=indices.get(Gst.StreamType.AUDIO), subtitle_index=subtitle_index)
        self._refresh_caption()

    def _message(self, bus, message):
        if bus != self._bus:
            return
        kind = message.type
        if kind == Gst.MessageType.ERROR:
            if self._retry_without_tone_map(message.src):
                return
            error, _debug = message.parse_error()
            details = message.parse_error_details()
            http_status = details.get_value("http-status-code") if details else None
            denied = http_status in {401, 403} or error.matches(
                Gst.ResourceError.quark(), Gst.ResourceError.NOT_AUTHORIZED
            )
            self._finish_error(
                "The server denied access to this stream."
                if denied
                else "Playback stopped because the stream could not be read or decoded.",
                access_denied=denied,
            )
        elif kind == Gst.MessageType.EOS:
            self._finish_eos()
        elif kind == Gst.MessageType.ASYNC_DONE and message.src == self._player:
            target = self._status.seek_target
            if self._initial_preroll:
                self._initial_preroll = False
                if target is not None and not self.seek(target):
                    self._update(seeking=False, seek_target=None)
                self._refresh_caption()
            elif self._seek_pending is not None:
                completed, self._seek_pending = self._seek_pending, None
                if target is not None and target != completed and self.seek(target):
                    return
                self._settle_seek(5)
                return
            else:
                self._refresh_caption()
            if self._status.paused and not self._status.seeking and self._player is message.src:
                # Paused pipelines have no periodic timer. Refresh once after
                # preroll, a seek, or another asynchronous state transition.
                self._poll()
        elif kind == Gst.MessageType.BUFFERING and not self._live:
            buffering = message.parse_buffering() < 100
            if buffering != self._status.buffering:
                if not self._status.paused:
                    self._player.set_state(Gst.State.PAUSED if buffering else Gst.State.PLAYING)
                self._delivery_start = None
                self._update(buffering=buffering, delivery=None)
                self._refresh_caption()
        elif kind == Gst.MessageType.STREAM_COLLECTION:
            self._collect_tracks(message.parse_stream_collection())
        elif kind == Gst.MessageType.STREAMS_SELECTED:
            self._selected = {
                message.streams_selected_get_stream(i).get_stream_id()
                for i in range(message.streams_selected_get_size())
            }
            self._restore_track_choices()
            self._update_selected_tracks()

    def _query_position(self):
        valid, position = self._player.query_position(Gst.Format.TIME)
        return position / Gst.SECOND if valid and 0 <= position < Gst.CLOCK_TIME_NONE else None

    def _timing_changes(self):
        # A flushing seek can temporarily report a position from either segment.
        # Keep the last settled sample until the pipeline signals ASYNC_DONE.
        changes = {}
        if not self._status.seeking and (position := self._query_position()) is not None:
            changes.update(position=position, position_known=True)
        valid, duration = self._player.query_duration(Gst.Format.TIME)
        if valid and 0 < duration < Gst.CLOCK_TIME_NONE:
            changes["duration"] = duration / Gst.SECOND
        return changes

    def _finish_eos(self):
        if not (self._live or self._live_channel):
            # An adaptive demuxer can send EOS after exhausting fragment retries.
            changes = self._timing_changes()
            changes["duration"] = max(self._status.duration, changes.get("duration", 0))
            self._status = status = replace(self._status, **changes)
            # Without a known end or a settled position, recover rather than
            # clearing progress and advancing to another episode.
            if not status.duration or status.seeking or not status.position_known:
                self._finish_error("The player could not confirm the end of the programme.")
                return
            if status.duration - status.position > _EOS_TOLERANCE:
                self._finish_error("The stream ended before the programme finished.")
                return
        self.stop()
        self._on_finished(True)

    def _finish_error(self, message, *, access_denied=False):
        self.stop()
        self._update(error=message, access_denied=access_denied, buffering=False, tone_mapped=False)
        self._on_finished(False)

    def _video_decoder(self):
        iterator = self._player.iterate_recurse()
        while True:
            result, element = iterator.next()
            if result == Gst.IteratorResult.RESYNC:
                iterator.resync()
                continue
            if result != Gst.IteratorResult.OK:
                return None, None, None
            factory = element.get_factory()
            if factory and factory.list_is_type(
                Gst.ELEMENT_FACTORY_TYPE_DECODER | Gst.ELEMENT_FACTORY_TYPE_MEDIA_VIDEO
            ):
                pad = element.get_static_pad("sink")
                caps = pad.get_current_caps() if pad else None
                if caps and not caps.is_empty():
                    output = element.get_static_pad("src")
                    return (
                        factory.get_name(),
                        caps.get_structure(0),
                        output.get_current_caps() if output else None,
                    )

    def _rendered_to_end(self):
        status = self._status
        if (
            self._live
            or self._live_channel
            or status.seeking
            or status.buffering
            or not status.duration
            or status.position < status.duration
            or not status.rendered
        ):
            return False
        # After a text track switch, HLS can reach the end without a pipeline EOS.
        end = self._last_video_time(at_end=True)
        return end is not None and end >= status.duration

    def _last_video_time(self, *, at_end=False):
        sample = self._sink.get_property("last-sample")
        if sample is None:
            return None
        buffer = sample.get_buffer()
        segment = sample.get_segment()
        if (
            buffer is None
            or segment is None
            or segment.format != Gst.Format.TIME
            or buffer.pts == Gst.CLOCK_TIME_NONE
        ):
            return None
        position = buffer.pts
        if at_end:
            position += buffer.duration
            if position >= Gst.CLOCK_TIME_NONE:
                return None
        timestamp = segment.to_stream_time(Gst.Format.TIME, position)
        return timestamp / Gst.SECOND if timestamp != Gst.CLOCK_TIME_NONE else None

    def _poll(self):
        stats = self._sink.get_property("stats")
        counts = (stats.get_value("rendered"), stats.get_value("dropped"))
        rendered_advanced = counts[0] > self._last_frame_counts[0]
        reset_counts = any(
            current < previous
            for current, previous in zip(counts, self._last_frame_counts, strict=True)
        )
        now = time.monotonic()
        if self._status.paused or counts != self._last_frame_counts:
            self._last_video_activity = now
            self._last_frame_counts = counts
        elif (
            self._hls_demuxer is not None
            and now - self._last_video_activity >= _EOS_GRACE
            and self._rendered_to_end()
        ):
            self._finish_eos()
            return GLib.SOURCE_REMOVE
        elif now - self._last_video_activity >= _VIDEO_IDLE_TIMEOUT:
            self._finish_error("The stream stopped sending video.")
            return GLib.SOURCE_REMOVE

        changes = {
            **self._timing_changes(),
            "delivery": None,
            "dash_manifest": self._dash_manifest,
            "dash_initialization": self._dash_initialization,
            "dash_fragment_protection": self._dash_fragment_protection,
        }
        decoder, encoded, decoded_caps = self._video_decoder()
        if decoded_caps and not decoded_caps.is_empty():
            raw = decoded_caps.get_structure(0)
            _, width = raw.get_int("width")
            _, height = raw.get_int("height")
            frame_rate, numerator, denominator = raw.get_fraction("framerate")
            colour = GstVideo.VideoColorimetry()
            has_colour = colour.from_string(raw.get_string("colorimetry") or "")
            pixel_format = raw.get_string("format")
            if pixel_format == "DMA_DRM":
                fourcc, _modifier = GstVideo.video_dma_drm_fourcc_from_string(
                    raw.get_string("drm-format") or ""
                )
                video_format = GstVideo.video_dma_drm_fourcc_to_format(fourcc)
            else:
                video_format = GstVideo.VideoFormat.from_string(pixel_format or "")
            format_info = GstVideo.VideoFormat.get_info(video_format)
            sink_caps = self._sink.get_static_pad("sink").get_current_caps()
            sink_format = None
            if sink_caps and not sink_caps.is_empty():
                sink_raw = sink_caps.get_structure(0)
                sink_format = sink_raw.get_string("drm-format") or sink_raw.get_string("format")
            video_format = dict(
                width=width or None,
                height=height or None,
                fps=numerator / denominator if frame_rate and denominator else None,
                transfer=colour.transfer.value_nick if has_colour else None,
                primaries=colour.primaries.value_nick if has_colour else None,
                codec=encoded.get_name(),
                profile=encoded.get_string("profile"),
                bit_depth=(format_info.depth[0] or None) if format_info else None,
                decoder=decoder,
                decoded_memory=self._caps_memory(decoded_caps),
                sink_memory=self._caps_memory(sink_caps),
                sink_format=sink_format,
                tone_mapped=has_colour
                and colour.transfer == GstVideo.VideoTransferFunction.ARIB_STD_B67
                and self._tone_map_active(),
            )
            rendered, dropped = counts
            if self._status.paused:
                # BaseSink can reset its counters when it leaves PLAYING.
                rendered = max(rendered, self._status.rendered or 0)
                dropped = max(dropped, self._status.dropped or 0)
            changes.update(
                video_format,
                rendered=rendered,
                dropped=dropped,
                delivery=self._measure_delivery(
                    now,
                    counts,
                    tuple(video_format.values()),
                    reset_counts=reset_counts,
                    rendered_advanced=rendered_advanced,
                )
                if width and height
                else None,
            )
        if "width" not in changes or not changes["width"] or not changes["height"]:
            self._delivery_start = None
        self._update(**changes)
        return GLib.SOURCE_CONTINUE

    def _measure_delivery(self, now, counts, video_format, *, reset_counts, rendered_advanced):
        start = self._delivery_start
        if self._status.paused:
            if start is not None and start[0] == video_format:
                return self._status.delivery
            return None
        if reset_counts:
            start = self._delivery_start = None
        if self._status.buffering or self._status.seeking:
            self._delivery_start = None
            return None
        if start is None or start[0] != video_format:
            self._delivery_start = None
            if rendered_advanced:
                self._delivery_start = video_format, now, counts, self._last_video_time()
            return None
        _, started_at, (initial_rendered, initial_dropped), initial_video_time = start
        if counts[0] == initial_rendered:
            return None
        previous = self._status.delivery
        previous_video_seconds = previous.video_seconds if previous is not None else None
        video_seconds = None
        if not rendered_advanced:
            video_seconds = previous_video_seconds
        elif initial_video_time is not None and (video_time := self._last_video_time()) is not None:
            video_seconds = video_time - initial_video_time
            if video_seconds < 0 or (
                previous_video_seconds is not None and video_seconds < previous_video_seconds
            ):
                self._delivery_start = video_format, now, counts, video_time
                return None
        return VideoDelivery(
            now - started_at,
            counts[0] - initial_rendered,
            counts[1] - initial_dropped,
            video_seconds,
        )

    def _tone_map_active(self):
        if self._tone_map is None:
            return False
        for pad, transfers in (
            ("sink", {GstVideo.VideoTransferFunction.ARIB_STD_B67}),
            ("src", {GstVideo.VideoTransferFunction.SRGB, GstVideo.VideoTransferFunction.BT709}),
        ):
            caps = self._tone_map.get_static_pad(pad).get_current_caps()
            if not caps or caps.is_empty():
                return False
            colour = GstVideo.VideoColorimetry()
            if not colour.from_string(caps.get_structure(0).get_string("colorimetry") or ""):
                return False
            if colour.transfer not in transfers:
                return False
        return True

    @staticmethod
    def _caps_memory(caps):
        if not caps or caps.is_empty():
            return None
        features = caps.get_features(0)
        if not features or features.is_any():
            return None
        for index in range(features.get_size()):
            feature = features.get_nth(index)
            if feature.startswith("memory:"):
                return feature.removeprefix("memory:")
        return "SystemMemory"
