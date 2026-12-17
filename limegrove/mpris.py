"""Desktop media-key integration through the MPRIS session-bus protocol."""

from gi.repository import Gio, GLib

from . import APP_ID

_PATH = "/org/mpris/MediaPlayer2"
_ROOT = "org.mpris.MediaPlayer2"
_PLAYER = _ROOT + ".Player"
_PROPERTIES = "org.freedesktop.DBus.Properties"
_NO_TRACK = _PATH + "/TrackList/NoTrack"
_BUS_NAME = _ROOT + "." + APP_ID
_TRACK_PATH = "/" + APP_ID.replace(".", "/") + "/Track"
_XML = f"""
<node>
  <interface name="{_ROOT}">
    <method name="Raise"/>
    <method name="Quit"/>
    <property name="CanQuit" type="b" access="read"/>
    <property name="CanRaise" type="b" access="read"/>
    <property name="HasTrackList" type="b" access="read"/>
    <property name="Identity" type="s" access="read"/>
    <property name="DesktopEntry" type="s" access="read"/>
    <property name="SupportedUriSchemes" type="as" access="read"/>
    <property name="SupportedMimeTypes" type="as" access="read"/>
  </interface>
  <interface name="{_PLAYER}">
    <method name="Next"/>
    <method name="Previous"/>
    <method name="Pause"/>
    <method name="PlayPause"/>
    <method name="Stop"/>
    <method name="Play"/>
    <method name="Seek"><arg type="x" direction="in"/></method>
    <method name="SetPosition"><arg type="o" direction="in"/><arg type="x" direction="in"/></method>
    <method name="OpenUri"><arg type="s" direction="in"/></method>
    <signal name="Seeked"><arg type="x"/></signal>
    <property name="PlaybackStatus" type="s" access="read"/>
    <property name="Rate" type="d" access="readwrite"/>
    <property name="Metadata" type="a{{sv}}" access="read"/>
    <property name="Volume" type="d" access="readwrite"/>
    <property name="Position" type="x" access="read"/>
    <property name="MinimumRate" type="d" access="read"/>
    <property name="MaximumRate" type="d" access="read"/>
    <property name="CanGoNext" type="b" access="read"/>
    <property name="CanGoPrevious" type="b" access="read"/>
    <property name="CanPlay" type="b" access="read"/>
    <property name="CanPause" type="b" access="read"/>
    <property name="CanSeek" type="b" access="read"/>
    <property name="CanControl" type="b" access="read"/>
  </interface>
</node>
"""


def _variant(signature, value):
    return GLib.Variant(signature, value)


