#!/bin/sh
set -eu

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
host_export=false
if [ "${1-}" = --host-export ]; then
    host_export=true
    shift
fi
if [ "$#" -ne 1 ]; then
    echo "Usage: $0 [--host-export] NEW_BUILD_DIRECTORY" >&2
    exit 2
fi

check_revision() {
    ref=$1
    expected=$2
    actual=$(flatpak info --show-commit "$ref")
    if [ "$actual" != "$expected" ]; then
        printf '%s is at %s. Expected %s.\n' "$ref" "$actual" "$expected" >&2
        exit 1
    fi
}

export_flatpak() {
    if [ "$host_export" = true ]; then
        flatpak-spawn --host flatpak "$@"
    else
        flatpak "$@"
    fi
}

sdk_commit=ecfd231a03528bf17e91e931a77cbdeb4907e7673ecf3d84f584fd991e7cf721
platform_commit=f48b9eb43a30cfe42ddc485a32b4417f278f6ced5d4326fb9327ac450a0971bb
check_revision org.gnome.Sdk/x86_64/51 "$sdk_commit"
check_revision org.gnome.Platform/x86_64/51 "$platform_commit"
flatpak-builder --version
export_flatpak --version

mkdir -- "$1"
build_dir=$(CDPATH= cd -- "$1" && pwd)
timestamp=2026-11-21T00:00:00Z
epoch=$(date -u -d "$timestamp" +%s)
app_id=com.nedrichards.Limegrove

cd -- "$project_dir"
flatpak-builder --user --arch=x86_64 --disable-rofiles-fuse --disable-cache \
    --disable-download --override-source-date-epoch "$epoch" \
    --state-dir="$build_dir/state" "$build_dir/build" "$app_id.json"
python3 - "$build_dir/build/files/manifest.json" "$sdk_commit" "$platform_commit" <<'PY'
import json
import sys
from pathlib import Path

manifest = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
for key, expected in zip(("sdk-commit", "runtime-commit"), sys.argv[2:], strict=True):
    actual = manifest.get(key)
    if actual != expected:
        raise SystemExit(f"Build recorded {key} as {actual}. Expected {expected}.")
PY
export_flatpak build-export --arch=x86_64 --timestamp="$timestamp" \
    '--exclude=/lib/debug/*' --include=/lib/debug/app \
    "$build_dir/repo" "$build_dir/build" master
export_flatpak build-export --arch=x86_64 --timestamp="$timestamp" --runtime \
    --metadata=metadata.debuginfo --files=files/lib/debug \
    "$build_dir/repo" "$build_dir/build" master
export_flatpak build-bundle --arch=x86_64 "$build_dir/repo" \
    "$build_dir/Limegrove.flatpak" "$app_id" master
sha256sum "$build_dir/Limegrove.flatpak"
