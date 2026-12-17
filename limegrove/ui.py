"""Native catalogue, discovery, and programme navigation."""

from bisect import bisect_left
from collections import OrderedDict
from concurrent.futures import CancelledError, ThreadPoolExecutor
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from threading import Event

import gi

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk, Pango  # noqa: E402

from . import APP_ID  # noqa: E402
from .bbc import RED_BUTTON, BBCClient, BBCError, Programme, search_reference  # noqa: E402
from .bbc_http import check_cancelled, request_scope  # noqa: E402
from .capabilities import detect_video_capabilities  # noqa: E402
from .identity_store import UHDIdentityStore  # noqa: E402
from .playback import vulkan_sdr_requested  # noqa: E402
from .storage import State  # noqa: E402
from .subtitles import SubtitleError, parse_captions  # noqa: E402

APP_VERSION = Path(__file__).with_name("VERSION").read_text(encoding="utf-8").strip()

ROW_BATCH_SIZE = 10
SECTIONS = (
    ("home", "Home", "go-home-symbolic"),
    ("browse", "Browse", "view-grid-symbolic"),
    ("live", "Live", "media-record-symbolic"),
    ("uhd", "Ultra HD", "video-display-symbolic"),
    ("saved", "Saved", "user-bookmarks-symbolic"),
)
CATEGORY_ICONS = {
    "drama-and-soaps": "limegrove-theatre-symbolic",
    "films": "limegrove-film-symbolic",
    "comedy": "face-laugh-symbolic",
    "documentaries": "camera-video-symbolic",
    "sport": "limegrove-football-symbolic",
    "news": "limegrove-news-symbolic",
    "entertainment": "starred-symbolic",
    "music": "audio-x-generic-symbolic",
    "food": "limegrove-cutlery-symbolic",
    "lifestyle": "user-home-symbolic",
    "history": "document-open-recent-symbolic",
    "science-and-nature": "emoji-nature-symbolic",
    "arts": "applications-graphics-symbolic",
    "archive": "package-x-generic-symbolic",
}
CHANNEL_BADGES = {
    "BBC One": "1",
    "BBC Two": "2",
    "BBC Three": "3",
    "BBC Four": "4",
    "CBBC": "CBBC",
    "CBeebies": "CBeebies",
    "BBC Scotland": "Scotland",
    "BBC News": "News",
    "BBC Parliament": "Parliament",
    "BBC ALBA": "ALBA",
    "S4C": "S4C",
}
STYLES = """
.catalogue-card { padding: 0; border-radius: 12px; }
.programme-art { border-radius: 12px; background: var(--card-bg-color); }
.catalogue-card .programme-art { border-top-right-radius: 0; border-bottom-right-radius: 0; }
.programme-copy { padding: 8px 12px 12px; }
.discovery-tile { padding: 12px; border-radius: 12px; }
.live-tile { min-height: 80px; }
.channel-badge {
  background: alpha(currentColor, 0.10);
  border-radius: 8px;
  min-width: 34px;
  min-height: 32px;
  padding: 0 8px;
  font-weight: bold;
}
.detail-play { min-width: 108px; min-height: 40px; padding-top: 0; padding-bottom: 0; }
button.detail-action, menubutton.detail-action > button {
  min-width: 40px;
  min-height: 40px;
  padding: 0;
}
.background-playback { padding: 6px 12px; }
.player-video { background: black; }
.programme-captions {
  background: black;
  color: white;
  min-height: 3.3em;
  padding: 4px 16px;
  font-size: 1.2em;
}
.player-controls { padding: 8px 12px 12px; }
.player-controls { transition: opacity 180ms ease; }
.player-controls.controls-hidden { opacity: 0; }
"""


def icon_button(icon, label, callback):
    button = Gtk.Button(icon_name=icon, tooltip_text=label)
    button.update_property([Gtk.AccessibleProperty.LABEL], [label])
    button.connect("clicked", callback)
    return button


def button(label, callback, style=""):
    widget = Gtk.Button(label=label)
    if style:
        widget.add_css_class(style)
    widget.connect("clicked", callback)
    return widget


def heading(text, style="title-2"):
    widget = Gtk.Label(label=text, xalign=0, wrap=True, accessible_role=Gtk.AccessibleRole.HEADING)
    widget.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    widget.add_css_class(style)
    widget.update_property([Gtk.AccessibleProperty.LEVEL], [1 if style == "title-1" else 2])
    return widget


def copy(text, *, style="", lines=0):
    widget = Gtk.Label(label=text, xalign=0, selectable=False)
    if lines:
        widget.set_ellipsize(Pango.EllipsizeMode.END)
        widget.set_lines(lines)
    widget.set_wrap(True)
    widget.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    if style:
        widget.add_css_class(style)
    return widget


def clear(box):
    while child := box.get_first_child():
        box.remove(child)


def watch_scroll(widget, update):
    """Coalesce scroll and allocation changes while a widget is on screen."""
    handlers = []
    source = 0

    def changed(adjustment):
        nonlocal source
        if not source:
            source = GLib.idle_add(dispatch, adjustment)

    def dispatch(adjustment):
        nonlocal source
        source = 0
        if widget.get_mapped():
            update(adjustment)
        return GLib.SOURCE_REMOVE

    def mapped(_widget):
        scroll = widget.get_ancestor(Gtk.ScrolledWindow)
        if scroll is not None:
            adjustment = scroll.get_vadjustment()
            for signal in ("changed", "value-changed"):
                handlers.append((adjustment, adjustment.connect(signal, changed)))
            changed(adjustment)

    def unmapped(_widget):
        nonlocal source
        for adjustment, handler in handlers:
            adjustment.disconnect(handler)
        handlers.clear()
        if source:
            GLib.source_remove(source)
            source = 0

    widget.connect("map", mapped)
    widget.connect("unmap", unmapped)
    if widget.get_mapped():
        mapped(widget)
    return changed


def scrolled_content(max_width=1140):
    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
    body.set_margin_start(18)
    body.set_margin_end(18)
    body.set_margin_top(18)
    body.set_margin_bottom(24)
    clamp = Adw.Clamp(maximum_size=max_width, tightening_threshold=max_width - 160, child=body)
    scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, child=clamp)
    return scroll, body


def notice(box, title, description, icon, *, retry=None):
    page = Adw.StatusPage(
        title=title, description=GLib.markup_escape_text(description), icon_name=icon
    )
    if retry:
        page.set_child(button("Try Again", retry, "pill"))
    box.append(page)


def loading(box):
    clear(box)
    spinner = Adw.Spinner()
    spinner.set_halign(Gtk.Align.CENTER)
    spinner.set_margin_top(32)
    spinner.set_size_request(32, 32)
    spinner.update_property([Gtk.AccessibleProperty.LABEL], ["Loading"])
    box.append(spinner)


def navigation_page(title, content):
    toolbar = Adw.ToolbarView(content=content)
    toolbar.add_top_bar(Adw.HeaderBar())
    return Adw.NavigationPage(title=title, child=toolbar)


def programme_reference(item, kind="episode"):
    return Programme(item.pid, item.title, image_url=item.image_url or "", kind=kind)


def availability_text(iso_date):
    if not iso_date:
        return ""
    try:
        local_date = datetime.fromisoformat(iso_date).astimezone()
    except ValueError:
        return ""
    return local_date.strftime("Available until %d %B %Y")


