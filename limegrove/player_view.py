"""Player controls and navigation for the integrated playback engine."""

import re
import time
from dataclasses import dataclass, replace
from functools import partial
from itertools import chain, pairwise

from gi.repository import Adw, Gdk, GLib, GObject, Gtk, Pango

from .bbc import PID, Playback, UHDFallback
from .manifests import Protection
from .mpris import MediaControls
from .playback import PROGRAMME_CAPTIONS, PlaybackEngine, PlaybackError, PlaybackStatus
from .ui import clear, copy, icon_button, notice

_SELECTOR_NAMES = {
    "standard": "Standard BBC selector",
    "authenticated-uhd": "Authenticated UHD selector",
}
_UHD_FALLBACK_REASONS = {
    UHDFallback.NO_IDENTITY: "No UHD identity available for this request",
    UHDFallback.SELECTOR_UNAVAILABLE: "The authenticated selector reported UHD unavailable",
    UHDFallback.NO_DASH_CANDIDATE: "The authenticated selector returned no UHD DASH candidate",
    UHDFallback.MANIFEST_UNVERIFIED: "Limegrove could not verify a clear 2160p HEVC manifest",
    UHDFallback.PLAYBACK_FAILED: "The verified UHD streams could not play",
}
_PLAYER_IDLE_MS = 1000
_FULLSCREEN_KEYBOARD_IDLE_MS = 3000
_FULLSCREEN_CONTROLS_FADE_MS = 180
_CAPTION_MAX_LINES = 4


def _diagnostic_token(value, pattern=r"[A-Za-z0-9_-]{1,48}"):
    return value if value and re.fullmatch(pattern, value) else None


@dataclass(frozen=True)
class WindowPresentationSample:
    seconds: float
    presented: int
    discarded: int


class WindowPresentation:
    """Collect completed frame feedback from GTK without requesting redraws."""

    def __init__(self):
        self.reset()

    def reset(self):
        self._source = None
        self._next_frame = 0
        self._pending_frames = set()
        self._started = 0.0
        self._presented = 0
        self._discarded = 0
        self.sample = None

    def update(self, clock, layout, now):
        frame = clock.get_frame_counter()
        oldest = clock.get_history_start()
        source = clock, layout
        if self._source != source or min(self._pending_frames, default=self._next_frame) < oldest:
            # Start at the next frame so prior UI and playback activity are excluded.
            self.reset()
            self._source = source
            self._next_frame = frame + 1
            self._started = now
            return
        frames = chain(self._pending_frames, range(self._next_frame, frame + 1))
        self._pending_frames = set()
        self._next_frame = frame + 1
        for index in frames:
            timing = clock.get_timings(index)
            if timing is None or not timing.get_complete():
                # Replies can arrive out of order, so revisit only unfinished frames.
                self._pending_frames.add(index)
                continue
            result = timing.get_result()
            if result == Gdk.FrameResult.SUBMITTED:
                # A submitted frame without feedback makes this rate incomplete.
                self.reset()
                return
            if result == Gdk.FrameResult.PRESENTED and timing.get_presentation_time() > 0:
                self._presented += 1
            self._discarded += result == Gdk.FrameResult.DISCARDED
        seconds = now - self._started
        if seconds >= 2 and (self._presented or self._discarded):
            self.sample = WindowPresentationSample(seconds, self._presented, self._discarded)


