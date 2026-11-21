#!/bin/sh
set -eu

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
mode=source
ref=org.gnome.Sdk//51
mount_dir=$project_dir
python_path=$project_dir
if [ "${1-}" = --installed ]; then
    shift
    mode=installed
    ref=com.nedrichards.Limegrove
    mount_dir=$project_dir/tests
    python_path=/app/share/limegrove:$project_dir
fi

exec flatpak run --user --unshare=network --nosocket=wayland --nosocket=pulseaudio \
    --nodevice=dri --command=sh --filesystem="$mount_dir:ro" --env=PYTHONPATH="$python_path" \
    "$ref" -eu -c '
    mode=$1
    tests_dir=$2
    shift 2
    export XDG_RUNTIME_DIR
    XDG_RUNTIME_DIR=$(mktemp -d)
    cd -- "$XDG_RUNTIME_DIR"
    export XDG_CACHE_HOME="$XDG_RUNTIME_DIR/cache" XDG_DATA_HOME="$XDG_RUNTIME_DIR/data"
    export XDG_CONFIG_HOME="$XDG_RUNTIME_DIR/config" GSETTINGS_BACKEND=memory
    unset LIMEGROVE_UHD_IDENTITY LIMEGROVE_UHD_CERTIFICATE LIMEGROVE_UHD_KEY
    gtk4-broadwayd :1 &
    display_pid=$!
    trap '\''kill "$display_pid" 2>/dev/null || true; rm -r "$XDG_RUNTIME_DIR"'\'' EXIT
    attempt=0
    while [ "$attempt" -lt 50 ]; do
        test ! -S "$XDG_RUNTIME_DIR/broadway2.socket" || break
        sleep 0.1
        attempt=$((attempt + 1))
    done
    test -S "$XDG_RUNTIME_DIR/broadway2.socket"
    export GDK_BACKEND=broadway BROADWAY_DISPLAY=:1 GSK_RENDERER=cairo
    export GIO_USE_PROXY_RESOLVER=dummy LIMEGROVE_MEDIA_TESTS=1 LIMEGROVE_MPRIS_TESTS=1
    export LIMEGROVE_UI_TESTS=1
    if [ "$mode" = installed ]; then
        python3 - <<PY
from limegrove.playback import Gst, PlaybackEngine

Gst.init(None)
element = PlaybackEngine._make_tone_map()
if element is None:
    raise SystemExit("The installed Vulkan tone mapping element could not be loaded")
plugin = element.get_factory().get_plugin().get_filename()
if plugin != "/app/share/limegrove/limegrove/libgstlimegrove.so":
    raise SystemExit("The tone mapping element did not load from the packaged plug-in")
pipeline = Gst.parse_launch(
    "videotestsrc num-buffers=3 ! video/x-raw,format=I420 ! limegrovehlgtonemap ! fakesink"
)
try:
    pipeline.set_state(Gst.State.PLAYING)
    message = pipeline.get_bus().timed_pop_filtered(
        10 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR
    )
    if message is None or message.type != Gst.MessageType.EOS:
        raise SystemExit("The packaged plug-in failed the SDR passthrough check")
finally:
    pipeline.set_state(Gst.State.NULL)
print("Packaged Vulkan tone mapping plug-in loaded and passed SDR passthrough", flush=True)
PY
    fi
    dbus-run-session -- python3 -m unittest discover -s "$tests_dir" "$@"
' limegrove-tests "$mode" "$project_dir/tests" "$@"