class ContinueList:
    """Three recent items on Home or the paged Continue Watching list."""

    def __init__(self, window, body, *, full=False):
        self.window = window
        self.body = body
        self.full = full
        self.entries = []
        self.rows = None
        self.active = None
        self.request = 0

    def refresh(self):
        self.request += 1
        request = self.request

        def loaded(entries):
            if request == self.request and (not self.full or self.window.full_history is self):
                self.render(entries)

        def failed(_message):
            if request != self.request or (self.full and self.window.full_history is not self):
                return
            if self.full and self.rows is None:
                clear(self.body)
                notice(
                    self.body,
                    "Couldn’t Load Continue Watching",
                    "Try again later.",
                    "dialog-error-symbolic",
                    retry=lambda *_args: self.refresh(),
                )
            else:
                self.window.toast("Couldn’t refresh Continue Watching.")

        limit = -1 if self.full else 4
        self.window.state_job(lambda state: state.continue_watching(limit=limit), loaded, failed)

    def current_pid(self):
        item = self.window.player.item
        return item.pid if self.window.playback_open and item else None

    def make_row(self, entry):
        active = self.current_pid() == entry.pid
        subtitle = f"Resume at {self.window.player.format_time(entry.position)}"
        if active:
            subtitle += " · Stop playback to forget progress"
        row = Adw.ActionRow(
            title=GLib.markup_escape_text(entry.title),
            subtitle=subtitle,
            title_lines=2,
            activatable=True,
        )
        forget = icon_button(
            "list-remove-symbolic",
            f"Forget Progress for {entry.title}",
            lambda control: self.forget(control, entry),
        )
        forget.set_valign(Gtk.Align.CENTER)
        forget.add_css_class("flat")
        forget.set_sensitive(not active)
        row.add_suffix(forget)
        row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        row.connect(
            "activated", lambda _row: self.window.open_programme(programme_reference(entry))
        )
        return row

    def render(self, entries):
        if self.rows is None:
            clear(self.body)
            if self.full:
                self.empty = Adw.StatusPage(
                    title="Nothing to Continue", icon_name="video-x-generic-symbolic"
                )
                self.body.append(self.empty)
                self.entries[:] = entries
                self.rows = self.window.incremental_rows(
                    self.body,
                    self.entries,
                    lambda rows, item: rows.append(self.make_row(item)),
                    dynamic=True,
                )
            else:
                header = Gtk.Box(spacing=6)
                title = heading("Continue Watching")
                title.set_hexpand(True)
                header.append(title)
                self.more = button("Show All", self.window.open_history, "flat")
                self.more.update_property(
                    [Gtk.AccessibleProperty.LABEL], ["Show All Unfinished Episodes"]
                )
                header.append(self.more)
                self.body.append(header)
                self.rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
                self.rows.add_css_class("boxed-list")
                self.body.append(self.rows)
        if self.full:
            self.empty.set_visible(not entries)
        else:
            self.body.set_visible(bool(entries))
            self.more.set_visible(len(entries) > 3)
            entries = entries[:3]

        # Only reconcile already exposed rows. Preserve keyboard focus and the
        # list's scroll adjustment when forgetting an episode deep in history.
        focus = self.window.get_focus()
        focus_index = None
        existing = {}
        for index, item in enumerate(self.entries):
            row = self.rows.get_row_at_index(index)
            if row is None:
                break
            existing[item] = row
            if focus and (focus is row or focus.is_ancestor(row)):
                focus_index = index
        count = max(ROW_BATCH_SIZE, len(existing)) if self.full else 3
        if self.full and len(existing) == len(self.entries) and len(entries) > count:
            # An already full viewport may have no adjustment change to signal.
            count += ROW_BATCH_SIZE
        active = self.current_pid()
        keep = set(entries[:count])
        for item, row in existing.items():
            if item not in keep or (self.active == item.pid) != (active == item.pid):
                self.rows.remove(row)
        self.entries[:] = entries
        self.active = active
        for index, item in enumerate(entries[:count]):
            row = existing.get(item)
            if not row or not row.get_parent():
                self.rows.insert(self.make_row(item), index)
            elif row.get_index() != index:
                self.rows.remove(row)
                self.rows.insert(row, index)
        if focus_index is not None and not focus.get_mapped():
            if entries:
                self.rows.get_row_at_index(min(focus_index, len(entries) - 1)).grab_focus()
            else:
                self.window.navigation.get_visible_page().child_focus(Gtk.DirectionType.TAB_FORWARD)

    def forget(self, control, entry):
        window = self.window
        if not control.get_sensitive() or self.current_pid() == entry.pid:
            return
        if control.has_focus():
            control.get_ancestor(Adw.ActionRow).grab_focus()
        control.set_sensitive(False)

        def failed(_message):
            control.set_sensitive(self.current_pid() != entry.pid)
            window.toast("Couldn’t forget viewing progress.")

        def undo(_toast):
            if self.current_pid() == entry.pid:
                window.toast("This episode is open in the player.")
                return
            window.state_job(
                lambda state: state.restore_progress(entry),
                lambda _restored: window.refresh_continue(),
            )

        def removed(changed):
            window.refresh_continue()
            if changed:
                toast = Adw.Toast(title="Viewing progress forgotten", button_label="Undo")
                toast.connect("button-clicked", undo)
                window.overlay.add_toast(toast)
            else:
                control.set_sensitive(self.current_pid() != entry.pid)

        window.state_job(lambda state: state.forget_progress(entry), removed, failed)


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, application, client, state_factory, identity_store):
        super().__init__(
            application=application,
            default_width=1050,
            default_height=780,
            width_request=360,
            height_request=360,
        )
        self.client = client
        self.identity_store = identity_store
        self.identity_saved = False
        self.identity_busy = False
        self.identity_error = None
        self.identity_controls = None
        self.identity_picker = None
        self.identity_cancellable = Gio.Cancellable()
        self.uhd_description = None
        self.work = ThreadPoolExecutor(max_workers=4, thread_name_prefix="catalogue")
        self.search_work = ThreadPoolExecutor(max_workers=2, thread_name_prefix="search")
        self.playback_work = ThreadPoolExecutor(max_workers=2, thread_name_prefix="playback")
        self.caption_work = ThreadPoolExecutor(max_workers=1, thread_name_prefix="captions")
        self.play_cancel = Event()
        self.play_pending = None
        self.caption_pending = None
        self.storage = ThreadPoolExecutor(max_workers=1, thread_name_prefix="state")
        self.state_factory = state_factory
        self._state = None
        self.vulkan_sdr = True
        self.images = ThreadPoolExecutor(max_workers=4, thread_name_prefix="artwork")
        self.artwork_cache = OrderedDict()
        self.artwork_requests = {}
        self.closed = False
        self.play_generation = 0
        self.playback_open = False
        self.playback_confirmed = False
        self.licence_saved = None
        self.licence_controls = None
        self.confirmation_dialog = None
        self.pending_confirmation = None
        self.full_history = None
        self.saved_entries = None
        self.live_specials_source = 0
        self.live_specials_request = None
        self.live_specials = ()
        self.compact_layout = False
        self.catalogue_grids = []
        self.loaded = set()
        self.bodies = {}

        self.navigation = Adw.NavigationView()
        self.stack = Adw.ViewStack(enable_transitions=True)
        self.header = Adw.HeaderBar()
        switcher = Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        self.header.set_title_widget(switcher)
        self.header.pack_start(icon_button("system-search-symbolic", "Search", self.open_search))
        menu = Gio.Menu()
        menu.append("Preferences", "win.preferences")
        menu.append("Keyboard Shortcuts", "win.shortcuts")
        menu.append("About Limegrove", "win.about")
        menu_button = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu)
        menu_button.set_tooltip_text("Main Menu")
        self.header.pack_end(menu_button)

        bottom_switcher = Adw.ViewSwitcherBar(stack=self.stack)
        compact = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 735sp"))

        def compact_changed(enabled):
            self.compact_layout = enabled
            self.header.set_title_widget(None if enabled else switcher)
            bottom_switcher.set_reveal(enabled)
            active_grids = []
            for grid_ref in self.catalogue_grids:
                grid = grid_ref()
                if grid is not None:
                    grid.set_min_children_per_line(1 if enabled else 2)
                    active_grids.append(grid_ref)
            self.catalogue_grids = active_grids

        compact.connect("apply", lambda _breakpoint: compact_changed(True))
        compact.connect("unapply", lambda _breakpoint: compact_changed(False))
        self.add_breakpoint(compact)

        for key, label, icon in SECTIONS:
            scroll, body = scrolled_content(max_width=1000) if key == "live" else scrolled_content()
            if key == "browse":
                catalogue = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
                scroll, self.browse_search = self.search_content(scroll, body, catalogue=catalogue)
                body = catalogue
            self.bodies[key] = body
            if key == "home":
                self.continue_body = Gtk.Box(
                    orientation=Gtk.Orientation.VERTICAL, spacing=12, visible=False
                )
                body.append(self.continue_body)
                self.home_history = ContinueList(self, self.continue_body)
                self.featured_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
                body.append(self.featured_body)
            elif key == "live":
                self.live_channels_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
                self.live_specials_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
                body.append(self.live_channels_body)
                body.append(self.live_specials_body)
            self.stack.add_titled_with_icon(scroll, key, label, icon)

        toolbar = Adw.ToolbarView(content=self.stack)
        toolbar.add_top_bar(self.header)
        toolbar.add_bottom_bar(bottom_switcher)
        self.root_page = Adw.NavigationPage(title="Limegrove", child=toolbar)
        self.navigation.add(self.root_page)
        from .player_view import PlayerView

        self.player = PlayerView(self)
        self.navigation.add(self.player.page)
        self.player.page.connect("hiding", self.player_hiding)
        shell = Adw.ToolbarView(content=self.navigation, bottom_bar_style=Adw.ToolbarStyle.RAISED)
        shell.add_bottom_bar(self.background_playback_controls())
        self.overlay = Adw.ToastOverlay(child=shell)
        self.set_content(self.overlay)
        self.navigation.connect("notify::visible-page", self.navigation_changed)
        self.stack.connect("notify::visible-child-name", self.section_changed)
        self.connect("close-request", self.on_close)
        self.install_actions()
        self.identity_startup = self.change_uhd_identity(
            partial(self.identity_store.load, self.identity_cancellable)
        )

        def state_loaded(result):
            self.vulkan_sdr, confirmed = result
            self.licence_loaded(confirmed)

        def state_failed(message):
            self.licence_loaded(False)
            self.toast(message)

        self.state_job(
            lambda state: (state.vulkan_sdr(), state.tv_licence_confirmed()),
            state_loaded,
            state_failed,
        )
        self.refresh_continue()
        self.section_changed()

    def install_actions(self):
        callbacks = {
            "search": (self.open_search, ["<Control>f"]),
            "preferences": (self.preferences, ["<Control>comma"]),
            "shortcuts": (self.shortcuts, ["<Control>question"]),
            "about": (self.about, []),
            "play-pause": (self.player.toggle_pause, ["AudioPlay"]),
            "fullscreen": (self.player.toggle_fullscreen, ["F11"]),
        }
        for name, (callback, accelerators) in callbacks.items():
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _action, _value, cb=callback: cb())
            self.add_action(action)
            if accelerators:
                self.get_application().set_accels_for_action(f"win.{name}", accelerators)

    def submit(self, job, success, failure, *, denied=None, executor=None):
        if self.closed:
            return
        result = (executor or self.work).submit(job)

        def done(future):
            def receive():
                if not self.closed:
                    try:
                        value = future.result()
                    except CancelledError:
                        pass
                    except BBCError as error:
                        handler = (
                            denied if denied is not None and error.status in {401, 403} else failure
                        )
                        handler(str(error))
                    except Exception:
                        failure("Limegrove could not complete this request.")
                    else:
                        success(value)
                return GLib.SOURCE_REMOVE

            GLib.idle_add(receive)

        result.add_done_callback(done)
        return result

    def state_job(self, job, success=None, failure=None):
        def run():
            if self._state is None:
                self._state = self.state_factory()
            return job(self._state)

        return self.submit(
            run,
            success or (lambda _value: None),
            failure or (lambda _message: self.toast("Couldn’t update local viewing data.")),
            executor=self.storage,
        )

    def toast(self, text):
        self.overlay.add_toast(Adw.Toast(title=text))

    def artwork(self, item, *, width=128, watch=None):
        frame = Gtk.AspectFrame(
            ratio=16 / 9, obey_child=False, accessible_role=Gtk.AccessibleRole.PRESENTATION
        )
        frame.add_css_class("programme-art")
        frame.set_overflow(Gtk.Overflow.HIDDEN)
        frame.set_size_request(width, round(width * 9 / 16))

        picture = Gtk.Picture(content_fit=Gtk.ContentFit.COVER)
        placeholder = Gtk.Image.new_from_icon_name("video-x-generic-symbolic")
        placeholder.add_css_class("dim-label")
        placeholder.set_pixel_size(32)
        view = Gtk.Overlay(child=picture)
        view.add_overlay(placeholder)
        view.set_can_target(False)
        frame.set_child(view)
        key = None

        def show(texture):
            picture.set_paintable(texture)
            placeholder.set_visible(texture is None)

        def unmapped(*_args):
            nonlocal key
            if key in self.artwork_requests:
                future, listeners = self.artwork_requests[key]
                listeners.discard(show)
                if not listeners and future.cancel():
                    del self.artwork_requests[key]
            key = None
            show(None)

        def mapped(*_args):
            nonlocal key
            if self.closed or not frame.get_mapped() or not (item.image_url or item.uhd):
                return
            pixels = width * frame.get_scale_factor()
            requested = (item.image_url or item.pid, pixels)
            if requested == key:
                return
            unmapped()
            key = requested
            if key in self.artwork_cache:
                self.artwork_cache.move_to_end(key)
                show(self.artwork_cache[key])
            else:
                self.request_artwork(key, item, pixels, show)

        if watch is None:
            frame.connect("map", mapped)
        else:
            watch((mapped, unmapped))
        frame.connect("unmap", unmapped)
        frame.connect("notify::scale-factor", lambda *_: mapped() if key else None)
        return frame

    def request_artwork(self, key, item, width, show):
        if key in self.artwork_requests:
            self.artwork_requests[key][1].add(show)
            return

        def decode():
            data = self.client.fetch_artwork(item)
            if not data:
                return None
            stream = Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(data))
            return GdkPixbuf.Pixbuf.new_from_stream_at_scale(stream, width, -1, True, None)

        future = self.images.submit(decode)
        self.artwork_requests[key] = future, {show}

        def receive():
            request = self.artwork_requests.get(key)
            if not self.closed and request is not None and request[0] is future:
                _future, listeners = self.artwork_requests.pop(key)
                try:
                    pixbuf = future.result()
                except BBCError, CancelledError, GLib.Error:
                    pass
                else:
                    if pixbuf is not None:
                        texture = Gdk.Texture.new_for_pixbuf(pixbuf)
                        self.artwork_cache[key] = texture
                        if len(self.artwork_cache) > 96:
                            self.artwork_cache.popitem(last=False)
                        for listener in listeners:
                            listener(texture)
            return GLib.SOURCE_REMOVE

        future.add_done_callback(lambda _future: GLib.idle_add(receive))

    def card(self, item, watch=None):
        panel = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, accessible_role=Gtk.AccessibleRole.PRESENTATION
        )
        panel.append(self.artwork(item, width=156, watch=watch))
        details = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=3, hexpand=True, valign=Gtk.Align.CENTER
        )
        details.add_css_class("programme-copy")
        title = copy(item.title, style="heading", lines=2)
        title.set_max_width_chars(26)
        details.append(title)
        if item.subtitle:
            subtitle = copy(item.subtitle, style="dim-label", lines=2)
            subtitle.set_max_width_chars(26)
            details.append(subtitle)
        if item.uhd:
            details.append(copy("Listed in Ultra HD", style="caption"))
        panel.append(details)
        control = Gtk.Button(child=panel, hexpand=True, valign=Gtk.Align.START)
        title_and_episode = (
            f"{item.title}, {item.subtitle}"
            if item.subtitle and item.subtitle != item.title
            else item.title
        )
        control.update_property(
            [Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.DESCRIPTION],
            [title_and_episode, "Listed in Ultra HD" if item.uhd else ""],
        )
        control.add_css_class("catalogue-card")
        control.add_css_class("card")
        control.connect("clicked", lambda _button: self.open_programme(item))
        return control

    def grid(self, box, items, *, load_page=None, next_page=None):
        grid = Gtk.FlowBox(
            homogeneous=True,
            selection_mode=Gtk.SelectionMode.NONE,
            min_children_per_line=1 if self.compact_layout else 2,
            max_children_per_line=2,
            row_spacing=12,
            column_spacing=12,
        )
        self.catalogue_grids.append(grid.weak_ref())
        box.append(grid)
        batch_size = 24
        index = batch_size
        seen = set()
        images = []
        visible = set()

        def update_artwork(adjustment):
            # FlowBox cells stay mapped even outside the viewport. Locate the
            # visible rows plus one screen of prefetch on either side.
            nonlocal visible
            viewport = adjustment.get_page_size()
            if not images or viewport <= 0:
                return
            content = grid.get_ancestor(Gtk.Viewport).get_child()

            def top(index):
                cell = grid.get_child_at_index(index)
                return cell.compute_bounds(content)[1].get_y()

            indices = range(len(images))
            y = adjustment.get_value()
            start = bisect_left(indices, y - viewport, key=top)
            end = bisect_left(indices, y + 2 * viewport, key=top)
            current = set(range(max(0, start - 2), end))
            for i in visible - current:
                images[i][1]()
            for i in sorted(current - visible):
                images[i][0]()
            visible = current

        grid.connect("unmap", lambda *_: visible.clear())
        watch_scroll(grid, update_artwork)

        def append(entries):
            first = None
            for item in entries:
                if item.pid in seen:
                    continue
                seen.add(item.pid)
                card = self.card(item, images.append)
                grid.append(Gtk.FlowBoxChild(child=card, focusable=False))
                if first is None:
                    first = card
            return first

        append(items[:index])
        if index >= len(items) and next_page is None:
            return

        scroll = box.get_ancestor(Gtk.ScrolledWindow)
        adjustment = scroll.get_vadjustment()
        page = box.get_ancestor(Adw.NavigationPage)
        pending = None
        empty_pages = 0
        focus_after_load = False
        feedback = copy("", style="dim-label")
        feedback.set_visible(False)
        box.append(feedback)
        spinner = Adw.Spinner(halign=Gtk.Align.CENTER, visible=False)
        spinner.update_property([Gtk.AccessibleProperty.LABEL], ["Loading Programmes"])
        box.append(spinner)

        def current():
            if grid.get_parent() is not box:
                return False
            stack = self.navigation.get_navigation_stack()
            return any(stack.get_item(i) is page for i in range(stack.get_n_items()))

        def failure(message):
            nonlocal pending
            pending = None
            if current():
                spinner.set_visible(False)
                feedback.set_label(message)
                feedback.set_visible(True)
                more.update_property([Gtk.AccessibleProperty.DESCRIPTION], [message])
                more.set_sensitive(True)
                more.set_visible(True)

        def loaded(result):
            nonlocal next_page, pending, empty_pages
            pending = None
            if not current():
                return
            entries, following = result
            if following is not None and following <= next_page:
                failure("The BBC returned a category page that did not advance.")
                return
            next_page = following
            first = append(entries)
            empty_pages = empty_pages + 1 if first is None else 0
            if first is not None and focus_after_load and grid.get_mapped():
                if self.get_focus() in (more, None):
                    first.grab_focus()
            spinner.set_visible(False)
            more.set_visible(first is None and following is not None and empty_pages >= 8)
            if more.get_visible():
                feedback.set_label("No new programmes on these pages.")
                feedback.set_visible(True)
                more.set_sensitive(True)
            elif following is not None:
                queue_check(adjustment)
            elif following is None and not seen:
                notice(box, "No Programmes", "Try another collection.", "video-x-generic-symbolic")

        def request(*_args):
            nonlocal pending, focus_after_load
            if pending is not None or next_page is None or not grid.get_mapped():
                return
            focus_after_load = more.has_focus()
            feedback.set_visible(False)
            more.reset_property(Gtk.AccessibleProperty.DESCRIPTION)
            more.set_sensitive(False)
            spinner.set_visible(True)
            pending = self.submit(partial(load_page, next_page), loaded, failure)

        def manual_request(*_args):
            nonlocal empty_pages
            empty_pages = 0
            request()

        more = button("Load More", manual_request)
        more.set_halign(Gtk.Align.CENTER)
        more.set_visible(False)
        box.append(more)

        def check(adjustment):
            nonlocal index
            viewport = adjustment.get_page_size()
            if (
                not grid.get_mapped()
                or self.navigation.get_visible_page() is not page
                or viewport <= 0
                or adjustment.get_upper() - adjustment.get_value() - viewport > viewport / 2
            ):
                return GLib.SOURCE_REMOVE
            if index < len(items):
                append(items[index : index + batch_size])
                index += batch_size
            elif not more.get_visible():
                request()
            return GLib.SOURCE_REMOVE

        queue_check = watch_scroll(grid, check)

        def unmapped(*_args):
            nonlocal pending
            if pending is not None and pending.cancel():
                pending = None
                spinner.set_visible(False)
                more.set_sensitive(True)

        grid.connect("unmap", unmapped)

    def incremental_rows(self, box, entries, add_row, *, dynamic=False):
        """Append a screenful at a time inside the page's existing scroller."""
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        rows.add_css_class("boxed-list")

        def append():
            # History can change in place on removal or Undo.
            last = rows.get_last_child()
            start = last.get_index() + 1 if last else 0
            for item in entries[start : start + ROW_BATCH_SIZE]:
                add_row(rows, item)

        def extend(adjustment):
            viewport = adjustment.get_page_size()
            if viewport > 0 and adjustment.get_upper() - adjustment.get_value() <= 1.5 * viewport:
                append()

        append()
        # History may grow beyond its first batch while the page is open.
        if dynamic or len(entries) > ROW_BATCH_SIZE:
            watch_scroll(rows, extend)
        box.append(rows)
        return rows

    def section_changed(self, *_args):
        key = self.stack.get_visible_child_name()
        self.refresh_live_specials()
        if key is None or (key in self.loaded and key != "saved"):
            return
        self.loaded.add(key)
        if key == "saved":
            self.render_saved()
            return
        methods = {
            "home": (self.client.featured, self.render_home),
            "browse": (self.fetch_browse, self.render_browse),
            "live": (self.client.live_channels, self.render_live),
            "uhd": (self.client.uhd, self.render_uhd),
        }
        job, render = methods[key]
        body = (
            self.featured_body
            if key == "home"
            else self.live_channels_body
            if key == "live"
            else self.bodies[key]
        )

        def start(*_args):
            loading(body)
            self.submit(job, render, failed)

        def failed(message):
            clear(body)
            notice(body, "Couldn’t Load Programmes", message, "network-error-symbolic", retry=start)

        start()

    def open_history(self, *_args):
        scroll, body = scrolled_content(max_width=880)
        page = navigation_page("Continue Watching", scroll)
        page.set_tag("history")
        self.full_history = ContinueList(self, body, full=True)
        loading(body)
        self.navigation.push(page)

    def render_home(self, items):
        body = self.featured_body
        clear(body)
        if items:
            body.append(heading("Featured"))
            self.grid(body, items)
        else:
            notice(
                body, "No Featured Programmes", "Try Browse or Search.", "video-x-generic-symbolic"
            )

    def discovery_tiles(self, box, items, activate, icon_for, *, live=False):
        grid = Gtk.FlowBox(
            homogeneous=True,
            selection_mode=Gtk.SelectionMode.NONE,
            min_children_per_line=1,
            max_children_per_line=6 if live else 4,
            row_spacing=12 if live else 8,
            column_spacing=12 if live else 8,
        )
        for item in items:
            panel = Gtk.Box(
                orientation=Gtk.Orientation.VERTICAL,
                spacing=11 if live else 6,
                valign=Gtk.Align.CENTER,
            )
            badge = None
            if live:
                badge = "Red" if item.id == RED_BUTTON else CHANNEL_BADGES.get(item.title)
            if badge:
                marker = Gtk.Label(label=badge, halign=Gtk.Align.CENTER)
                marker.add_css_class("channel-badge")
                panel.append(marker)
            else:
                panel.append(Gtk.Image(icon_name=icon_for(item), pixel_size=32))
            if badge != item.title:
                title = copy(item.title, style="heading")
                title.set_xalign(0.5)
                title.set_justify(Gtk.Justification.CENTER)
                title.set_max_width_chars(16)
                panel.append(title)
            detail = item.event if live else ""
            if detail:
                subtitle = copy(detail, style="dim-label", lines=2)
                subtitle.set_xalign(0.5)
                subtitle.set_justify(Gtk.Justification.CENTER)
                subtitle.set_max_width_chars(16)
                panel.append(subtitle)
            control = Gtk.Button(child=panel, width_request=140)
            control.add_css_class("card")
            control.add_css_class("discovery-tile")
            if live:
                control.add_css_class("live-tile")
            control.update_property(
                [Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.DESCRIPTION],
                [f"Watch {item.title} live" if live else item.title, detail],
            )
            control.connect("clicked", lambda _button, value=item: activate(value))
            grid.append(Gtk.FlowBoxChild(child=control, focusable=False))
        box.append(grid)

    def fetch_browse(self):
        categories = self.client.categories()
        try:
            collections = self.client.collections()
        except BBCError:
            collections = ()
        return categories, collections

    def render_browse(self, result):
        categories, collections = result
        body = self.bodies["browse"]
        clear(body)
        for title, entries, icon_for, activate in (
            (
                "Categories",
                categories,
                lambda item: CATEGORY_ICONS.get(item.id, "view-grid-symbolic"),
                partial(self.open_collection, self.client.category_page, paged=True),
            ),
            (
                "Collections",
                collections,
                lambda _item: "folder-symbolic",
                partial(self.open_collection, self.client.collection),
            ),
        ):
            if entries:
                body.append(heading(title))
                self.discovery_tiles(body, entries, activate, icon_for)
        if not categories and not collections:
            notice(body, "No Collections", "Try searching for a programme.", "view-grid-symbolic")

    def open_collection(self, getter, item, *, paged=False):
        scroll, body = scrolled_content()
        page = navigation_page(item.title, scroll)
        self.navigation.push(page)
        request = None
        detached = False

        def removed(_navigation, popped):
            nonlocal detached
            if popped is page:
                detached = True
                if request is not None:
                    request.cancel()
                self.navigation.disconnect(popped_handler)

        popped_handler = self.navigation.connect("popped", removed)

        def render(result):
            if detached:
                return
            clear(body)
            items, next_page = result if paged else (result, None)
            if items or next_page is not None:
                load_page = partial(getter, item.id) if paged else None
                self.grid(body, items, load_page=load_page, next_page=next_page)
            else:
                notice(body, "No Programmes", "Try another collection.", "view-grid-symbolic")

        def start(*_args):
            nonlocal request
            loading(body)
            request = self.submit(partial(getter, item.id), render, failed)

        def failed(message):
            if detached:
                return
            clear(body)
            notice(body, "Couldn’t Load Programmes", message, "network-error-symbolic", retry=start)

        start()

    def render_live(self, channels):
        body = self.live_channels_body
        clear(body)
        body.append(heading("Live Channels"))
        if channels:
            self.discovery_tiles(
                body, channels, self.play_live, lambda _item: "video-display-symbolic", live=True
            )
        else:
            notice(body, "No Live Channels", "Check again later.", "video-display-symbolic")

    def refresh_live_specials(self):
        if self.live_specials_source:
            GLib.source_remove(self.live_specials_source)
            self.live_specials_source = 0

        def visible():
            return (
                not self.closed
                and self.stack.get_visible_child_name() == "live"
                and self.navigation.get_visible_page() is self.root_page
            )

        if not visible():
            if self.live_specials_request is not None and self.live_specials_request.cancel():
                self.live_specials_request = None
            return GLib.SOURCE_REMOVE

        def render(specials):
            if specials == self.live_specials:
                return
            self.live_specials = specials
            body = self.live_specials_body
            clear(body)
            if specials:
                body.append(heading("Special Streams"))
                self.discovery_tiles(
                    body,
                    specials,
                    self.play_live,
                    lambda _item: "video-display-symbolic",
                    live=True,
                )

        def unexpired(specials):
            now = datetime.now(UTC)
            return tuple(item for item in specials if item.ends_at is None or item.ends_at > now)

        def loaded(specials):
            self.live_specials_request = None
            if not visible():
                return
            specials = unexpired(specials)
            render(specials)
            now = datetime.now(UTC)
            delays = [(item.ends_at - now).total_seconds() for item in specials if item.ends_at]
            delay = max(1, int(min([60, *delays]) * 1000) + 1)
            self.live_specials_source = GLib.timeout_add(delay, refresh)

        def refresh():
            self.live_specials_source = 0
            return self.refresh_live_specials()

        render(unexpired(self.live_specials))
        if self.live_specials_request is None:
            self.live_specials_request = self.submit(
                self.client.live_specials, loaded, lambda _message: loaded(self.live_specials)
            )
        return GLib.SOURCE_REMOVE

    def render_uhd(self, items):
        body = self.bodies["uhd"]
        clear(body)
        body.append(heading("Ultra HD"))
        self.uhd_description = copy("")
        body.append(self.uhd_description)
        self.refresh_uhd_identity()
        if items:
            self.grid(body, items)
        else:
            notice(body, "No Ultra HD Programmes", "Check again later.", "video-display-symbolic")

    def render_saved(self):
        body = self.bodies["saved"]

        def render(items):
            items = tuple(items)
            if items == self.saved_entries:
                return
            self.saved_entries = items
            clear(body)
            if items:
                body.append(heading("Saved Programmes"))
                self.grid(body, [programme_reference(item, "programme") for item in items])
            else:
                notice(
                    body,
                    "No Saved Programmes",
                    "Save a programme to find it here.",
                    "user-bookmarks-symbolic",
                )

        def failed(_message):
            if self.saved_entries is None:
                clear(body)
                notice(
                    body,
                    "Couldn’t Load Saved Programmes",
                    "Try opening Saved again.",
                    "dialog-error-symbolic",
                    retry=lambda _button: self.render_saved(),
                )
            else:
                self.toast("Couldn’t refresh Saved Programmes.")

        self.state_job(lambda state: state.saved(), render, failed)

    def refresh_continue(self):
        if self.navigation.get_visible_page_tag() == "history":
            self.full_history.refresh()
        else:
            self.home_history.refresh()

    def player_hiding(self, _page):
        self.player.checkpoint(force=True)
        if (
            self.navigation.get_visible_page() is self.root_page
            or self.navigation.get_visible_page_tag() == "history"
        ):
            self.refresh_continue()

    def navigation_changed(self, *_args):
        self.refresh_live_specials()
        if self.navigation.get_visible_page_tag() == "history":
            self.refresh_continue()
        elif self.navigation.get_visible_page() is self.root_page:
            self.full_history = None
            self.refresh_continue()
            if self.stack.get_visible_child_name() == "saved":
                self.render_saved()
        if self.navigation.get_visible_page() is not self.player.page and self.is_fullscreen():
            self.unfullscreen()
        self.refresh_background_playback()

    def background_playback_controls(self):
        bar = Gtk.Box(spacing=8, visible=False, accessible_role=Gtk.AccessibleRole.TOOLBAR)
        bar.add_css_class("background-playback")
        bar.update_property([Gtk.AccessibleProperty.LABEL], ["Now Playing"])
        self.playback_bar = bar

        content = Gtk.Box(spacing=8)
        content.append(Gtk.Image(icon_name="video-display-symbolic"))
        self.background_title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        content.append(self.background_title)
        open_player = Gtk.Button(child=content, hexpand=True, tooltip_text="Open Player")
        open_player.add_css_class("flat")
        open_player.connect("clicked", self.show_player)
        bar.append(open_player)
        self.background_open = open_player

        pause = icon_button("media-playback-pause-symbolic", "Pause", self.player.toggle_pause)
        pause.connect(
            "notify::tooltip-text",
            lambda control, _prop: control.update_property(
                [Gtk.AccessibleProperty.LABEL], [control.get_tooltip_text()]
            ),
        )
        for name in ("icon-name", "tooltip-text", "sensitive"):
            self.player.pause_button.bind_property(
                name, pause, name, GObject.BindingFlags.SYNC_CREATE
            )
        bar.append(pause)
        bar.append(icon_button("media-playback-stop-symbolic", "Stop Playback", self.stop_playback))
        return bar

    def set_background_title(self, title):
        self.background_title.set_label(title)
        self.background_open.update_property(
            [Gtk.AccessibleProperty.LABEL], [f"Open Player: {title}"]
        )

    def refresh_background_playback(self):
        self.playback_bar.set_visible(
            self.playback_open and self.navigation.get_visible_page() is not self.player.page
        )

    def open_search(self, *_args):
        if self.navigation.get_visible_page_tag() == "search":
            return
        if (
            self.navigation.get_visible_page() is self.root_page
            and self.stack.get_visible_child_name() == "browse"
        ):
            self.browse_search.grab_focus()
            return
        scroll, body = scrolled_content()
        content, search = self.search_content(scroll, body)
        page = navigation_page("Search", content)
        page.set_tag("search")
        self.navigation.push(page)
        search.grab_focus()

    def search_content(self, scroll, body, *, catalogue=None):
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        search = Gtk.SearchEntry(placeholder_text="Search programmes, episodes or a BBC URL")
        search.update_property([Gtk.AccessibleProperty.LABEL], ["Search Programmes"])
        search.set_margin_start(18)
        search.set_margin_end(18)
        search.set_margin_top(12)
        content.append(Adw.Clamp(maximum_size=700, child=search))
        scroll.set_vexpand(True)
        content.append(scroll)
        results = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        views = Gtk.Stack(hhomogeneous=False, vhomogeneous=False)
        if catalogue is not None:
            views.add_named(catalogue, "catalogue")
        views.add_named(results, "results")
        body.append(views)
        body = results
        generation = 0
        source = 0
        pending = None

        def cancel():
            nonlocal generation, source, pending
            generation += 1
            if source:
                GLib.source_remove(source)
                source = 0
            if pending is not None:
                pending.cancel()
                pending = None

        def render(query, items):
            clear(body)
            if items:
                self.grid(body, items)
            else:
                notice(
                    body,
                    "No Results",
                    f"No programmes found for “{query}”.",
                    "system-search-symbolic",
                )

        def changed(*_args):
            nonlocal source
            cancel()
            request = generation
            clear(body)
            query = search.get_text().strip()
            if not query and catalogue is not None:
                views.set_visible_child(catalogue)
                return
            views.set_visible_child(results)
            if not query:
                notice(
                    body,
                    "Search iPlayer",
                    "Enter a title, episode name or BBC link.",
                    "system-search-symbolic",
                )
                return
            scroll.get_vadjustment().set_value(0)
            try:
                reference = search_reference(query)
            except BBCError as error:
                notice(body, "Unsupported Link", str(error), "system-search-symbolic")
                return
            loading(body)

            def success(items):
                if request == generation:
                    render(query, items)

            def failure(message):
                if request == generation:
                    clear(body)
                    notice(
                        body, "Search Unavailable", message, "network-error-symbolic", retry=changed
                    )

            def lookup():
                if reference:
                    try:
                        return (self.client.programme(reference),)
                    except BBCError as error:
                        if not error.unavailable or "://" in reference:
                            raise
                return self.client.search(query)

            def start():
                nonlocal source, pending
                source = 0
                if not self.closed and content.get_root() is not None:
                    pending = self.submit(lookup, success, failure, executor=self.search_work)
                return GLib.SOURCE_REMOVE

            source = GLib.timeout_add(250, start)

        search.connect("notify::text", changed)
        search.connect("activate", changed)
        search.connect("stop-search", lambda entry: entry.set_text(""))
        content.connect("unrealize", lambda _content: cancel())
        changed()
        return content, search

    def open_programme(self, item):
        scroll, body = scrolled_content(max_width=880)
        page = navigation_page(item.title, scroll)
        self.navigation.push(page)
        detached = Event()
        episodes = []
        request = None

        def cancelled():
            return self.closed or (
                detached.is_set() and not (self.playback_open and self.player.episodes is episodes)
            )

        def removed(_navigation, popped):
            if popped is page:
                detached.set()
                if request is not None and cancelled():
                    request.cancel()
                self.navigation.disconnect(popped_handler)

        popped_handler = self.navigation.connect("popped", removed)

        def render(details):
            if detached.is_set():
                return
            page.set_title(details.title)
            clear(body)
            artwork = self.artwork(details, width=300)
            artwork.set_halign(Gtk.Align.START)
            body.append(artwork)
            body.append(heading(details.title, "title-1"))
            summary = " · ".join(
                part
                for part in (
                    details.subtitle,
                    details.duration,
                    availability_text(details.available_until),
                    "Listed in Ultra HD" if details.uhd or item.uhd else "",
                )
                if part
            )
            if summary:
                body.append(copy(summary, style="dim-label"))
            refresh_actions = self.programme_actions(body, details, episodes)
            if details.synopsis:
                body.append(copy(details.synopsis))

            parent = details.pid if details.kind == "programme" else details.parent_pid
            if not parent:
                return
            episode_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
            feedback = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            body.append(episode_body)
            body.append(feedback)

            def partial_episodes(items):
                if not cancelled() and len(items) >= len(episodes):
                    episodes[:] = items
                    if not detached.is_set():
                        refresh_actions()
                return GLib.SOURCE_REMOVE

            def show_list():
                clear(episode_body)
                if episodes:
                    self.episode_list(episode_body, details, episodes)

            def loaded(items):
                if cancelled():
                    return
                episodes[:] = items
                if detached.is_set():
                    return
                refresh_actions()
                show_list()
                clear(feedback)
                if not episodes and details.kind == "programme":
                    notice(
                        feedback,
                        "No Episodes Available",
                        "Check again later.",
                        "video-x-generic-symbolic",
                    )

            def failed(message):
                if detached.is_set():
                    return
                show_list()
                clear(feedback)
                notice(
                    feedback,
                    "Couldn’t Load All Episodes",
                    message,
                    "network-error-symbolic",
                    retry=load,
                )

            def load(*_args):
                nonlocal request
                loading(feedback)
                request = self.submit(
                    partial(
                        self.client.episodes,
                        parent,
                        on_partial=partial(GLib.idle_add, partial_episodes),
                        cancelled=cancelled,
                    ),
                    loaded,
                    failed,
                )

            load()

        def start(*_args):
            nonlocal request
            loading(body)
            request = self.submit(partial(self.client.programme, item.pid), render, failed)

        def failed(message):
            if detached.is_set():
                return
            clear(body)
            body.append(heading(item.title, "title-1"))
            self.programme_actions(body, item, ())
            notice(body, "Programme Unavailable", message, "network-error-symbolic", retry=start)

        start()

    def programme_actions(self, box, item, episodes):
        group = Adw.WrapBox(child_spacing=8, line_spacing=8)
        box.append(group)
        saved_id = item.parent_pid or item.pid
        save = Gtk.ToggleButton(icon_name="user-bookmarks-symbolic", sensitive=False)
        save.add_css_class("detail-action")
        saved = False
        saving = False

        def update_label():
            label = "Remove from Saved" if save.get_active() else "Save Programme"
            save.set_tooltip_text(label)
            save.update_property([Gtk.AccessibleProperty.LABEL], [label])

        def set_saved(active):
            nonlocal saved
            saved = active
            save.handler_block(handler)
            save.set_active(active)
            save.handler_unblock(handler)
            update_label()
            save.set_sensitive(True)

        def toggle(*_args):
            nonlocal saving
            active = save.get_active()
            set_saved(saved)
            save.set_sensitive(False)
            saving = True

            def done(_value):
                nonlocal saving
                saving = False
                set_saved(active)
                self.toast("Programme saved" if active else "Programme removed from Saved")

            def failed(_message):
                nonlocal saving
                saving = False
                set_saved(saved)
                self.toast("Couldn’t save programme." if active else "Couldn’t remove programme.")

            def job(state):
                if active:
                    state.save_programme(saved_id, item.title, item.image_url or None)
                else:
                    state.remove_programme(saved_id)

            self.state_job(job, done, failed)

        def refresh_saved(*_args):
            if not saving:
                save.set_sensitive(False)
                self.state_job(lambda state: state.is_saved(saved_id), set_saved)

        update_label()
        handler = save.connect("toggled", toggle)
        group.connect("map", refresh_saved)
        if group.get_mapped():
            refresh_saved()
        if item.kind == "programme" or item.versions:
            target = item
            progress_generation = 0
            episode_label = copy("", style="dim-label")
            if item.kind == "programme":
                box.insert_child_after(episode_label, group.get_prev_sibling())

            play_content = Adw.ButtonContent(icon_name="media-playback-start-symbolic")
            play = Gtk.Button(child=play_content)
            play.connect("clicked", lambda _button: self.play_episode(target, episodes))
            play.add_css_class("suggested-action")
            play.add_css_class("pill")
            play.add_css_class("detail-play")
            restart = icon_button(
                "media-skip-backward-symbolic",
                "Restart",
                lambda _button: self.play_episode(target, episodes, restart=True),
            )
            restart.add_css_class("detail-action")

            def refresh_progress():
                nonlocal target, progress_generation
                progress_generation += 1
                generation = progress_generation
                playable = {
                    episode.pid: episode
                    for episode in ((item,) if item.kind == "episode" else episodes)
                    if episode.versions
                }
                play.set_visible(bool(playable))
                episode_label.set_visible(bool(playable))
                if not playable:
                    restart.set_visible(False)
                    return GLib.SOURCE_REMOVE
                target = playable.get(target.pid) or next(iter(playable.values()))

                def show_progress(progress):
                    nonlocal target
                    if generation != progress_generation:
                        return
                    if item.kind == "programme":
                        target = (
                            playable[progress.pid] if progress else next(iter(playable.values()))
                        )
                        episode_label.set_label(target.subtitle or target.title)
                    label = "Resume" if progress else "Play"
                    play_content.set_label(label)
                    play.update_property([Gtk.AccessibleProperty.LABEL], [label])
                    restart.set_visible(progress is not None)

                if item.kind == "programme":
                    episode_label.set_label(target.subtitle or target.title)

                def read(state):
                    if item.kind == "programme":
                        return next(
                            (entry for entry in state.continue_watching() if entry.pid in playable),
                            None,
                        )
                    return state.progress(item.pid)

                self.state_job(read, show_progress)
                return GLib.SOURCE_REMOVE

            play_content.set_label("Play")
            restart.set_visible(False)
            # The returning page can map before the player's hiding signal saves progress.
            group.connect("map", lambda _group: GLib.idle_add(refresh_progress))
            group.append(play)
            group.append(restart)
            if item.kind == "episode":
                self.version_options(group, item, episodes)
        group.append(save)
        if item.kind == "programme" or item.versions:
            refresh_progress()
            return refresh_progress
        return lambda: None

    def version_options(self, group, episode, episodes):
        alternatives = []
        seen = set()
        labels = {
            "audio-described": "Audio Described",
            "signed": "Signed",
            "editorial": "Original",
            "original": "Original",
            "technical-replacement": "Original",
        }
        for version in episode.versions:
            label = labels.get(version.kind)
            if label and label not in seen:
                alternatives.append((label, version.pid))
                seen.add(label)
        if len(alternatives) < 2:
            return
        chooser = Gtk.MenuButton(
            icon_name="view-more-symbolic", tooltip_text="Choose Episode Version"
        )
        chooser.add_css_class("detail-action")
        chooser.update_property([Gtk.AccessibleProperty.LABEL], ["Choose Episode Version"])
        popover = Gtk.Popover()
        options = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)

        def choose(_button, version):
            popover.popdown()
            self.play_episode(episode, episodes, version_pid=version)

        for label, version in alternatives:
            options.append(button(label, partial(choose, version=version), "flat"))
        popover.set_child(options)
        chooser.set_popover(popover)
        group.append(chooser)

    def episode_list(self, box, details, episodes):
        series = {}
        for episode in episodes:
            series.setdefault(episode.series_title or "Episodes", []).append(episode)
        box.append(heading("Episodes"))
        entries = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(entries)

        def add_row(rows, episode):
            title = episode.subtitle or episode.title
            row = Adw.ActionRow(title=GLib.markup_escape_text(title), activatable=True)
            detail = " · ".join(
                part
                for part in (episode.duration, "Listed in Ultra HD" if episode.uhd else "")
                if part
            )
            if detail:
                row.set_subtitle(GLib.markup_escape_text(detail))
            row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))

            def activate(_row):
                if episode.pid != details.pid:
                    self.open_programme(episode)
                else:
                    self.play_episode(episode, episodes)

            row.connect("activated", activate)
            if episode.versions:
                action = icon_button(
                    "media-playback-start-symbolic",
                    f"Play {title}",
                    lambda _button: self.play_episode(episode, episodes),
                )
                action.set_valign(Gtk.Align.CENTER)
                row.add_prefix(action)
            rows.append(row)

        def render(selected):
            clear(entries)
            self.incremental_rows(entries, series[selected], add_row)

        names = list(series)
        index = names.index(details.series_title) if details.series_title in series else 0
        if len(names) > 1:
            chooser = Gtk.DropDown.new_from_strings(names)
            chooser.set_halign(Gtk.Align.START)
            chooser.update_property([Gtk.AccessibleProperty.LABEL], ["Series"])
            chooser.set_selected(index)
            chooser.connect(
                "notify::selected", lambda *_args: render(names[chooser.get_selected()])
            )
            box.insert_child_after(chooser, entries.get_prev_sibling())
        render(names[index])

    def confirm_playback(self, callback, *, programme=None):
        if self.playback_confirmed or self.licence_saved:
            callback()
            return
        if self.licence_saved is None:
            self.pending_confirmation = partial(
                self.confirm_playback, callback, programme=programme
            )
            return
        if self.confirmation_dialog is not None:
            return
        body = (
            "Confirm that you are signed in to BBC iPlayer, are in an eligible location and are "
            "covered by a TV Licence. Limegrove remembers your confirmation on this device "
            "until you clear it in Preferences."
        )
        dialog = Adw.AlertDialog(heading="Watch BBC iPlayer", body=body)
        self.confirmation_dialog = dialog
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("bbc", "Open BBC iPlayer")
        dialog.add_response("play", "Confirm & Watch")
        dialog.set_response_appearance("play", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def responded(_dialog, response):
            self.confirmation_dialog = None
            if response == "bbc":
                path = f"/iplayer/episode/{programme}" if programme else "/iplayer"
                Gtk.UriLauncher(uri=f"https://www.bbc.co.uk{path}").launch(self, None, None)
            elif response == "play":
                self.store_licence_confirmation(True)
                callback()

        dialog.connect("response", responded)
        dialog.present(self)

    def licence_loaded(self, saved):
        self.licence_saved = saved
        self.refresh_licence_controls()
        pending = self.pending_confirmation
        self.pending_confirmation = None
        if pending is not None:
            pending()

    def refresh_licence_controls(self):
        if self.licence_controls is None:
            return
        row, clear_confirmation = self.licence_controls
        if self.licence_saved is None:
            status = "Updating confirmation…"
        elif self.licence_saved:
            status = "Remembered on this device."
        elif self.playback_confirmed:
            status = "Confirmed for this session."
        else:
            status = "You’ll be asked before playback."
        row.set_subtitle(status)
        clear_confirmation.set_sensitive(
            self.licence_saved is not None and (self.licence_saved or self.playback_confirmed)
        )

    def store_licence_confirmation(self, confirmed):
        previous = self.licence_saved
        self.playback_confirmed = confirmed
        self.licence_saved = None
        self.refresh_licence_controls()

        def failed(_message):
            self.licence_loaded(previous)
            self.toast(
                "Couldn’t remember the TV Licence confirmation."
                if confirmed
                else "Couldn’t clear the TV Licence confirmation."
            )

        self.state_job(
            lambda state: state.set_tv_licence_confirmed(confirmed),
            lambda _result: self.licence_loaded(confirmed),
            failed,
        )

    def play_episode(self, item, episodes=(), *, restart=False, version_pid=None, foreground=True):
        def play():
            generation = self.cancel_playback_work()
            # Stop the old bus before waiting for SQLite. Otherwise its EOS or
            # expiry recovery can supersede the new request during that wait.
            if self.playback_open:
                self.player.stop()

            def resolved(progress):
                if generation == self.play_generation:
                    self.resolve_playback(
                        item.title if not item.subtitle else f"{item.title} · {item.subtitle}",
                        partial(self.client.resolve, item.pid, version_pid=version_pid),
                        item=item,
                        start=progress.position if progress else 0.0,
                        episodes=episodes,
                        foreground=foreground,
                    )

            def failed(_message):
                if generation == self.play_generation:
                    self.toast("Couldn’t read viewing progress. Starting from the beginning.")
                    resolved(None)

            if restart:
                resolved(None)
            else:
                self.state_job(lambda state: state.progress(item.pid), resolved, failed)

        self.confirm_playback(play, programme=item.pid)

    def play_live(self, channel):
        self.confirm_playback(
            lambda: self.resolve_playback(
                channel.title, partial(self.client.resolve_live, channel.id)
            )
        )

    def show_player(self, *_args):
        if self.navigation.get_visible_page() is self.player.page:
            return
        stack = self.navigation.get_navigation_stack()
        if any(stack.get_item(i) is self.player.page for i in range(stack.get_n_items())):
            self.navigation.pop_to_page(self.player.page)
        else:
            self.navigation.push(self.player.page)

    def cancel_playback_work(self):
        self.play_generation += 1
        self.play_cancel.set()
        for future in (self.play_pending, self.caption_pending):
            if future is not None:
                future.cancel()
        self.play_pending = self.caption_pending = None
        return self.play_generation

    def load_captions(self, urls):
        cancel = self.play_cancel

        def fetch():
            with request_scope(cancel):
                for url in urls[:2]:
                    check_cancelled()
                    try:
                        data = self.client.fetch_captions(url)
                        check_cancelled()
                        return parse_captions(data)
                    except BBCError, SubtitleError:
                        continue
            return None

        def attach(timeline):
            if not cancel.is_set() and self.player.active:
                self.caption_pending = None
                self.player.captions = timeline
                self.player.captions_loading = False
                requested = self.player.engine.attach_captions(timeline)
                if requested and timeline is None:
                    self.toast("Couldn’t load programme captions.")

        self.caption_pending = self.submit(
            fetch, attach, lambda _message: attach(None), executor=self.caption_work
        )

    def resolve_playback(
        self,
        title,
        resolve,
        *,
        item=None,
        start=0.0,
        episodes=(),
        paused=False,
        refresh_expired=True,
        preserve_tracks=False,
        standard_after_uhd_failure=False,
        foreground=True,
    ):
        generation = self.cancel_playback_work()
        self.play_cancel = cancel = Event()

        def fetch():
            with request_scope(cancel):
                if item and item.uhd and not standard_after_uhd_failure:
                    # Wait at most two seconds for the keyring, interruptibly.
                    for _ in range(20):
                        if self.identity_startup.done() or cancel.wait(0.1):
                            break
                check_cancelled()
                return resolve()

        def retry(*_args, expired_stream=None, start_at=None, paused=paused):
            if generation != self.play_generation:
                return
            if start_at is None:
                start_at = start
            route = resolve
            if item and expired_stream and expired_stream.version_pid:
                resolve_version = (
                    self.client.resolve_after_uhd_failure
                    if standard_after_uhd_failure
                    else self.client.resolve
                )
                route = partial(resolve_version, item.pid, version_pid=expired_stream.version_pid)
            self.resolve_playback(
                title,
                route,
                item=item,
                start=start_at,
                episodes=episodes,
                paused=paused,
                refresh_expired=expired_stream is None,
                foreground=expired_stream is None,
                preserve_tracks=True,
                standard_after_uhd_failure=standard_after_uhd_failure,
            )

        def play(playback):
            if generation == self.play_generation:
                self.play_pending = None
                standard_fallback = None
                if (
                    item
                    and not standard_after_uhd_failure
                    and playback.selector == "authenticated-uhd"
                    and playback.streams
                    and (version := playback.streams[0].version_pid)
                ):
                    standard_fallback = partial(
                        self.resolve_playback,
                        title,
                        partial(
                            self.client.resolve_after_uhd_failure, item.pid, version_pid=version
                        ),
                        item=item,
                        episodes=episodes,
                        preserve_tracks=True,
                        standard_after_uhd_failure=True,
                        foreground=False,
                    )
                self.player.play_streams(
                    playback,
                    None,
                    start,
                    retry,
                    paused=paused,
                    refresh_expired=refresh_expired,
                    standard_fallback=standard_fallback,
                )
                if playback.subtitles and not cancel.is_set() and self.player.active:
                    self.load_captions(playback.subtitles)

        def failed(message):
            if generation == self.play_generation:
                self.player.show_error(message, retry)

        def denied(message):
            if generation == self.play_generation:
                self.player.show_error(message)

        self.player.prepare(title, item, episodes, preserve_tracks=preserve_tracks)
        self.playback_open = True
        self.set_background_title(title)
        if foreground:
            self.show_player()
        else:
            self.refresh_background_playback()
            if (
                self.navigation.get_visible_page() is self.root_page
                or self.navigation.get_visible_page_tag() == "history"
            ):
                self.refresh_continue()
        self.play_pending = self.submit(
            fetch, play, failed, denied=denied, executor=self.playback_work
        )

    def stop_playback(self, *_args):
        self.cancel_playback_work()
        self.playback_open = False
        self.player.stop()
        self.refresh_background_playback()
        player_page = self.player.page
        visible = self.navigation.get_visible_page()
        if visible is player_page:
            self.navigation.pop()
        else:
            stack = self.navigation.get_navigation_stack()
            pages = [stack.get_item(i) for i in range(stack.get_n_items())]
            if player_page in pages:
                self.navigation.replace([page for page in pages if page is not player_page])
            if visible is self.root_page or self.navigation.get_visible_page_tag() == "history":
                self.refresh_continue()

    def refresh_uhd_identity(self):
        configured = self.client.uhd_identity_configured
        if self.uhd_description is not None:
            self.uhd_description.set_label(
                "Titles the BBC lists in Ultra HD. Check the player for the received format."
                if configured
                else "Titles the BBC lists in Ultra HD. Import an authorized identity in Preferences to request UHD playback."
            )
        if self.identity_controls is None:
            return
        row, choose, clear_identity = self.identity_controls
        if self.identity_busy:
            status = "Updating UHD identity…"
        elif self.identity_error:
            status = self.identity_error
        elif self.identity_saved:
            status = "Saved. Applies to new playback requests and future launches."
        elif configured:
            status = "An identity was supplied for this launch."
        else:
            status = "Choose an authorized certificate and key in a PEM or YAML file."
        row.set_subtitle(status)
        choose.set_sensitive(not self.identity_busy)
        clear_identity.set_sensitive(
            not self.identity_busy and (self.identity_saved or self.identity_error is not None)
        )

    def change_uhd_identity(self, job):
        self.identity_busy = True
        self.identity_error = None
        self.refresh_uhd_identity()

        def apply():
            selector = job()
            self.client.set_imported_uhd_selector(selector)
            return selector is not None

        def updated(saved):
            self.identity_saved = saved
            self.identity_busy = False
            self.refresh_uhd_identity()

        def failed(message):
            self.identity_error = message
            updated(self.identity_saved)

        return self.submit(apply, updated, failed)

    def choose_uhd_identity(self, *_args):
        picker = Gtk.FileDialog(title="Import UHD Identity", accept_label="Import")
        self.identity_picker = Gio.Cancellable()
        self.identity_busy = True
        self.refresh_uhd_identity()

        def selected(dialog, result, *_data):
            self.identity_picker = None
            if self.closed:
                return
            self.identity_busy = False
            try:
                file = dialog.open_finish(result)
            except GLib.Error as error:
                if not any(
                    error.matches(Gtk.DialogError.quark(), code)
                    for code in (Gtk.DialogError.CANCELLED, Gtk.DialogError.DISMISSED)
                ):
                    self.identity_error = "The file picker could not open the identity."
                self.refresh_uhd_identity()
                return
            path = file.get_path()
            if path is None:
                self.identity_error = "Choose a local PEM or YAML identity file."
                self.refresh_uhd_identity()
                return
            self.change_uhd_identity(
                partial(self.identity_store.import_file, path, self.identity_cancellable)
            )

        picker.open(self, self.identity_picker, selected)

    def preferences(self):
        dialog = Adw.PreferencesDialog(title="Preferences")
        page = Adw.PreferencesPage(title="Playback", icon_name="preferences-system-symbolic")
        preferences = Adw.PreferencesGroup(title="Playback")
        autoplay = Adw.SwitchRow(
            title="Play Next Episode Automatically",
        )
        self.bind_preference(
            autoplay,
            lambda state: state.autoplay_next(),
            lambda state, value: state.set_autoplay_next(value),
        )
        preferences.add(autoplay)
        vulkan_override = vulkan_sdr_requested()
        tone_map = Adw.SwitchRow(
            title="Tone Map HLG to SDR",
            subtitle=(
                "Enabled for this launch."
                if vulkan_override
                else "Converts HLG for SDR on compatible Intel graphics. Applies at playback start."
            ),
            active=vulkan_override or self.vulkan_sdr,
            sensitive=not vulkan_override,
        )
        if not vulkan_override:
            self.bind_preference(
                tone_map,
                lambda state: state.vulkan_sdr(),
                lambda state, value: state.set_vulkan_sdr(value),
                applied=lambda value: setattr(self, "vulkan_sdr", value),
            )
        preferences.add(tone_map)
        licence = Adw.ActionRow(title="TV Licence Confirmation")
        clear_confirmation = button("Clear", lambda _button: self.store_licence_confirmation(False))
        clear_confirmation.set_valign(Gtk.Align.CENTER)
        clear_confirmation.update_property(
            [Gtk.AccessibleProperty.LABEL], ["Clear TV Licence Confirmation"]
        )
        licence.add_suffix(clear_confirmation)
        preferences.add(licence)
        self.licence_controls = licence, clear_confirmation
        self.refresh_licence_controls()
        dialog.connect("closed", lambda _dialog: setattr(self, "licence_controls", None))
        page.add(preferences)
        identity = Adw.PreferencesGroup(title="BBC Ultra HD")
        identity_row = Adw.ActionRow(title="UHD Identity")
        choose = Gtk.Button(label="Import…", valign=Gtk.Align.CENTER)
        choose.update_property([Gtk.AccessibleProperty.LABEL], ["Import UHD Identity"])
        choose.connect("clicked", self.choose_uhd_identity)
        clear_saved = partial(self.identity_store.clear, self.identity_cancellable)
        clear_identity = icon_button(
            "user-trash-symbolic",
            "Clear UHD Identity",
            lambda _button: self.change_uhd_identity(clear_saved),
        )
        clear_identity.set_valign(Gtk.Align.CENTER)
        identity_row.add_suffix(choose)
        identity_row.add_suffix(clear_identity)
        identity.add(identity_row)
        page.add(identity)
        self.identity_controls = identity_row, choose, clear_identity
        self.refresh_uhd_identity()
        diagnostics = Adw.PreferencesGroup(title="Video Diagnostics")
        diagnostics.add(
            Adw.ActionRow(title="Renderer", subtitle="GStreamer · GTK 4 paintable sink")
        )
        diagnostics.add(
            Adw.ActionRow(
                title="Stream Format", subtitle=self.player.format_status(self.player.status)
            )
        )
        status = self.player.status
        if status.decoded_memory and status.sink_memory:
            sink = (
                f"{status.sink_memory} · {status.sink_format}"
                if status.sink_format
                else status.sink_memory
            )
            diagnostics.add(
                Adw.ActionRow(
                    title="Negotiated Video Buffers",
                    subtitle=f"Decoder: {status.decoded_memory} · GTK input: {sink}",
                )
            )
        capabilities = detect_video_capabilities()
        decoder = (
            "VA-API hardware decoding available"
            if capabilities.hevc_main10_va
            else "Software decoding available"
            if capabilities.hevc_software
            else "Decoder unavailable"
        )
        diagnostics.add(Adw.ActionRow(title="HEVC Main 10", subtitle=decoder))
        diagnostics.add(
            Adw.ActionRow(
                title="HDR Display",
                subtitle="Display output is unverified. The player reports the decoded stream.",
            )
        )
        page.add(diagnostics)
        dialog.add(page)
        dialog.present(self)

    def bind_preference(self, row, read, write, *, applied=None):
        row.set_sensitive(False)

        def loaded(value):
            row.set_active(value)
            row.set_sensitive(True)
            if applied:
                applied(value)

            def changed(*_args):
                nonlocal value
                selected = row.get_active()
                row.set_sensitive(False)

                def saved(_result):
                    nonlocal value
                    value = selected
                    if applied:
                        applied(value)
                    row.set_sensitive(True)

                def failed(_message):
                    row.handler_block(handler)
                    row.set_active(value)
                    row.handler_unblock(handler)
                    row.set_sensitive(True)
                    self.toast("Couldn’t save playback preference.")

                self.state_job(lambda state: write(state, selected), saved, failed)

            handler = row.connect("notify::active", changed)

        self.state_job(read, loaded)

    def shortcuts(self):
        dialog = Adw.ShortcutsDialog(title="Keyboard Shortcuts")
        navigation = Adw.ShortcutsSection.new("Navigation")
        navigation.add(Adw.ShortcutsItem(title="Search", accelerator="<Control>f"))
        navigation.add(Adw.ShortcutsItem(title="Preferences", accelerator="<Control>comma"))
        dialog.add(navigation)
        playback = Adw.ShortcutsSection.new("Playback")
        playback.add(Adw.ShortcutsItem(title="Play or Pause", accelerator="space"))
        playback.add(Adw.ShortcutsItem(title="Seek 10 Seconds", accelerator="Left Right"))
        playback.add(Adw.ShortcutsItem(title="Fullscreen", accelerator="F11"))
        playback.add(Adw.ShortcutsItem(title="Leave Fullscreen", accelerator="Escape"))
        dialog.add(playback)
        dialog.present(self)

    def about(self):
        dialog = Adw.AboutDialog(
            application_name="Limegrove",
            application_icon=APP_ID,
            developer_name="Nick Richards",
            version=APP_VERSION,
            comments="Browse and watch BBC television on GNOME.",
            developers=["Nick Richards https://www.nedrichards.com/"],
            copyright="© 2026 Nick Richards",
            license_type=Gtk.License.GPL_3_0,
        )
        dialog.present(self)

    def on_close(self, *_args):
        if self.closed:
            return False
        # Queue the final checkpoint before letting storage drain.
        self.player.close()
        self.closed = True
        self.refresh_live_specials()
        self.identity_cancellable.cancel()
        if self.identity_picker is not None:
            self.identity_picker.cancel()
        self.work.shutdown(wait=False, cancel_futures=True)
        self.search_work.shutdown(wait=False, cancel_futures=True)
        self.cancel_playback_work()
        self.playback_work.shutdown(wait=False, cancel_futures=True)
        self.caption_work.shutdown(wait=False, cancel_futures=True)
        self.images.shutdown(wait=False, cancel_futures=True)
        self.artwork_requests.clear()
        self.storage.shutdown(wait=False)
        return False


class Limegrove(Adw.Application):
    def __init__(
        self, client_factory=BBCClient, state_factory=State, identity_store_factory=UHDIdentityStore
    ):
        super().__init__(application_id=APP_ID)
        self.client_factory = client_factory
        self.state_factory = state_factory
        self.identity_store_factory = identity_store_factory

    def do_startup(self):
        Adw.Application.do_startup(self)
        display = Gdk.Display.get_default()
        Gtk.IconTheme.get_for_display(display).add_search_path(
            str(Path(__file__).with_name("icons"))
        )
        css = Gtk.CssProvider()
        css.load_from_string(STYLES)
        Gtk.StyleContext.add_provider_for_display(
            display, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

    def do_activate(self):
        window = self.get_active_window()
        if window is None:
            window = MainWindow(
                self, self.client_factory(), self.state_factory, self.identity_store_factory()
            )
        window.present()


def run(argv=None):
    return Limegrove().run(argv)