class PlayerView:
    def __init__(self, window):
        self.window = window
        self.status = PlaybackStatus()
        self.item = None
        self.episodes = ()
        self.title = ""
        self.retry = None
        self.standard_fallback = None
        self.allow_expiry_refresh = False
        self.candidates = ()
        self.captions = None
        self.stream = None
        self._selector = None
        self._uhd_fallback = None
        self.skip_segments = ()
        self.stream_start = 0.0
        self.volume = 1.0
        self.inhibitor = 0
        self.active = False
        self.last_checkpoint = 0.0
        self._checkpoint_attempt = object()
        self._saved_checkpoint = None
        self.updating = False
        self.last_audio = ()
        self.last_subtitles = ()
        self.window_presentation = WindowPresentation()
        self._controls_hide_source = 0
        self._controls_finish_source = 0
        self._last_control_focus = None
        self._pointer_position = None
        self._windowed_cursor_hide_source = 0

        self.picture = Gtk.Picture(
            content_fit=Gtk.ContentFit.CONTAIN,
            accessible_role=Gtk.AccessibleRole.PRESENTATION,
            vexpand=True,
            hexpand=True,
        )
        self.picture.add_css_class("player-video")
        self.engine = PlaybackEngine(self.picture, self.update, self.finished)
        self.captions_label = Gtk.Label(
            visible=False,
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            justify=Gtk.Justification.CENTER,
            lines=_CAPTION_MAX_LINES,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self.captions_label.add_css_class("programme-captions")
        self.engine.on_caption = self.show_caption
        self.media_controls = MediaControls(
            self.engine,
            present=self.raise_window,
            stop=window.stop_playback,
            set_volume=self.set_volume,
        )

        offload = Gtk.GraphicsOffload(child=self.picture, black_background=True)
        self.video = Gtk.Overlay(child=offload, accessible_role=Gtk.AccessibleRole.GROUP)
        self.video.update_property(
            [Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.HELP_TEXT],
            ["Video Playback", "Space plays or pauses. Left and Right seek 10 seconds on demand."],
        )
        self.feedback = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        self.feedback.set_margin_start(16)
        self.feedback.set_margin_end(16)
        self.video.add_overlay(self.feedback)
        self.skip_button = Gtk.Button(
            halign=Gtk.Align.END,
            valign=Gtk.Align.END,
            margin_end=16,
            margin_bottom=16,
            visible=False,
        )
        self.skip_button.add_css_class("osd")
        self.skip_button.connect("clicked", self.skip_current_segment)
        self.video.add_overlay(self.skip_button)
        self.video.set_focusable(True)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self.keyboard)
        self.video.add_controller(keys)
        click = Gtk.GestureClick()
        click.connect("released", self.on_video_clicked)
        self.picture.add_controller(click)
        self.windowed_pointer = Gtk.EventControllerMotion()
        self.windowed_pointer.connect("enter", self.on_pointer_motion)
        self.windowed_pointer.connect("motion", self.on_pointer_motion)
        self.windowed_pointer.connect("leave", self.on_windowed_pointer_leave)
        self.picture.add_controller(self.windowed_pointer)
        self.picture.connect("unmap", self.on_windowed_pointer_leave)

        self.header = Adw.HeaderBar()
        self.header.pack_end(
            icon_button(
                "media-playback-stop-symbolic", "Stop Playback", lambda *_: window.stop_playback()
            )
        )
        self.toolbar = Adw.ToolbarView(content=self.video)
        self.toolbar.add_top_bar(self.header)
        self.toolbar.add_top_bar(self.captions_label)

        controls = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=2,
            accessible_role=Gtk.AccessibleRole.TOOLBAR,
        )
        controls.add_css_class("player-controls")
        self.controls = controls
        controls.update_property([Gtk.AccessibleProperty.LABEL], ["Playback Controls"])
        timeline_row = Gtk.Box(spacing=8)
        self.timeline = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, 1)
        self.timeline.set_draw_value(False)
        self.timeline.set_hexpand(True)
        self.timeline.update_property([Gtk.AccessibleProperty.LABEL], ["Playback Timeline"])
        self.timeline.connect("change-value", self.on_timeline_changed)
        timeline_row.append(self.timeline)
        self.time_label = Gtk.Label()
        self.time_label.add_css_class("numeric")
        timeline_row.append(self.time_label)
        controls.append(timeline_row)

        row = Gtk.Box(spacing=4)
        self.pause_button = icon_button("media-playback-pause-symbolic", "Pause", self.toggle_pause)
        row.append(self.pause_button)
        row.append(Gtk.Box(hexpand=True))
        self.audio = self.track_menu("audio-speakers-symbolic", "Audio Track")
        self.subtitles = self.track_menu("media-view-subtitles-symbolic", "Subtitles")
        row.append(self.audio)
        row.append(self.subtitles)
        self.volume_button = Gtk.VolumeButton()
        self.name_volume_controls()
        self.volume_button.set_value(self.volume)
        self.volume_button.connect("value-changed", lambda _button, value: self.set_volume(value))
        row.append(self.volume_button)
        self.copy_diagnostics_button = icon_button(
            "edit-copy-symbolic", "Copy Video Diagnostics", self.copy_diagnostics
        )
        self.copy_diagnostics_button.set_sensitive(False)
        row.append(self.copy_diagnostics_button)
        self.fullscreen_button = icon_button(
            "view-fullscreen-symbolic", "Fullscreen", self.toggle_fullscreen
        )
        row.append(self.fullscreen_button)

        self.quality = copy("", style="caption dim-label", lines=2)
        self.quality.set_margin_start(3)
        controls.append(row)
        controls.append(self.quality)
        self.toolbar.add_bottom_bar(controls)
        self.controls_pointer = Gtk.EventControllerMotion()
        self.controls_pointer.connect(
            "notify::contains-pointer", self.fullscreen_interaction_changed
        )
        controls.add_controller(self.controls_pointer)
        self.skip_pointer = Gtk.EventControllerMotion()
        self.skip_pointer.connect("notify::contains-pointer", self.fullscreen_interaction_changed)
        self.skip_button.add_controller(self.skip_pointer)
        self.skip_button.connect("unmap", self.fullscreen_interaction_changed)
        volume_popup = self.volume_button.get_popup()
        volume_popup.connect("map", self.fullscreen_interaction_changed)
        volume_popup.connect("unmap", self.fullscreen_interaction_changed)
        self.page = Adw.NavigationPage(title="Now Playing", child=self.toolbar)
        fullscreen_keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.BUBBLE)
        fullscreen_keys.connect("key-pressed", self.leave_fullscreen_key)
        self.page.add_controller(fullscreen_keys)
        keyboard_activity = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keyboard_activity.connect("key-pressed", self.on_fullscreen_key)
        self.page.add_controller(keyboard_activity)
        pointer = Gtk.EventControllerMotion(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        pointer.connect("motion", self.on_pointer_motion)
        self.page.add_controller(pointer)
        self.window.connect("notify::fullscreened", self.fullscreen_changed)

    def raise_window(self):
        self.window.present()
        if self.active:
            self.window.show_player()

    def show_caption(self, text):
        lines = text.splitlines()
        if len(lines) > _CAPTION_MAX_LINES:
            # GTK can measure the label before wrapping or ellipsizing it.
            lines = lines[:_CAPTION_MAX_LINES]
            lines[-1] += "…"
        # A single paragraph lets Pango cap the combined height after wrapping.
        self.captions_label.set_text("\u2028".join(lines))

    def prepare(self, title, item, episodes, *, preserve_tracks=False):
        self.stop()
        self._checkpoint_attempt = object()
        if not preserve_tracks:
            self.engine.clear_track_choices()
        self.title = title
        self.page.set_title(title)
        self.item = item
        self.episodes = episodes
        self.status = PlaybackStatus()
        self.retry = None
        self.quality.set_label("")
        self.time_label.set_label("")
        self.pause_button.set_sensitive(False)
        self.timeline.set_sensitive(False)
        self.timeline.reset_property(Gtk.AccessibleProperty.VALUE_TEXT)
        self.timeline.set_visible(item is not None)
        self.refresh_tracks(self.status)
        spinner = Adw.Spinner(halign=Gtk.Align.CENTER)
        spinner.set_size_request(36, 36)
        spinner.update_property([Gtk.AccessibleProperty.LABEL], ["Opening Stream"])
        self.feedback.append(spinner)
        self.feedback.set_visible(True)

    def play_streams(
        self,
        playback: Playback,
        subtitle,
        start,
        retry,
        *,
        paused=False,
        refresh_expired=True,
        standard_fallback=None,
    ):
        self.retry = retry
        self.standard_fallback = standard_fallback
        self.allow_expiry_refresh = refresh_expired
        if not playback.streams:
            self.show_error("The BBC did not provide a playable stream for this programme.", retry)
            return
        self._selector = playback.selector
        self._uhd_fallback = playback.uhd_fallback
        self.candidates = playback.streams[:3]
        self.captions = subtitle
        self.captions_loading = bool(playback.subtitles and subtitle is None)
        self.stream_start = start
        self.media_controls.new_track()
        self._play_next_candidate(paused=paused)

    def _play_next_candidate(self, *, paused=False):
        error_message = "The BBC playback links have expired."
        while self.candidates:
            candidate, *remaining = self.candidates
            self.candidates = tuple(remaining)
            if candidate.is_expired():
                if self._refresh_expired_stream(candidate, paused):
                    return
                continue
            self.stream = candidate
            self.skip_segments = candidate.skip_segments
            self.status = PlaybackStatus(paused=paused)
            self.refresh_skip()
            try:
                self.active = True
                self.last_checkpoint = time.monotonic()
                self.engine.play(
                    candidate.url,
                    start=self.stream_start,
                    subtitle_sidecar=self.captions,
                    vulkan_sdr=self.window.vulkan_sdr,
                    paused=paused,
                    live=self.item is None,
                )
            except PlaybackError as error:
                error_message = str(error)
            else:
                if self.stream is candidate and self.captions_loading:
                    self.engine.expect_captions()
                if (
                    self.stream is candidate
                    and self.window.navigation.get_visible_page() is self.page
                ):
                    self.video.grab_focus()
                return
        if not self._try_standard(paused):
            self.show_error(error_message, self._retry_at_stream_start(paused))

    def _retry_at_stream_start(self, paused):
        if self.retry is not None:
            return partial(self.retry, start_at=self.stream_start, paused=paused)
        return None

    def _refresh_expired_stream(self, stream, paused):
        if self.retry is None or not self.allow_expiry_refresh:
            return False
        self.allow_expiry_refresh = False
        self.retry(expired_stream=stream, start_at=self.stream_start, paused=paused)
        return True

    def _try_standard(self, paused):
        fallback, self.standard_fallback = self.standard_fallback, None
        if fallback is None:
            return False
        self.window.toast("Trying standard playback after UHD failed")
        fallback(start=self.stream_start, paused=paused, refresh_expired=self.allow_expiry_refresh)
        return True

    def show_error(self, message, retry=None):
        self.stop()
        self.window.set_background_title(f"Playback unavailable · {self.title}")
        self.feedback.add_css_class("osd")
        notice(self.feedback, "Playback Unavailable", message, "dialog-error-symbolic", retry=retry)
        self.feedback.set_visible(True)
        self.quality.set_label("")

    def set_volume(self, value):
        self.volume = value
        self.engine.set_volume(value)
        if self.volume_button.get_value() != value:
            self.volume_button.set_value(value)
        self.media_controls.update(
            self.status if self.active else None,
            self.title if self.active else None,
            volume=value,
            seekable=self.item is not None,
        )

    def name_volume_controls(self):
        increase = self.volume_button.get_plus_button()
        controls = (
            (self.volume_button, "Volume"),
            (self.volume_button.get_first_child(), "Volume"),
            (increase, "Increase Volume"),
            (self.volume_button.get_minus_button(), "Decrease Volume"),
        )
        for control, label in controls:
            if control is not None:
                control.update_property([Gtk.AccessibleProperty.LABEL], [label])

        # GtkVolumeButton provides the step buttons through accessors.
        # Its scale is their sibling in the native popover.
        for widget in (increase.get_prev_sibling(), increase.get_next_sibling()):
            if isinstance(widget, Gtk.Scale):
                widget.update_property([Gtk.AccessibleProperty.LABEL], ["Volume"])

                def value_changed(scale):
                    scale.update_property(
                        [Gtk.AccessibleProperty.VALUE_TEXT], [f"{scale.get_value():.0%}"]
                    )

                widget.connect("value-changed", value_changed)
                value_changed(widget)
                break

    def stop(self, *, checkpoint=True):
        if checkpoint:
            self.checkpoint(force=True)
        self.active = False
        self.standard_fallback = None
        self.allow_expiry_refresh = False
        self.candidates = ()
        self.captions = None
        self.stream = None
        self._selector = None
        self._uhd_fallback = None
        self.skip_segments = ()
        self.window_presentation.reset()
        self.refresh_skip()
        self.engine.stop()
        self.captions_label.set_visible(False)
        self.media_controls.update(None, None)
        self.inhibit(False)
        self.pause_button.set_sensitive(False)
        self.timeline.set_sensitive(False)
        self.copy_diagnostics_button.set_sensitive(False)
        clear(self.feedback)
        self.feedback.set_visible(False)
        self.feedback.remove_css_class("osd")

    def close(self):
        self.reset_windowed_cursor()
        if self._controls_hide_source:
            GLib.source_remove(self._controls_hide_source)
            self._controls_hide_source = 0
        if self._controls_finish_source:
            GLib.source_remove(self._controls_finish_source)
            self._controls_finish_source = 0
        self.window.set_cursor(None)
        self.stop()
        self.media_controls.close()

    def checkpoint(self, *, force=False):
        if not (self.active and self.item and self.status.duration and self.status.position > 0):
            return
        now = time.monotonic()
        if force or now - self.last_checkpoint >= 6:
            args = (
                self.item.pid,
                self.title,
                self.status.position,
                self.status.duration,
                self.item.image_url,
            )
            key = self._checkpoint_attempt, args

            def write(state):
                # Only the serial state worker accesses this cache. A forced
                # close checkpoint can safely follow an identical queued job,
                # including when the earlier write failed.
                if self._saved_checkpoint != key:
                    state.record_progress(*args)
                    self._saved_checkpoint = key

            self.window.state_job(write)
            self.last_checkpoint = now

    def finished(self, ended):
        self.inhibit(False)
        if not ended:
            if self.item:
                self.stream_start = self.status.retry_position(self.stream_start)
            expired = self.stream is not None and self.stream.is_expired()
            if expired and self._refresh_expired_stream(self.stream, self.status.paused):
                return
            if self.candidates and not self.status.access_denied:
                self.checkpoint(force=True)
                self.media_controls.new_track()
                self._play_next_candidate(paused=self.status.paused)
                return
            if not self.status.access_denied and self._try_standard(self.status.paused):
                return
            self.show_error(
                self.status.error or "The stream ended unexpectedly.",
                self._retry_at_stream_start(self.status.paused)
                if expired or not self.status.access_denied
                else None,
            )
            return
        self.media_controls.update(None, None)
        self.active = False
        if not self.item:
            self.window.stop_playback()
            return
        item, episodes = self.item, self.episodes
        generation = self.window.play_generation

        def complete(state):
            state.clear_progress(item.pid)
            return state.autoplay_next()

        def advance(autoplay):
            if generation != self.window.play_generation:
                return
            if autoplay and (upcoming := self.next_episode(item, episodes)):
                self.window.play_episode(upcoming, episodes, foreground=False)
            else:
                self.window.stop_playback()

        def failed(_message):
            self.window.toast("Couldn’t clear viewing progress.")
            advance(False)

        self.window.state_job(complete, advance, failed)

    @staticmethod
    def next_episode(item, episodes):
        same_series = [
            episode
            for episode in episodes
            if (episode.series_id or episode.series_title) == (item.series_id or item.series_title)
        ]
        for previous, upcoming in pairwise(same_series):
            if previous.pid == item.pid:
                return upcoming
        return None

    def inhibit(self, need_inhibitor):
        app = self.window.get_application()
        if need_inhibitor and not self.inhibitor:
            self.inhibitor = app.inhibit(
                self.window, Gtk.ApplicationInhibitFlags.IDLE, "Playing video"
            )
        elif not need_inhibitor and self.inhibitor:
            app.uninhibit(self.inhibitor)
            self.inhibitor = 0

    def update(self, status):
        self.status = status
        if not self.active:
            return
        self.captions_label.set_visible(status.subtitle_index == PROGRAMME_CAPTIONS.index)
        self.update_window_presentation(status)
        self.media_controls.update(status, self.title, seekable=self.item is not None)
        self.inhibit(not status.paused and not status.error)
        self.checkpoint()
        self.feedback.set_visible(status.buffering or not status.width)
        label = "Play" if status.paused else "Pause"
        self.pause_button.set_icon_name(
            "media-playback-start-symbolic" if status.paused else "media-playback-pause-symbolic"
        )
        self.pause_button.set_tooltip_text(label)
        self.pause_button.update_property([Gtk.AccessibleProperty.LABEL], [label])
        self.pause_button.set_sensitive(not status.error)
        self.updating = True
        position = status.timeline_position
        if status.duration > 0:
            self.timeline.set_range(0, status.duration)
            self.timeline.set_value(position)
            self.timeline.set_sensitive(self.item is not None)
            self.timeline.update_property(
                [Gtk.AccessibleProperty.VALUE_TEXT],
                [f"{self.format_time(position)} of {self.format_time(status.duration)}"],
            )
        self.updating = False
        self.time_label.set_label(
            f"{self.format_time(position)} / {self.format_time(status.duration)}"
            if self.item
            else "● Live"
        )
        self.quality.set_label(self.format_status(status, brief=True))
        self.quality.set_tooltip_text(self.format_status(status))
        self.copy_diagnostics_button.set_sensitive(
            bool(status.width and status.height and status.rendered and not status.error)
        )
        self.refresh_skip()
        self.refresh_tracks(status)

    def update_window_presentation(self, status):
        if status.delivery is None or status.error:
            self.window_presentation.reset()
        elif not status.paused and hasattr(Gdk.FrameTimings, "get_result"):
            if (
                not self.picture.get_mapped()
                or self.window.navigation.get_visible_page() is not self.page
                or (clock := self.window.get_frame_clock()) is None
            ):
                self.window_presentation.reset()
                return
            layout = self.picture.get_width(), self.picture.get_height()
            self.window_presentation.update(clock, layout, time.monotonic())

    def current_skip_segment(self):
        status = self.status
        if (
            self.active
            and self.item
            and status.width
            and not (status.buffering or status.seeking or status.error)
        ):
            return next(
                (
                    segment
                    for segment in self.skip_segments
                    if segment.start <= status.position < segment.end <= status.duration
                ),
                None,
            )
        return None

    def refresh_skip(self):
        segment = self.current_skip_segment()
        if segment:
            self.skip_button.set_label("Skip Intro" if segment.kind == "intro" else "Skip Recap")
        elif self.skip_button.has_focus():
            self.video.grab_focus()
        self.skip_button.set_visible(segment is not None)

    def skip_current_segment(self, _button):
        if segment := self.current_skip_segment():
            self.engine.seek(segment.end)

    def copy_diagnostics(self, button):
        if not self.active or not button.get_sensitive():
            return
        status = self.status
        safe = replace(
            status,
            codec=_diagnostic_token(status.codec, r"video/[a-z0-9-]{1,40}"),
            profile=_diagnostic_token(status.profile),
            transfer=_diagnostic_token(status.transfer),
            primaries=_diagnostic_token(status.primaries),
            decoder=_diagnostic_token(status.decoder),
        )
        lines = ["Limegrove video diagnostics"]
        if self.item and PID.fullmatch(self.item.pid):
            lines.append(f"Programme PID {self.item.pid}")
            if self.stream and PID.fullmatch(self.stream.version_pid):
                lines.append(f"Version PID {self.stream.version_pid}")
        if selector := _SELECTOR_NAMES.get(self._selector):
            lines.append(f"Playback selection · {selector}")
        if fallback := _UHD_FALLBACK_REASONS.get(self._uhd_fallback):
            lines.append(f"UHD fallback · {fallback}")
        lines.extend((self.format_status(safe), f"{status.rendered} frames rendered at sink"))
        if delivery := status.delivery:
            cadence = (
                f" · {delivery.rendered / delivery.seconds:.1f} frames/s at sink"
                if delivery.seconds > 0
                else ""
            )
            lines.append(
                f"Sample at this format {delivery.seconds:.1f} s · {delivery.rendered} frames "
                f"rendered · {delivery.dropped} dropped at sink{cadence}"
            )
            if delivery.video_seconds is not None:
                lines.append(f"Video timestamp advance at sink {delivery.video_seconds:.1f} s")
        if presentation := self.window_presentation.sample:
            rate = presentation.presented / presentation.seconds
            mode = "fullscreen" if self.window.is_fullscreen() else "windowed"
            lines.append(
                f"GTK window updates ({mode}) · {presentation.presented} in "
                f"{presentation.seconds:.1f} s ({rate:.1f} updates/s) · "
                f"{presentation.discarded} discarded"
            )
        decoder_memory = _diagnostic_token(status.decoded_memory)
        if decoder_memory:
            lines.append(f"Decoder buffers {decoder_memory}")
        sink = _diagnostic_token(status.sink_memory)
        sink_format = _diagnostic_token(
            status.sink_format, r"[A-Za-z0-9_]{1,24}(?::0x[0-9A-Fa-f]{1,16})?"
        )
        if sink:
            lines.append(
                f"GTK input {sink} · {sink_format}" if sink_format else f"GTK input {sink}"
            )
        renderer = Gtk.Native.get_renderer(self.window)
        if renderer is not None and (renderer_name := _diagnostic_token(renderer.__gtype__.name)):
            lines.append(f"GTK renderer {renderer_name}")
        if status.dash_manifest:
            lines.extend(self.format_dash_manifest(status.dash_manifest))
        if status.dash_initialization:
            lines.append(self.format_dash_initialization(status.dash_initialization))
            protection = status.dash_fragment_protection
            lines.append(
                "First DASH fragment on HEVC input · "
                + {
                    True: "protection signal observed",
                    False: "no protection signal observed",
                    None: "metadata unavailable",
                }[protection]
            )
        lines.append("Physical display HDR mode unmeasured")
        content = Gdk.ContentProvider.new_for_value(GObject.Value(str, "\n".join(lines)))
        if button.get_clipboard().set_content(content):
            self.window.toast("Video diagnostics copied")

    @staticmethod
    def format_dash_manifest(manifest):
        kind = "dynamic" if manifest.dynamic else "static"
        protection = (
            "ContentProtection declared"
            if manifest.protection is Protection.PROTECTED
            else "no ContentProtection declaration"
        )
        lines = [f"Initial DASH manifest · {kind} · {protection}"]
        video = max(
            (rep for rep in manifest.representations if rep.kind == "video" and rep.height),
            key=lambda rep: (rep.height, rep.width or 0, rep.bandwidth or 0),
            default=None,
        )
        if video:
            size = f"{video.width}×{video.height}" if video.width else f"{video.height}p"
            codec = video.video_profile or ", ".join(c.partition(".")[0] for c in video.codecs)
            fps = f"{video.frame_rate:g} fps" if video.frame_rate else None
            lines.append(
                " · ".join(
                    field
                    for field in (
                        "Highest listed video",
                        size,
                        codec,
                        video.color_primaries,
                        video.transfer,
                        fps,
                    )
                    if field
                )
            )
        return lines

    @staticmethod
    def format_dash_initialization(report):
        protection = (
            "protection signalled"
            if report["protection_signalled"]
            else "no protection signal observed"
        )
        fields = (
            "First observed HEVC DASH initialization",
            f"{report['width']}×{report['height']}",
            report["profile"],
            f"{report['bit_depth']}-bit" if report["bit_depth"] else None,
            report["color_primaries"],
            report["transfer"],
            protection,
        )
        return " · ".join(field for field in fields if field)

    @staticmethod
    def format_time(seconds):
        hours, rest = divmod(max(0, int(seconds)), 3600)
        minutes, seconds = divmod(rest, 60)
        return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"

    @staticmethod
    def format_status(status, *, brief=False):
        if not status.width or not status.height:
            return "No video format reported"
        info = [f"{status.width}×{status.height}"]
        if not brief:
            if status.codec:
                info.append(status.codec)
            if status.profile:
                info.append(status.profile)
            if status.bit_depth:
                info.append(f"{status.bit_depth}-bit")
        if status.transfer and status.transfer != "unknown":
            transfer = {"arib-std-b67": "HLG", "smpte2084": "PQ"}.get(
                status.transfer, status.transfer.upper()
            )
            info.append(f"{transfer} to SDR" if status.tone_mapped else f"{transfer} received")
        if status.primaries and not brief:
            info.append(status.primaries.upper())
        if status.fps:
            info.append(f"{status.fps:g} fps")
        if status.decoder and not brief:
            info.append(status.decoder)
        if status.dropped is not None and (not brief or status.dropped > 0):
            info.append(f"{status.dropped} frames dropped at sink")
        return " · ".join(info)

    def track_menu(self, icon, label):
        control = Gtk.MenuButton(icon_name=icon, tooltip_text=label, sensitive=False)
        control.update_property([Gtk.AccessibleProperty.LABEL], [label])
        return control

    def track_popover(self, menu, tracks, select, selected, *, can_disable=False):
        popover = Gtk.Popover()
        popover.connect("map", self.fullscreen_interaction_changed)
        popover.connect("unmap", self.fullscreen_interaction_changed)
        entries = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        entries.set_margin_start(8)
        entries.set_margin_end(8)
        entries.set_margin_top(6)
        entries.set_margin_bottom(6)
        options = [("Off", None)] if can_disable else []
        options.extend((track.label, track.index) for track in tracks)
        group = None
        buttons = []
        for label, index in options:
            check = Gtk.CheckButton(label=label)
            if group is None:
                group = check
            else:
                check.set_group(group)
            check.set_active(index == selected)
            buttons.append((check, index))
            entries.append(check)

        def choose(control, index):
            if control.get_active():
                popover.popdown()
                select(index)

        for check, index in buttons:
            check.connect("toggled", choose, index)
        popover.set_child(entries)
        menu.set_popover(popover)
        menu.set_sensitive(bool(tracks))
        description = next((label for label, index in options if index == selected), "")
        menu.update_property([Gtk.AccessibleProperty.DESCRIPTION], [description])

    def refresh_tracks(self, status):
        audio = status.audio_tracks, status.audio_index
        if self.last_audio != audio:
            self.last_audio = audio
            self.track_popover(
                self.audio, status.audio_tracks, self.engine.select_audio, status.audio_index
            )
        subtitles = status.subtitle_tracks, status.subtitle_index
        if self.last_subtitles != subtitles:
            self.last_subtitles = subtitles
            self.track_popover(
                self.subtitles,
                status.subtitle_tracks,
                self.engine.select_subtitle,
                status.subtitle_index,
                can_disable=True,
            )

    def on_video_clicked(self, _gesture, count, _x, _y):
        self._last_control_focus = None
        if self.window.is_fullscreen():
            self.reveal_fullscreen_controls()
        else:
            self.schedule_windowed_cursor_hide()
        self.video.grab_focus()
        if count == 2:
            self.toggle_fullscreen()

    def on_pointer_motion(self, controller, x, y):
        fullscreen = self.window.is_fullscreen()
        if fullscreen != (controller.get_widget() is self.page):
            return
        # Ignore duplicate positions and accumulate subpixel motion until the
        # pointer has moved at least one logical pixel along either axis.
        position = self._pointer_position
        if position is not None and abs(x - position[0]) < 1 and abs(y - position[1]) < 1:
            return

        self._pointer_position = (x, y)
        if fullscreen:
            self.reveal_fullscreen_controls()
        else:
            self.schedule_windowed_cursor_hide()

    def on_windowed_pointer_leave(self, *_args):
        if not self.window.is_fullscreen():
            self._pointer_position = None
            self.reset_windowed_cursor()

    def reset_windowed_cursor(self):
        if self._windowed_cursor_hide_source:
            GLib.source_remove(self._windowed_cursor_hide_source)
            self._windowed_cursor_hide_source = 0
        self.picture.set_cursor(None)

    def schedule_windowed_cursor_hide(self):
        self.reset_windowed_cursor()
        self._windowed_cursor_hide_source = GLib.timeout_add(
            _PLAYER_IDLE_MS, self.hide_windowed_cursor
        )

    def hide_windowed_cursor(self):
        self._windowed_cursor_hide_source = 0
        self.picture.set_cursor_from_name("none")
        return GLib.SOURCE_REMOVE

    def reveal_fullscreen_controls(self, *, keyboard=False):
        if not self.window.is_fullscreen():
            return
        if self._controls_finish_source:
            GLib.source_remove(self._controls_finish_source)
            self._controls_finish_source = 0
        self.window.set_cursor(None)
        self.controls.set_visible(True)
        self.controls.remove_css_class("controls-hidden")
        self.toolbar.set_reveal_bottom_bars(True)
        self.schedule_controls_hide(keyboard=keyboard)

    def controls_in_use(self):
        return (
            self.controls_pointer.contains_pointer()
            or (self.skip_button.get_mapped() and self.skip_pointer.contains_pointer())
            or any(
                popover is not None and popover.get_mapped()
                for popover in (
                    self.audio.get_popover(),
                    self.subtitles.get_popover(),
                    self.volume_button.get_popup(),
                )
            )
        )

    def fullscreen_interaction_changed(self, *_args):
        if self.window.is_fullscreen() and self.controls.get_visible():
            if self.controls_in_use():
                self.reveal_fullscreen_controls()
            else:
                self.schedule_controls_hide()

    def schedule_controls_hide(self, *, keyboard=False):
        if self._controls_hide_source:
            GLib.source_remove(self._controls_hide_source)
            self._controls_hide_source = 0
        if (
            self.window.is_fullscreen()
            and self.controls.get_visible()
            and not self.controls.has_css_class("controls-hidden")
            and not self.controls_in_use()
        ):
            idle_ms = _FULLSCREEN_KEYBOARD_IDLE_MS if keyboard else _PLAYER_IDLE_MS
            self._controls_hide_source = GLib.timeout_add(idle_ms, self.hide_controls_if_idle)

    def hide_controls_if_idle(self):
        self._controls_hide_source = 0
        if not self.window.is_fullscreen() or self.controls_in_use():
            return GLib.SOURCE_REMOVE
        self.window.set_cursor_from_name("none")
        self.controls.add_css_class("controls-hidden")
        self._controls_finish_source = GLib.timeout_add(
            _FULLSCREEN_CONTROLS_FADE_MS, self.finish_hiding_controls
        )
        return GLib.SOURCE_REMOVE

    def finish_hiding_controls(self):
        self._controls_finish_source = 0
        if not self.window.is_fullscreen():
            return GLib.SOURCE_REMOVE
        if self.controls_in_use():
            self.reveal_fullscreen_controls()
            return GLib.SOURCE_REMOVE
        focus = self.window.get_focus()
        if focus is not None and focus.is_ancestor(self.controls):
            self._last_control_focus = focus.weak_ref()
            self.video.grab_focus()
        self.toolbar.set_reveal_bottom_bars(False)
        self.controls.set_visible(False)
        return GLib.SOURCE_REMOVE

    def on_timeline_changed(self, _timeline, _scroll, position):
        if self.active and self.item and not self.updating:
            return not self.engine.seek(min(self.status.duration, max(0, position)))
        return True

    def toggle_pause(self, *_args):
        if not self.active:
            return
        if self.status.paused:
            self.engine.resume()
        else:
            self.engine.pause()

    def toggle_fullscreen(self, *_args):
        if self.window.navigation.get_visible_page() is self.page:
            if self.window.is_fullscreen():
                self.window.unfullscreen()
            else:
                self.window.fullscreen()

    def fullscreen_changed(self, *_args):
        fullscreen = self.window.is_fullscreen()
        self._last_control_focus = None
        self._pointer_position = None
        self.reset_windowed_cursor()
        if self._controls_hide_source:
            GLib.source_remove(self._controls_hide_source)
            self._controls_hide_source = 0
        if self._controls_finish_source:
            GLib.source_remove(self._controls_finish_source)
            self._controls_finish_source = 0
        self.window_presentation.reset()
        self.window.navigation.set_pop_on_escape(not fullscreen)
        self.header.set_visible(not fullscreen)
        self.toolbar.set_extend_content_to_bottom_edge(fullscreen)
        self.controls.remove_css_class("controls-hidden")
        self.controls.set_visible(True)
        self.toolbar.set_reveal_bottom_bars(True)
        self.window.set_cursor(None)
        self.fullscreen_button.set_icon_name(
            "view-restore-symbolic" if fullscreen else "view-fullscreen-symbolic"
        )
        label = "Leave Fullscreen" if fullscreen else "Fullscreen"
        self.fullscreen_button.set_tooltip_text(label)
        self.fullscreen_button.update_property([Gtk.AccessibleProperty.LABEL], [label])
        if fullscreen:
            self.controls.add_css_class("osd")
            # Give playback shortcuts focus when entering from the fullscreen button.
            self.video.grab_focus()
            self.schedule_controls_hide()
        else:
            self.controls.remove_css_class("osd")
            if self.windowed_pointer.contains_pointer():
                self.schedule_windowed_cursor_hide()

    def on_fullscreen_key(self, _controller, keyval, _keycode, state):
        if not self.window.is_fullscreen():
            return False
        modifiers = state & Gtk.accelerator_get_default_mod_mask() & ~Gdk.ModifierType.SHIFT_MASK
        tab = keyval in (Gdk.KEY_Tab, Gdk.KEY_ISO_Left_Tab) and not modifiers
        focus = self.window.get_focus()
        self.reveal_fullscreen_controls(
            keyboard=tab or (focus is not None and focus.is_ancestor(self.controls))
        )
        if tab and focus is self.video and self._last_control_focus is not None:
            control = self._last_control_focus()
            self._last_control_focus = None
            if (
                control is not None
                and control.is_ancestor(self.controls)
                and control.get_mapped()
                and control.grab_focus()
            ):
                self.window.set_focus_visible(True)
                return True
        return False

    def leave_fullscreen_key(self, _controller, keyval, _keycode, state):
        if (
            keyval == Gdk.KEY_Escape
            and not state & Gtk.accelerator_get_default_mod_mask()
            and self.window.is_fullscreen()
        ):
            self.window.unfullscreen()
            return True
        return False

    def keyboard(self, _controller, keyval, _keycode, state):
        if (
            self.window.get_focus() is not self.video
            or not self.active
            or state & Gtk.accelerator_get_default_mod_mask()
        ):
            return False
        if keyval == Gdk.KEY_space:
            self.toggle_pause()
        elif keyval in (Gdk.KEY_Left, Gdk.KEY_Right) and self.item and self.status.duration > 0:
            step = 10 if keyval == Gdk.KEY_Right else -10
            self.engine.seek(
                max(0, min(self.status.duration, self.status.timeline_position + step))
            )
        else:
            return False
        return True