class MediaControls:
    def __init__(self, engine, *, present, stop, set_volume):
        self._engine = engine
        self._engine.on_seeked = self.seeked
        self._present = present
        self._stop = stop
        self._set_volume = set_volume
        self._connection = None
        self._registration = []
        self._track = _NO_TRACK
        self._track_number = 0
        self._root = {
            "CanQuit": _variant("b", False),
            "CanRaise": _variant("b", True),
            "HasTrackList": _variant("b", False),
            "Identity": _variant("s", "Limegrove"),
            "DesktopEntry": _variant("s", APP_ID),
            "SupportedUriSchemes": _variant("as", []),
            "SupportedMimeTypes": _variant("as", []),
        }
        self._player = {
            "Rate": _variant("d", 1.0),
            "MinimumRate": _variant("d", 1.0),
            "MaximumRate": _variant("d", 1.0),
            "CanGoNext": _variant("b", False),
            "CanGoPrevious": _variant("b", False),
            "CanControl": _variant("b", True),
            "Volume": _variant("d", 1.0),
        }
        self.update(None, None)
        self._owner = Gio.bus_own_name(
            Gio.BusType.SESSION,
            _BUS_NAME,
            Gio.BusNameOwnerFlags.NONE,
            self._register,
            None,
            None,
        )

    def _register(self, connection, _name):
        self._connection = connection
        node = Gio.DBusNodeInfo.new_for_xml(_XML)
        self._registration = [
            connection.register_object(_PATH, interface, self._method, self._get, self._set)
            for interface in node.interfaces
        ]

    def close(self):
        self._engine.on_seeked = None
        if self._owner is not None:
            Gio.bus_unown_name(self._owner)
            self._owner = None
        if self._connection is not None:
            for registration in self._registration:
                self._connection.unregister_object(registration)
            self._registration = []
            self._connection = None

    def new_track(self):
        self._track_number += 1
        self._track = f"{_TRACK_PATH}/{self._track_number}"

    def update(self, status, title, *, volume=None, seekable=True):
        active = status is not None and title is not None and not status.error
        position = round(status.position * 1_000_000) if active else 0
        # Relative seeks accumulate from the thumb while Position continues
        # to describe the last confirmed pipeline reading.
        self._seek_base = round(status.timeline_position * 1_000_000) if active else 0
        length = round(status.duration * 1_000_000) if active else 0
        state = "Stopped"
        if active:
            state = "Paused" if status.paused else "Playing"
        else:
            self._track = _NO_TRACK
        metadata = {"mpris:trackid": _variant("o", self._track)}
        if active:
            metadata["xesam:title"] = _variant("s", title)
            if length:
                metadata["mpris:length"] = _variant("x", length)
        updated = {
            "Metadata": _variant("a{sv}", metadata),
            "PlaybackStatus": _variant("s", state),
            "CanPlay": _variant("b", active),
            "CanPause": _variant("b", active),
            "CanSeek": _variant("b", active and seekable and length > 0),
        }
        if volume is not None:
            updated["Volume"] = _variant("d", volume)
        self._player["Position"] = _variant("x", position)
        self._change(updated)

    def _change(self, updated):
        changed = {key: value for key, value in updated.items() if self._player.get(key) != value}
        self._player.update(changed)
        if changed and self._connection:
            self._connection.emit_signal(
                None,
                _PATH,
                _PROPERTIES,
                "PropertiesChanged",
                _variant("(sa{sv}as)", (_PLAYER, changed, [])),
            )

    def seeked(self, seconds):
        if self._connection:
            self._connection.emit_signal(
                None, _PATH, _PLAYER, "Seeked", _variant("(x)", (round(seconds * 1_000_000),))
            )

    def _get(self, _connection, _sender, _path, interface, name):
        return (self._root if interface == _ROOT else self._player).get(name)

    def _set(self, _connection, _sender, _path, interface, name, requested):
        if interface != _PLAYER:
            return False
        if name == "Rate":
            rate = requested.unpack()
            if rate == 0.0 and self._player["CanPause"].unpack():
                self._engine.pause()
            return rate in (0.0, 1.0)
        if name == "Volume":
            volume = min(1.0, max(0.0, requested.unpack()))
            self._set_volume(volume)
            self._change({"Volume": _variant("d", volume)})
            return True
        return False

    def _method(self, _connection, _sender, _path, interface, method, arguments, invocation):
        if interface == _ROOT and method == "Raise":
            self._present()
        elif interface == _PLAYER and self._player["CanPlay"].unpack():
            state = self._player["PlaybackStatus"].unpack()
            if method == "Stop":
                self._stop()
            elif method == "Play" or (method == "PlayPause" and state == "Paused"):
                self._engine.resume()
            elif method in {"Pause", "PlayPause"}:
                self._engine.pause()
            elif method in {"Seek", "SetPosition"} and self._player["CanSeek"].unpack():
                self._seek(method, arguments.unpack())
        invocation.return_value(None)

    def _seek(self, method, arguments):
        length = self._player["Metadata"].unpack()["mpris:length"]
        if method == "Seek":
            requested = self._seek_base + arguments[0]
            # A seek past the end has the same effect as Next, which is disabled.
            if requested > length:
                return
            position = max(0, requested)
        else:
            track, position = arguments
            if track != self._track or not 0 <= position <= length:
                return
        self._engine.seek(position / 1_000_000)
