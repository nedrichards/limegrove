"""Inspect public selector and manifest metadata without printing stream URLs."""

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

from .bbc import BBCClient, BBCError, parse_pid
from .bbc_http import safe_url
from .iso_bmff import MAX_INITIALIZATION_BYTES, InitializationError, inspect_hevc_initialization
from .manifests import ManifestError, inspect_manifest

_VERSION_KINDS = {
    "original",
    "editorial",
    "technical-replacement",
    "signed",
    "audio-described",
}


def _mpv_command():
    mpv = shutil.which("mpv")
    if mpv:
        return [mpv]
    if not Path("/.flatpak-info").exists() and (flatpak := shutil.which("flatpak")):
        try:
            installed = subprocess.run(
                [flatpak, "info", "io.mpv.Mpv"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except OSError, subprocess.TimeoutExpired:
            pass
        else:
            if installed.returncode == 0:
                return [flatpak, "run", "io.mpv.Mpv"]
    raise BBCError("Use the native diagnostic with mpv or the mpv Flatpak installed.")


def _launch_mpv(url, *, sdr=False):
    if not safe_url(url):
        raise BBCError("The media address is invalid.")
    # Pipe the playlist so signed URLs never appear in shell history or process arguments.
    options = [
        *_mpv_command(),
        "--no-config",
        "--load-scripts=no",
        "--ytdl=no",
        "--no-terminal",
        "--vo=gpu-next",
        "--hwdec=auto-safe",
    ]
    if sdr:
        options.extend(
            (
                "--target-colorspace-hint=no",
                "--target-prim=bt.709",
                "--target-trc=bt.1886",
                "--tone-mapping=bt.2390",
            )
        )
    else:
        options.append("--target-colorspace-hint=auto")
    options.append("--playlist=-")
    try:
        player = subprocess.run(
            options,
            input=f"#EXTM3U\n{url}\n".encode(),
            capture_output=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        raise BBCError("mpv could not be started.") from None
    if player.returncode:
        raise BBCError("mpv could not play the selected stream.")


def _resolve(client, args):
    if args.live:
        return client.resolve_live(args.live), {"channel": args.live}
    programme = client.programme(args.programme)
    if programme.kind != "episode":
        episodes = client.episodes(programme.pid)
        if args.episode is None:
            return None, {
                "programme": programme.pid,
                "episodes": [{"pid": episode.pid, "title": episode.title} for episode in episodes],
            }
        episode_pid = parse_pid(args.episode)
        if episode_pid not in {episode.pid for episode in episodes}:
            raise BBCError("The episode is unavailable in this programme.")
        programme = next(episode for episode in episodes if episode.pid == episode_pid)
    playback = client.resolve(programme.pid, version_pid=args.version)
    return playback, {
        "episode": programme.pid,
        "requires_sign_in": programme.requires_sign_in,
        "requires_tv_licence": programme.requires_tv_licence,
    }


def _inspect_initialization(client, url):
    if url is None:
        return {"status": "unsupported_addressing"}
    try:
        data = client.fetch_initialization(url, limit=MAX_INITIALIZATION_BYTES)
    except BBCError as error:
        return {"status": "request_failed", "http_status": error.status}
    try:
        return {"status": "inspected", **inspect_hevc_initialization(data)}
    except InitializationError as error:
        report = {"status": "unsupported_metadata"}
        if error.protection_signalled:
            report["protection_signalled"] = True
        return report


def inspect(client, args):
    playback, output = _resolve(client, args)
    if playback is None:
        return output, None
    output["versions"] = [
        {
            "pid": version.pid,
            "kind": version.kind if version.kind in _VERSION_KINDS else "other",
            "hd": version.hd,
            "uhd": version.uhd,
            "hdr": version.hdr,
            "available_from": version.available_from,
            "available_until": version.available_until,
        }
        for version in playback.versions
    ]
    output["subtitle_count"] = len(playback.subtitles)
    output["selector"] = playback.selector
    if playback.uhd_fallback:
        output["uhd_fallback"] = playback.uhd_fallback.value
    output["streams"] = []
    clear_url = None
    probe_initialization = getattr(args, "inspect_init", False)
    streams = playback.streams
    probes = list(range(min(args.limit, len(streams))))
    formats = {streams[index].format for index in probes}
    if len(probes) > 1 and len(formats) == 1:
        # Keep a probe for the other format. HLS masters with separate audio or
        # video playlists can leave protection indeterminate.
        alternate = next(
            (
                index
                for index in range(len(probes), len(streams))
                if streams[index].format not in formats
            ),
            None,
        )
        if alternate is not None:
            probes[-1] = alternate

    def fetch_child(url):
        try:
            return client.fetch_manifest_with_url(url, same_origin=True)
        except BBCError:
            return None

    for index, stream in enumerate(streams):
        details = {
            "format": stream.format,
            "version": stream.version_pid or None,
            "selector_height": stream.height or None,
            "selector_bitrate": stream.bitrate or None,
        }
        if index in probes:
            try:
                data, effective_url = client.fetch_manifest_with_url(stream)
                inspection = inspect_manifest(
                    data,
                    effective_url,
                    fetch_child,
                    include_initialization=probe_initialization,
                )
            except (BBCError, ManifestError) as error:
                details["error"] = str(error)
            else:
                if inspection.manifest.kind != stream.format:
                    details["error"] = "The manifest format differs from the selector response."
                else:
                    details["manifest"] = inspection.as_dict()
                    is_uhd = inspection.manifest.has_clear_uhd_hevc()
                    if is_uhd:
                        output["clear_uhd_hevc"] = True
                        if probe_initialization:
                            init = _inspect_initialization(client, inspection.initialization_url)
                            details["initialization"] = init
                            if inspection.initialization_url is not None:
                                probe_initialization = False
                            if init.get("protection_signalled"):
                                output["initialization_protection_signalled"] = True
                    if clear_url is None and (playback.selector != "authenticated-uhd" or is_uhd):
                        clear_url = inspection.playable_url
        output["streams"].append(details)
    return output, None if output.get("initialization_protection_signalled") else clear_url


def main(argv=None):
    parser = argparse.ArgumentParser(prog="limegrove inspect", description=__doc__)
    parser.add_argument("programme", nargs="?", help="BBC programme URL or PID")
    parser.add_argument("--live", metavar="CHANNEL", help="BBC live channel identifier")
    parser.add_argument("--episode", help="Episode PID when starting from a series")
    parser.add_argument("--version", help="An available episode version PID")
    parser.add_argument(
        "--limit",
        type=int,
        choices=range(1, 9),
        default=4,
        help="Maximum selector manifests fetched",
    )
    parser.add_argument(
        "--play", action="store_true", help="Open a stream in mpv if you have authorised access"
    )
    parser.add_argument(
        "--sdr",
        action="store_true",
        help="With --play, target BT.709 SDR using BT.2390 tone mapping",
    )
    parser.add_argument(
        "--require-uhd", action="store_true", help="Require an authenticated 2160p DASH manifest"
    )
    parser.add_argument(
        "--inspect-init",
        action="store_true",
        help="Inspect one on-demand UHD DASH initialization segment",
    )
    args = parser.parse_args(argv)
    if bool(args.programme) == bool(args.live):
        parser.error("Supply a programme URL or PID, or a live channel.")
    if args.live and (args.episode or args.version or args.require_uhd or args.inspect_init):
        parser.error("Episode, version and UHD selection apply to on-demand programmes.")
    if args.sdr and not args.play:
        parser.error("--sdr requires --play.")
    try:
        output, clear_url = inspect(BBCClient(), args)
        print(json.dumps(output, indent=2), flush=True)
        if args.require_uhd and (
            output.get("selector") != "authenticated-uhd"
            or not output.get("clear_uhd_hevc")
            or output.get("initialization_protection_signalled")
        ):
            raise BBCError("An authenticated 2160p DASH manifest was not verified.")
        if args.play:
            if not clear_url:
                raise BBCError("No inspected manifest was identified as clear.")
            _launch_mpv(clear_url, sdr=args.sdr)
    except BBCError as error:
        print(error, file=sys.stderr)
        return 1
    return 0
